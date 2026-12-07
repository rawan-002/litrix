"""
Phase 3 -- Paper Submission & Approval HTTP API.

    POST /api/paper-submissions/                 -> create a submission from a succeeded metadata job
    GET  /api/paper-submissions/                  -> list (researcher: own submissions; reviewer: ?role=reviewer)
    GET  /api/paper-submissions/<id>/              -> retrieve one (researcher OR assigned reviewer only)
    POST /api/paper-submissions/<id>/approve/      -> PENDING_REVIEW -> APPROVED, creates ResearchPaper+Authors
    POST /api/paper-submissions/<id>/reject/       -> PENDING_REVIEW -> REJECTED
    GET  /api/paper-submissions/check-doi/?doi=    -> Phase 3.3: does a ResearchPaper already exist for this
                                                       DOI (GLOBAL, not tenant-scoped)? Drives NEW vs CLAIM.

Phase 3.3 adds the CLAIM submission type: if check-doi says a ResearchPaper
already exists for a DOI, the client submits SubmissionType='CLAIM' (with
existingPaperId + an optional claimedAuthorId) instead of 'NEW' -- approval
then links the researcher into that EXISTING paper's Authors and creates
NOTHING new, rather than creating a duplicate ResearchPaper. Every existence
check this module does is re-derived server-side at BOTH submission-creation
time AND approval time (see paper_submission_service.find_existing_paper_by_doi_global())
-- a client's stated submissionType/existingPaperId is intent, never fact.

Pattern mirrors manual_paper_views.py/duplicate_merge_views.py exactly:
@api_view + permission_classes([IsAuthenticated]), raw django.db.connection
cursors, one transaction.atomic() per write, audit() called directly after
a successful write -- never inside the atomic block (same convention
accounts/views.py, role_views.py, campaign_views.py, reconciliation_views.py,
manual_paper_views.py, and paper_metadata_views.py all already use).

Permission: IsAuthenticated only, deliberately -- there is no dedicated
"submit a paper" permission in this project (grep-confirmed, same 9 codes
documented in manual_paper_views.py's own docstring), and unlike manual
paper entry (which creates a real, permanent ResearchPaper immediately and
therefore reuses the broader trigger_sync permission), a submission here
creates NOTHING by itself -- it only starts a review. The actual
ResearchPaper write happens only in approve_submission(), gated by the
server-resolved ReviewerUserID check OR the approve_paper_submissions
permission code (Phase 3.3) -- never by IsAuthenticated alone. Any
authenticated researcher may submit; approve/reject is limited to the one
person the server itself resolved as the reviewer, PLUS any holder of
approve_paper_submissions in the same tenant (the only way to resolve a
REVIEWER_UNASSIGNED submission). Self-approval AND self-rejection are both
blocked unconditionally, even for a permission holder -- see
approve_submission()'s and reject_submission()'s own checks.

Phase 3.3, Backend Slice 4 adds in-app Notification writes on submission
creation and on approve/reject -- see paper_submission_notifications.py's
own module docstring for the research behind this (no worker/cron
needed; no email). Every write is scheduled via `transaction.on_commit()`
from INSIDE the same `with transaction.atomic():` block as the real
write it follows, so it only ever fires after that write has actually
committed, and is simply never registered/fired at all if that block
rolls back instead.
"""
import logging

from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.views import audit

from . import affiliation_auto_verify
from . import import_provenance
from . import paper_submission_notifications as notifications
from . import paper_submission_service as svc
from .display_name import resolve_display_name_or_placeholder
from .paper_submission_serializers import CreateSubmissionSerializer, RejectSubmissionSerializer

logger = logging.getLogger(__name__)

# SubmissionError.code -> HTTP status. Every code here is a safe, caller-
# controlled string -- never a raw exception message or stack trace
# (brief Section 8, "Do not expose internal exception messages to clients").
_ERROR_STATUS = {
    "job_not_found": http.HTTP_404_NOT_FOUND,
    "job_not_succeeded": http.HTTP_409_CONFLICT,
    "invalid_doi": http.HTTP_400_BAD_REQUEST,
    "duplicate_active_submission": http.HTTP_409_CONFLICT,
    "not_found": http.HTTP_404_NOT_FOUND,
    "permission_denied": http.HTTP_403_FORBIDDEN,
    "self_approval_rejected": http.HTTP_403_FORBIDDEN,
    "illegal_transition": http.HTTP_409_CONFLICT,
    "reason_required": http.HTTP_400_BAD_REQUEST,
    "invalid_metadata": http.HTTP_409_CONFLICT,
    "doi_conflict": http.HTTP_409_CONFLICT,
    # Phase 3.3 -- CLAIM flow.
    "invalid_submission_type": http.HTTP_400_BAD_REQUEST,
    "paper_now_exists": http.HTTP_409_CONFLICT,
    "paper_not_found_for_claim": http.HTTP_404_NOT_FOUND,
    "existing_paper_mismatch": http.HTTP_409_CONFLICT,
    "invalid_claimed_author": http.HTTP_400_BAD_REQUEST,
    "invalid_author_order": http.HTTP_400_BAD_REQUEST,
    "duplicate_active_claim": http.HTTP_409_CONFLICT,
    "author_already_claimed": http.HTTP_409_CONFLICT,
    "already_linked": http.HTTP_409_CONFLICT,
    "invalid_status": http.HTTP_400_BAD_REQUEST,
}


def _error_response(exc: "svc.SubmissionError"):
    return Response(
        {"error": exc.code},
        status=_ERROR_STATUS.get(exc.code, http.HTTP_400_BAD_REQUEST),
    )


# GET /api/paper-submissions/check-doi/?doi=
# Phase 3.3. Read-only, GLOBAL existence check (never tenant-scoped -- see
# paper_submission_service.find_existing_paper_by_doi_global()'s own
# docstring) that the client calls BEFORE deciding whether to submit
# SubmissionType='NEW' or 'CLAIM'. Returns the full existing-paper +
# claimable-authors shape so the client can render an author picker
# without a second round trip. This is advisory only -- the actual
# submission-creation and approval calls both re-derive this same fact
# themselves and never trust what this endpoint returned earlier.
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def check_doi(request):
    raw_doi = request.GET.get('doi', '')
    with connection.cursor() as cur:
        normalized_doi, existing_paper = svc.find_existing_paper_for_claim_preview(cur, raw_doi)
    if normalized_doi is None:
        return Response({'error': 'invalid_doi'}, status=http.HTTP_400_BAD_REQUEST)
    return Response({'doi': normalized_doi, 'existingPaper': existing_paper})


# GET  /api/paper-submissions/?role=researcher|reviewer&limit=&offset=  -> list
# POST /api/paper-submissions/                                          -> create
# Combined list+create on one path, dispatching on request.method --
# the exact existing convention duplicate_merge_views.approvals_list_create()
# already uses, not a new URL-routing shape invented for this feature.
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def submissions_list_create(request):
    if request.method == 'GET':
        return _list_submissions(request)
    return _create_submission(request)


def _create_submission(request):
    serializer = CreateSubmissionSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    job_id = serializer.validated_data['jobId']
    submission_type = serializer.validated_data['submissionType']
    researcher_author_order = serializer.validated_data['researcherAuthorOrder']
    claimed_author_id = serializer.validated_data['claimedAuthorId']
    existing_paper_id = serializer.validated_data['existingPaperId']

    # Phase 3.2, Slice 4: never insert a NULL TenantID into ImportRun/
    # PaperImportRecord. Same rule as Slice 1's manual_paper_views.create_paper().
    if request.user.tenant_id is None:
        import_run_id = import_provenance.create_and_commit_import_run(
            tenant_id=None, initiated_by_user_id=request.user.user_id,
            import_type='DOI_SUBMISSION',
        )
        import_provenance.record_tenant_resolution_failure(
            import_run_id, request.user.user_id, "request.user.tenant_id is None",
        )
        return Response({'error': 'tenant_resolution_failed'}, status=http.HTTP_400_BAD_REQUEST)

    # Created and committed in its OWN, independent transaction, before
    # the main write below even starts -- same pattern as Slice 1.
    import_run_id = import_provenance.create_and_commit_import_run(
        tenant_id=request.user.tenant_id, initiated_by_user_id=request.user.user_id,
        import_type='DOI_SUBMISSION',
    )

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                submission_id, status_, resolution = svc.create_submission_from_job(
                    cur, request.user, job_id,
                    submission_type=submission_type,
                    researcher_author_order=researcher_author_order,
                    claimed_author_id=claimed_author_id,
                    existing_paper_id=existing_paper_id,
                )
                # Same cursor/transaction as the PaperSubmission insert
                # that just succeeded -- read back its own normalized DOI
                # rather than re-deriving it, so the SourceRecordID is
                # guaranteed to match exactly.
                cur.execute('SELECT "Doi" FROM "PaperSubmission" WHERE "SubmissionID" = %s', (submission_id,))
                normalized_doi = cur.fetchone()[0]
                import_provenance.record_doi_submission_pending_and_close(
                    cur, import_run_id, request.user.tenant_id, request.user.user_id,
                    source_record_id=f"doi:{normalized_doi}",
                    config_snapshot={"submission_id": submission_id},
                )
                # Phase 3.3, Backend Slice 4: scheduled for AFTER this
                # transaction actually commits -- on_commit() is a no-op
                # (never even registered as pending) if anything above
                # raises and the whole block rolls back instead. See
                # paper_submission_notifications.py's own module docstring
                # for why the notification function itself ALSO never
                # lets an exception escape.
                transaction.on_commit(lambda: notifications.notify_new_submission(submission_id))
    except svc.SubmissionError as exc:
        import_provenance.record_submission_validation_failure(import_run_id, exc.code)
        return _error_response(exc)
    except Exception as exc:
        # Any OTHER exception: transaction.atomic() has already rolled
        # back whatever create_submission_from_job partially attempted,
        # so there is no paper/submission-level outcome to attach a
        # PaperImportRecord to -- record at the ImportRun level only,
        # then re-raise so the real error still surfaces/logs normally
        # (never swallowed). Same guard as Slice 1/2/3's own crash
        # handlers: the recording call itself must never replace or hide
        # the ORIGINAL exception.
        try:
            import_provenance.record_unexpected_failure(import_run_id, exc)
        except Exception:
            logger.exception(
                "Failed to record ImportRun %s as FAILED after an unexpected "
                "exception in create_submission_from_job -- original exception "
                "is still the one being re-raised.", import_run_id,
            )
        raise

    audit(
        user_id=request.user.user_id, tenant_id=request.user.tenant_id,
        action='paper_submission.create', target_type='PaperSubmission',
        target_id=submission_id,
        metadata={
            'doi': None,  # never log the DOI itself alongside the researcher's identity unnecessarily
            'status': status_,
            'unassignedReason': resolution.unassigned_reason,
        },
        request=request,
    )

    return Response(
        {'submissionId': submission_id, 'status': status_},
        status=http.HTTP_201_CREATED,
    )


def _researcher_names_batch(cur, user_ids):
    """One batched display-name lookup for a set of ResearcherUserIDs --
    never N+1. Uses display_name.resolve_display_name_or_placeholder()
    (ScholarDisplayName -> ASCII FirstName+LastName -> "Researcher
    #<UserID>") -- NOT plain FirstName/LastName concatenation, which
    leaked the Arabic short form those columns often hold straight into
    the reviewer UI (e.g. "هاني حرب" in /admin/paper-submissions). A
    submitter's own name is never sensitive (unlike ReviewerUserID, see
    _hide_reviewer_identity below) so this is attached unconditionally,
    for every viewer/role."""
    ids = sorted({uid for uid in user_ids if uid is not None})
    if not ids:
        return {}
    cur.execute(
        'SELECT "UserID", "ScholarDisplayName", "FirstName", "LastName" FROM "Users" WHERE "UserID" = ANY(%s)',
        (ids,),
    )
    return {
        row[0]: resolve_display_name_or_placeholder(row[1], row[2], row[3], row[0])
        for row in cur.fetchall()
    }


def _attach_researcher_names(dicts_and_ids, names: dict) -> None:
    """Mutates each dict in place, adding researcherUserId/researcherName
    -- a reviewer/permission-holder needs to know who they're reviewing
    for; the submitting researcher seeing their own name back is harmless."""
    for d, researcher_user_id in dicts_and_ids:
        d['researcherUserId'] = researcher_user_id
        d['researcherName'] = names.get(researcher_user_id, "A researcher")


def _hide_reviewer_identity(d: dict) -> dict:
    """Phase 3.3, Backend Slice 3: the submitting researcher must never
    learn WHO their reviewer is -- only that the submission has (or has
    not yet) been reviewed, which `status`/`decision` already convey.
    `reviewerUserId` (the server-RESOLVED reviewer, a pre-existing field,
    unrelated to the new `decision` sub-dict which never carried a
    reviewer identity in the first place) is nulled out, never merely
    omitted, so the key's presence/shape in the response stays constant
    regardless of viewer."""
    d['reviewerUserId'] = None
    return d


def _list_submissions(request):
    role = request.GET.get('role', 'researcher')
    if role not in ('researcher', 'reviewer'):
        return Response({'error': 'invalid_role'}, status=http.HTTP_400_BAD_REQUEST)

    try:
        limit = min(int(request.GET.get('limit', 50)), 200)
        offset = max(int(request.GET.get('offset', 0)), 0)
    except ValueError:
        return Response({'error': 'invalid_pagination'}, status=http.HTTP_400_BAD_REQUEST)

    raw_status = request.GET.get('status')
    status_list = [s.strip().upper() for s in raw_status.split(',') if s.strip()] if raw_status else None

    try:
        with connection.cursor() as cur:
            if role == 'reviewer':
                rows = svc.list_submissions_for_reviewer(cur, request.user, limit, offset, status=status_list)
            else:
                rows = svc.list_submissions_for_researcher(cur, request.user.tenant_id, request.user.user_id,
                                                             limit, offset)
            names = _researcher_names_batch(cur, (r.researcher_user_id for r in rows))
    except svc.SubmissionError as exc:
        return _error_response(exc)

    results = [r.to_dict(include_snapshot=False) for r in rows]
    _attach_researcher_names(zip(results, (r.researcher_user_id for r in rows)), names)
    if role == 'researcher':
        # The researcher's own list -- every row's ResearcherUserID is
        # this same user by construction (list_submissions_for_researcher()'s
        # own WHERE clause), so every row is researcher-side.
        results = [_hide_reviewer_identity(d) for d in results]

    return Response({'results': results})


# GET /api/paper-submissions/<id>/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_submission(request, submission_id: int):
    with connection.cursor() as cur:
        submission = svc.get_submission_for_user(cur, request.user, submission_id)
        if submission is None:
            return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)
        decision = svc.get_decision_info(cur, submission_id)
        names = _researcher_names_batch(cur, [submission.researcher_user_id])

    data = submission.to_dict()
    data['decision'] = decision
    _attach_researcher_names([(data, submission.researcher_user_id)], names)
    if request.user.user_id == submission.researcher_user_id:
        # The submitting researcher viewing their own submission --
        # never the reviewer's identity, only that it was (or wasn't yet)
        # reviewed. Everyone else reaching this point is, by
        # get_submission_for_user()'s own WHERE clause, either the
        # server-resolved reviewer or a tenant-wide approve_paper_submissions
        # holder -- both legitimately reviewer-side.
        data = _hide_reviewer_identity(data)
    return Response(data)


# POST /api/paper-submissions/<id>/approve/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def approve_submission(request, submission_id: int):
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                paper_id = svc.approve_submission(cur, request.user, submission_id)
                transaction.on_commit(lambda: notifications.notify_decision(submission_id, "APPROVED"))
                # Phase 3.6, Slice 2: fired for BOTH submission types, not
                # just NEW -- a CLAIM's existingPaperId is already verified
                # in the common case, and affiliation_verifier.py's default
                # selection (resume=True) is a safe no-op on an
                # already-current-version row, so this never does
                # redundant work on the common CLAIM path; it only matters
                # for the rarer case of claiming onto a paper that was
                # itself never verified.
                transaction.on_commit(lambda: affiliation_auto_verify.trigger_verify_for_paper(paper_id))
    except svc.SubmissionError as exc:
        return _error_response(exc)
    except Exception:
        # Never surface the raw exception to the client -- same posture as
        # duplicate_merge_views.execute_merge()'s own catch-all. The
        # transaction has already rolled back by the time this is reached.
        return Response(
            {'error': 'approval_error', 'message': 'the submission could not be approved; no changes were made'},
            status=http.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    audit(
        user_id=request.user.user_id, tenant_id=request.user.tenant_id,
        action='paper_submission.approve', target_type='PaperSubmission',
        target_id=submission_id,
        metadata={'createdPaperId': paper_id},
        request=request,
    )
    return Response({'ok': True, 'submissionId': submission_id, 'createdPaperId': paper_id})


# POST /api/paper-submissions/<id>/reject/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def reject_submission(request, submission_id: int):
    serializer = RejectSubmissionSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    reason = serializer.validated_data['reason']

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                svc.reject_submission(cur, request.user, submission_id, reason)
                transaction.on_commit(lambda: notifications.notify_decision(submission_id, "REJECTED", reason=reason))
    except svc.SubmissionError as exc:
        return _error_response(exc)

    audit(
        user_id=request.user.user_id, tenant_id=request.user.tenant_id,
        action='paper_submission.reject', target_type='PaperSubmission',
        target_id=submission_id,
        metadata={'reason': reason[:200]},
        request=request,
    )
    return Response({'ok': True, 'submissionId': submission_id})
