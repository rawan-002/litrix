"""
DOI metadata job HTTP API (Phase 2 of DOI-Based Research Submission).

    POST /api/paper-metadata/jobs/        -> enqueue (or reuse) a lookup job, 202
    GET  /api/paper-metadata/jobs/<id>/    -> job status/result, tenant-scoped

Pattern mirrors manual_paper_views.py exactly: @api_view +
permission_classes([IsAuthenticated]), raw django.db.connection cursors,
one transaction.atomic() per write. Neither endpoint ever calls CrossRef
or OpenAlex itself -- enqueueing a job is instant; the actual metadata
lookup happens entirely in process_paper_metadata_jobs.py (the Render
worker), never inside an HTTP request/response cycle. This is the
explicit point of this phase.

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
worker) only ever exposes a short, pre-defined ErrorCode via GET, never
the real exception text (see process_paper_metadata_jobs.py).
"""
from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import paper_metadata_service as svc
from . import paper_submission_service as submission_svc
from .paper_metadata_serializers import CreateMetadataJobSerializer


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
                job, _created = svc.request_metadata_job(
                    cur, request.user, serializer.validated_data['doi'],
                )
    except svc.InvalidDoi:
        return Response({'error': 'invalid_doi'}, status=http.HTTP_400_BAD_REQUEST)

    return Response(job.to_dict(), status=http.HTTP_202_ACCEPTED)


# GET /api/paper-metadata/jobs/<int:job_id>/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_job(request, job_id: int):
    with connection.cursor() as cur:
        job = svc.get_job(cur, request.user.tenant_id, job_id)

    if job is None:
        return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)

    data = job.to_dict()
    # Phase 3.3 review fix 2: advisory-only, NEW-path author-position
    # suggestion for the REQUESTING user (request.user, not necessarily
    # job.requested_by_user_id -- get_job_for_tenant() scopes this job to
    # the tenant, not to its original requester, so any teammate viewing
    # it gets the suggestion computed against their OWN Orcid_ID) -- see
    # paper_submission_service.compute_suggested_author_order()'s own
    # docstring. Never enforced here or anywhere else; the client still
    # freely sets (or omits) researcherAuthorOrder at submission time.
    data['suggestedAuthorOrder'] = submission_svc.compute_suggested_author_order(
        job.result_payload, getattr(request.user, 'orcid_id', None))
    return Response(data)
