"""
Phase 3 -- Paper Submission & Approval HTTP API.

    POST /api/paper-submissions/                 -> create a submission from a succeeded metadata job
    GET  /api/paper-submissions/                  -> list (researcher: own submissions; reviewer: ?role=reviewer)
    GET  /api/paper-submissions/<id>/              -> retrieve one (researcher OR assigned reviewer only)
    POST /api/paper-submissions/<id>/approve/      -> PENDING_REVIEW -> APPROVED, creates ResearchPaper+Authors
    POST /api/paper-submissions/<id>/reject/       -> PENDING_REVIEW -> REJECTED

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
"""
import logging

from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.views import audit

from . import import_provenance
from . import paper_submission_service as svc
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
}


def _error_response(exc: "svc.SubmissionError"):
    return Response(
        {"error": exc.code},
        status=_ERROR_STATUS.get(exc.code, http.HTTP_400_BAD_REQUEST),
    )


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


def _list_submissions(request):
    role = request.GET.get('role', 'researcher')
    if role not in ('researcher', 'reviewer'):
        return Response({'error': 'invalid_role'}, status=http.HTTP_400_BAD_REQUEST)

    try:
        limit = min(int(request.GET.get('limit', 50)), 200)
        offset = max(int(request.GET.get('offset', 0)), 0)
    except ValueError:
        return Response({'error': 'invalid_pagination'}, status=http.HTTP_400_BAD_REQUEST)

    with connection.cursor() as cur:
        if role == 'reviewer':
            rows = svc.list_submissions_for_reviewer(cur, request.user.tenant_id, request.user.user_id, limit, offset)
        else:
            rows = svc.list_submissions_for_researcher(cur, request.user.tenant_id, request.user.user_id, limit, offset)

    return Response({'results': [r.to_dict(include_snapshot=False) for r in rows]})


# GET /api/paper-submissions/<id>/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_submission(request, submission_id: int):
    with connection.cursor() as cur:
        submission = svc.get_submission_for_user(cur, request.user.tenant_id, submission_id, request.user.user_id)
    if submission is None:
        return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)
    return Response(submission.to_dict())


# POST /api/paper-submissions/<id>/approve/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def approve_submission(request, submission_id: int):
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                paper_id = svc.approve_submission(cur, request.user, submission_id)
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
