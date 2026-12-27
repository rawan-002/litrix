"""
Manual paper-entry HTTP API.

    POST /api/manual-papers/check-duplicates/   -> preview duplicate candidates (read-only)
    POST /api/manual-papers/issue-year/         -> the journal issue's year, to prefill the form
    POST /api/manual-papers/                    -> create a paper from manually supplied metadata

Pattern mirrors duplicate_merge_views.py exactly: @api_view +
explicit permission_classes([IsAuthenticated]), a module-level
permission-check function, raw django.db.connection cursors, one
transaction.atomic() per write, audit() called directly after a
successful write (accounts/common.py's existing helper -- same
convention accounts/views.py and role_views.py already use).

Permission: this project has no permission code dedicated to "manage
research papers" (grep-confirmed across backend/accounts/permissions.py
and every has_litrix_perm() call site: approve_registrations,
manage_campaigns, manage_roles, manage_users, trigger_sync,
view_all_researchers, view_audit_log, view_campaign_reports,
view_dept_researchers -- none of them). Reusing `trigger_sync` here,
because that is the existing permission that already gates every other
"bring new ResearchPaper data into the system" action
(accounts/sync_views.py's scrape-trigger endpoints) -- the closest
semantic fit, and this project's own documented precedent (Phase 4H/4I,
and the duplicate-merge feature's reuse of manage_users) is to reuse an
existing permission rather than invent a new one without a product
mandate. Inventing a dedicated "manage_papers" permission would need a
new Permission/RolePermission row this task has no mandate to create.
"""
import logging

from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

import crossref_dates
from accounts.views import audit
from doi_pipeline.normalize import normalize_doi

from . import affiliation_auto_verify
from . import import_provenance
from . import manual_paper_service as svc
from .manual_paper_serializers import CheckDuplicatesSerializer, CreateManualPaperSerializer, IssueYearSerializer

logger = logging.getLogger(__name__)


def _can_create_paper(user):
    return user.has_litrix_perm('trigger_sync')


def _candidate_summary(c):
    return {
        "paperId": c["paper_id"],
        "title": c["title"],
        "pubYear": c["pub_year"],
        "doi": c.get("doi"),
        "similarity": c.get("similarity"),
    }


# POST /api/manual-papers/check-duplicates/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def check_duplicates(request):
    if not _can_create_paper(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    serializer = CheckDuplicatesSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    v = serializer.validated_data

    with connection.cursor() as cur:
        result = svc.check_duplicates(cur, request.user.tenant_id, v['title'], v.get('doi'))

    return Response({
        'doiExactMatch': _candidate_summary(result['doi_exact_match']) if result['doi_exact_match'] else None,
        'titleCandidates': [_candidate_summary(c) for c in result['title_candidates']],
    })


# POST /api/manual-papers/issue-year/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def issue_year(request):
    if not _can_create_paper(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    serializer = IssueYearSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    return Response({'year': crossref_dates.issue_year(serializer.validated_data['doi'])})


# POST /api/manual-papers/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_paper(request):
    if not _can_create_paper(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    serializer = CreateManualPaperSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    v = serializer.validated_data
    # A year the person typed is kept. Asked here, before any transaction.
    if not v.get('pub_year') and v.get('doi'):
        year = crossref_dates.issue_year(v['doi'])
        if year:
            v.update(pub_year=year, pub_year_source='CrossRef')

    # Phase 3.2, Slice 1: never insert a NULL TenantID into ImportRun/
    # PaperImportRecord. If the acting user somehow has no tenant, reject
    # the request before any ResearchPaper write is attempted, and record
    # the failure only in ImportRun.ErrorSummary (PaperImportRecord.TenantID
    # is NOT NULL -- there is no valid row to write here).
    if request.user.tenant_id is None:
        import_run_id = import_provenance.create_and_commit_import_run(
            tenant_id=None, initiated_by_user_id=request.user.user_id,
            import_type='MANUAL_ENTRY',
        )
        import_provenance.record_tenant_resolution_failure(
            import_run_id, request.user.user_id, "request.user.tenant_id is None",
        )
        return Response({'error': 'tenant_resolution_failed'}, status=http.HTTP_400_BAD_REQUEST)

    # Created and committed in its OWN, independent transaction, before the
    # main write below even starts -- so it is guaranteed visible to the
    # failure-path writes in the except clauses, regardless of what happens
    # to the main transaction.atomic() block.
    import_run_id = import_provenance.create_and_commit_import_run(
        tenant_id=request.user.tenant_id, initiated_by_user_id=request.user.user_id,
        import_type='MANUAL_ENTRY',
    )

    # Same normalize_doi() call the service itself makes internally for
    # the actual write -- computed once here so the DOI-conflict failure
    # path's SourceRecordID matches the success path's exactly, instead
    # of using the raw, un-normalized request value.
    normalized_doi = normalize_doi(v['doi']) if v.get('doi') else None
    doi_source_record_id = f"doi:{normalized_doi}" if normalized_doi else None

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                paper_id = svc.create_manual_paper(cur, request.user, v, import_run_id)
                # Phase 3.6, Slice 2: this write path never goes through the
                # "Scrape New Papers" chain, so the paper would otherwise
                # stay AffiliationVerified IS NULL indefinitely -- see
                # affiliation_auto_verify.py's module docstring.
                transaction.on_commit(lambda: affiliation_auto_verify.trigger_verify_for_paper(paper_id))
    except svc.DuplicateDoiConflict as exc:
        import_provenance.record_failure_independently(
            import_run_id, request.user.tenant_id, request.user.user_id,
            source_record_id=doi_source_record_id,
            operation_type='FAILED',
            error_details='doi_conflict',
        )
        return Response(
            {'error': 'doi_conflict', 'existingPaper': _candidate_summary({**exc.existing_paper, 'doi': None})},
            status=http.HTTP_409_CONFLICT,
        )
    except svc.TitleDuplicatesFound as exc:
        import_provenance.record_failure_independently(
            import_run_id, request.user.tenant_id, request.user.user_id,
            source_record_id=doi_source_record_id,
            operation_type='DUPLICATE_CANDIDATE',
            error_details='title_duplicates_found',
        )
        return Response(
            {'error': 'duplicate_candidates_found',
             'titleCandidates': [_candidate_summary(c) for c in exc.candidates]},
            status=http.HTTP_409_CONFLICT,
        )
    except Exception as exc:
        # Any OTHER exception: transaction.atomic() has already rolled
        # back whatever create_manual_paper partially attempted (no
        # ResearchPaper row exists), so there is no paper-level outcome to
        # attach a PaperImportRecord to -- record at the ImportRun level
        # only (same reasoning as the tenant-resolution-failure path
        # above), then re-raise so the real error still surfaces/logs
        # normally (never swallowed).
        #
        # The recording call itself opens a fresh DB transaction/cursor
        # and can, in principle, fail on its own (e.g. a dropped
        # connection) -- that failure must never replace or hide the
        # ORIGINAL exception being handled here. Logged, not swallowed.
        try:
            import_provenance.record_unexpected_failure(import_run_id, exc)
        except Exception:
            logger.exception(
                "Failed to record ImportRun %s as FAILED after an unexpected "
                "exception in create_manual_paper -- original exception is "
                "still the one being re-raised.", import_run_id,
            )
        raise

    audit(
        user_id=request.user.user_id,
        tenant_id=request.user.tenant_id,
        action='paper.manual_create',
        target_type='ResearchPaper',
        target_id=paper_id,
        metadata={'title': v['title'][:200], 'hadDoi': bool(v.get('doi'))},
        request=request,
    )

    return Response({'ok': True, 'paperId': paper_id}, status=http.HTTP_201_CREATED)
