"""
Manual paper-entry HTTP API.

    POST /api/manual-papers/check-duplicates/   -> preview duplicate candidates (read-only)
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
from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.views import audit

from . import manual_paper_service as svc
from .manual_paper_serializers import CheckDuplicatesSerializer, CreateManualPaperSerializer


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

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                paper_id = svc.create_manual_paper(cur, request.user, v)
    except svc.DuplicateDoiConflict as exc:
        return Response(
            {'error': 'doi_conflict', 'existingPaper': _candidate_summary({**exc.existing_paper, 'doi': None})},
            status=http.HTTP_409_CONFLICT,
        )
    except svc.TitleDuplicatesFound as exc:
        return Response(
            {'error': 'duplicate_candidates_found',
             'titleCandidates': [_candidate_summary(c) for c in exc.candidates]},
            status=http.HTTP_409_CONFLICT,
        )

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
