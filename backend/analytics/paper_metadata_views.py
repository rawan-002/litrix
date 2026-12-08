"""
DOI metadata job HTTP API (Phase 2 of DOI-Based Research Submission).

    POST /api/paper-metadata/jobs/        -> enqueue (or reuse) a lookup job, 202
    GET  /api/paper-metadata/jobs/<id>/    -> job status/result, tenant-scoped

Pattern mirrors manual_paper_views.py exactly: @api_view +
permission_classes([IsAuthenticated]), raw django.db.connection cursors,
one transaction.atomic() per write.

Phase 3.3 adds INLINE processing: a job that comes back QUEUED (newly
created, reused, or recovered from a stale RUNNING state) from either
endpoint is processed SYNCHRONOUSLY, right here, before the response is
returned -- see paper_metadata_service.process_job_inline()'s own
docstring. This means a deployment with no Background Worker service
running at all (see process_paper_metadata_jobs.py's own docstring: it
is additive and inert until a human provisions that second service) can
still make real progress purely from the UI calling these two endpoints
-- the worker, if and when it exists, simply becomes a second, redundant
claimant racing claim_next_job() against this endpoint's own
claim_job_by_id(), which is why the worker is left completely unchanged
by this phase (claim_job_by_id() is NEVER the worker's own claim path).

Permission: deliberately IsAuthenticated only -- no has_litrix_perm()
check. Unlike manual-paper-entry's reuse of the admin-facing
`trigger_sync` permission, requesting a DOI lookup is the first step of
the *researcher-facing* submission flow the Phase 1 blueprint describes,
so it must be available to any authenticated researcher, not just
admins. Tenant isolation is still fully enforced at every query --
TenantID always comes from request.user.tenant_id, never from the
client -- see paper_metadata_serializers.CreateMetadataJobSerializer,
which (via _StrictSerializer) would reject a client-supplied tenant_id
outright rather than silently ignoring it.

Internal exception messages are never surfaced to the client: a job
that fails for any reason (including an unexpected exception inside the
worker, OR inline processing here) only ever exposes a short,
pre-defined ErrorCode via GET, never the real exception text (see
process_paper_metadata_jobs.py and paper_metadata_service.process_job_inline()).
"""
from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.views import audit

from . import paper_metadata_job_queue as queue
from . import paper_metadata_service as svc
from . import paper_submission_service as submission_svc
from .paper_metadata_serializers import CreateMetadataJobSerializer


def _process_if_queued(job, tenant_id):
    """Shared by create_job()/get_job() below: if `job` came back QUEUED
    (whether newly created, reused, or just recovered from a stale
    RUNNING state by recover_stale_jobs_for_tenant()), process it inline,
    synchronously, and return its FRESH state afterward. Deliberately
    called AFTER the caller's own enqueue/read transaction has already
    committed/closed -- svc.process_job_inline() opens its own two short
    transactions around the (potentially slow) provider call, and must
    never be invoked while any OTHER transaction is still open (brief/
    Phase 2's explicit "never hold a transaction open while waiting for
    an external HTTP request" requirement, which this inline path must
    honor exactly as strictly as the worker does).

    If nothing was actually claimed (not QUEUED by the time
    process_job_inline() tried, wrong tenant, doesn't exist -- see that
    function's own docstring), `job` is returned unchanged. A RUNNING job
    is also returned unchanged -- this function is a no-op whenever
    `job.status != QUEUED`, by construction."""
    if job.status != queue.STATUS_QUEUED:
        return job
    if not svc.process_job_inline(job.job_id, tenant_id):
        return job
    with connection.cursor() as cur:
        return svc.get_job(cur, tenant_id, job.job_id)


def _check_doi_conflict(job, request):
    """DOI-identity-conflict guard (2026-12-07): once `job` SUCCEEDED with
    real provider data, checks whether an EXISTING ResearchPaper already
    holding this DOI looks like a DIFFERENT paper (see
    paper_submission_service.detect_doi_identity_conflict()'s own
    docstring) -- the researcher-facing line of defense against the same
    contamination class a title-based DOI enrichment can cause elsewhere
    (see affiliation_verifier.py's resolve_doi_by_title() hardening),
    independent of whether every such root cause has been fixed yet.

    Runs in its own short transaction -- same reasoning as
    _process_if_queued() above: never hold a transaction open longer
    than one pure-DB step needs, and this makes no network call either.
    Writes an audit() entry (its own cursor, Django-view-layer-only -- see
    paper_submission_service's own module docstring on the audit()/cursor
    split) exactly once: `newlyFlagged` is only True on the specific call
    whose UPDATE actually flagged the paper, never on a later poll of the
    same job (detect_doi_identity_conflict()'s own UPDATE is idempotent).

    Returns the conflict dict (for the response) or None."""
    if job.status != queue.STATUS_SUCCEEDED or not job.result_payload:
        return None
    with transaction.atomic():
        with connection.cursor() as cur:
            conflict = submission_svc.detect_doi_identity_conflict(
                cur, job.doi, job.result_payload)
    if conflict and conflict.get('newlyFlagged'):
        audit(
            user_id=request.user.user_id,
            tenant_id=request.user.tenant_id,
            action='paper.doi_identity_conflict_flagged',
            target_type='ResearchPaper',
            target_id=conflict['paperId'],
            metadata={
                'doi': job.doi,
                'reasons': conflict['reasons'],
                'existingTitle': (conflict.get('existingTitle') or '')[:200],
                'freshTitle': (conflict.get('freshTitle') or '')[:200],
            },
            request=request,
        )
    return conflict


def _job_response_data(job, user, doi_conflict=None):
    """Shared by create_job()/get_job() below: job.to_dict() plus the
    advisory-only, NEW-path author-position suggestion for the
    REQUESTING user (`user`, not necessarily job.requested_by_user_id --
    get_job_for_tenant() scopes a job to the tenant, not to its original
    requester, so any teammate viewing it gets the suggestion computed
    against their OWN Orcid_ID) -- see
    paper_submission_service.compute_suggested_author_order()'s own
    docstring. Never enforced here or anywhere else; the client still
    freely sets (or omits) researcherAuthorOrder at submission time.

    Phase 3.3 review fix 1: create_job() now returns this SAME shape as
    get_job() -- inline processing usually finishes within the create
    call itself (see _process_if_queued() above), so the client should
    not need a second GET just to learn the suggestion.

    `doiConflict` (2026-12-07): True when _check_doi_conflict() found the
    DOI already belongs to an existing paper whose data contradicts the
    fresh provider payload -- the client must treat this the same as a
    FAILED job (refuse to offer NEW or CLAIM) and show a neutral message,
    never the conflict detail itself (that lives only in the audit log
    for an administrator)."""
    data = job.to_dict()
    data['suggestedAuthorOrder'] = submission_svc.compute_suggested_author_order(
        job.result_payload, getattr(user, 'orcid_id', None))
    data['doiConflict'] = doi_conflict is not None
    return data


# POST /api/paper-metadata/jobs/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_job(request):
    serializer = CreateMetadataJobSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                # Phase 3.3: tenant-scoped stale-RUNNING recovery, in the
                # SAME short transaction as the enqueue below (both are
                # pure DB operations, no network -- combining them avoids
                # an extra round trip without ever holding a transaction
                # open across the provider call that might follow).
                svc.recover_stale_jobs_for_tenant(cur, request.user.tenant_id)
                job, _created = svc.request_metadata_job(
                    cur, request.user, serializer.validated_data['doi'],
                )
    except svc.InvalidDoi:
        return Response({'error': 'invalid_doi'}, status=http.HTTP_400_BAD_REQUEST)

    job = _process_if_queued(job, request.user.tenant_id)
    doi_conflict = _check_doi_conflict(job, request)
    return Response(_job_response_data(job, request.user, doi_conflict),
                     status=http.HTTP_202_ACCEPTED)


# GET /api/paper-metadata/jobs/<int:job_id>/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_job(request, job_id: int):
    with transaction.atomic():
        with connection.cursor() as cur:
            # Phase 3.3: tenant-scoped stale-RUNNING recovery before the
            # read -- a job this same tenant left RUNNING (crashed inline
            # attempt, or a dead worker) is recovered to QUEUED/FAILED
            # right here, so _process_if_queued() below can immediately
            # make progress on it rather than the client having to wait
            # for the worker's own periodic sweep.
            svc.recover_stale_jobs_for_tenant(cur, request.user.tenant_id)
            job = svc.get_job(cur, request.user.tenant_id, job_id)

    if job is None:
        return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)

    job = _process_if_queued(job, request.user.tenant_id)
    doi_conflict = _check_doi_conflict(job, request)
    return Response(_job_response_data(job, request.user, doi_conflict))
