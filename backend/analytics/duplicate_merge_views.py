"""
Phase 5D -- duplicate-paper detection / merge-plan review / merge-approval /
merge-execution HTTP API.

    GET  /api/duplicates/candidates/                          -> list candidate groups (tenant-scoped)
    GET  /api/duplicates/pairs/<a>/<b>/plan/                   -> plan + fingerprint for one pair
    POST /api/duplicates/approvals/                            -> create a PENDING approval
    GET  /api/duplicates/approvals/                            -> list approvals (default status=PENDING)
    GET  /api/duplicates/approvals/<id>/                       -> retrieve one approval
    POST /api/duplicates/approvals/<id>/approve/                -> PENDING -> APPROVED
    POST /api/duplicates/approvals/<id>/reject/                 -> PENDING -> REJECTED
    POST /api/duplicates/approvals/<id>/execute/                -> run the approved merge

Pattern mirrors backend/analytics/reconciliation_views.py exactly:
@api_view + explicit permission_classes([IsAuthenticated]), a module-level
permission-check function, raw django.db.connection cursors, one
transaction.atomic() per write, audit() left to whichever protected
function already calls it (never called directly from here).

This file contains NO merge/approval business logic of its own -- every
endpoint is: authenticate -> check permission -> validate input ->
call an existing protected-file function (via duplicate_merge_service.py
for the few read-only queries that don't exist yet) -> translate the
result into an HTTP response. backend/tools/merge_executor.py,
dedup_papers.py, and merge_approval.py are never modified by this file.
"""
from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import duplicate_merge_service as svc
from .duplicate_merge_serializers import (
    ApprovalDecisionSerializer,
    CreateApprovalSerializer,
    ExecuteMergeSerializer,
)

import sys
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import merge_approval as ma  # noqa: E402
from merge_executor import (  # noqa: E402
    EXEC_BLOCKED_ALREADY_EXECUTED, EXEC_BLOCKED_APPROVAL_NOT_APPROVED,
    EXEC_BLOCKED_APPROVAL_REVERSED, EXEC_BLOCKED_AUTHOR_CONFLICT,
    EXEC_BLOCKED_CROSS_TENANT, EXEC_BLOCKED_DEPENDENCY_GAP,
    EXEC_BLOCKED_HISTORY_AMBIGUOUS, EXEC_BLOCKED_INVALID_IDENTITY,
    EXEC_BLOCKED_JOURNAL_CONFLICT, EXEC_BLOCKED_MISSING_ROW,
    EXEC_BLOCKED_NO_APPROVAL, EXEC_BLOCKED_PERMISSION_DENIED,
    EXEC_BLOCKED_CITATIONS_CONFLICT,
    EXEC_BLOCKED_PREFLIGHT_FAILED, EXEC_BLOCKED_REPORT_DECISION_CONFLICT,
    EXEC_BLOCKED_SELF_MERGE, EXEC_BLOCKED_WOS_RECORD_CONFLICT,
    execute_approved_merge,
)


# Permission helper -- same shape as reconciliation_views._can_reconcile()
# and campaign_views' own convention, but reuses merge_approval.py's
# can_approve_merge() directly rather than redefining an equivalent check:
# this project has no distinct permission code for duplicate-merge review
# (grep-confirmed: only "manage_users" and the Admin/Dean/HoD user_type
# shortcut exist anywhere relevant), and inventing one now would need a
# new Permission/RolePermission row this phase has no product mandate to
# create (same reasoning Phase 4H/4I already applied when they chose to
# reuse manage_users for create_pending_approval()/approve_pending()
# instead of inventing a merge-specific permission). The SAME permission
# gates viewing candidates, reviewing plans, creating/approving/rejecting
# approvals, AND executing -- see the implementation report's "Permission
# model" section for why this is a documented decision, not an oversight,
# and the "do not assume hiding frontend buttons provides security" note:
# every one of these checks is server-side, in the view or in the
# protected function it calls, never only a frontend affordance.
def _can_review_duplicates(user):
    return ma.can_approve_merge(user)


# merge_executor.py's ExecutionResult.blocked_reason values -> HTTP status.
# PERMISSION_DENIED is the only 403; everything else is either "the thing
# you asked about doesn't exist/match" (404) or "a real business-rule
# state currently blocks this" (409) -- never a raw 500, and never the
# underlying exception text.
_BLOCKED_REASON_STATUS = {
    EXEC_BLOCKED_PERMISSION_DENIED: http.HTTP_403_FORBIDDEN,
    EXEC_BLOCKED_NO_APPROVAL: http.HTTP_404_NOT_FOUND,
    EXEC_BLOCKED_MISSING_ROW: http.HTTP_404_NOT_FOUND,
    EXEC_BLOCKED_SELF_MERGE: http.HTTP_400_BAD_REQUEST,
    EXEC_BLOCKED_INVALID_IDENTITY: http.HTTP_400_BAD_REQUEST,
    EXEC_BLOCKED_APPROVAL_REVERSED: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_APPROVAL_NOT_APPROVED: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_ALREADY_EXECUTED: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_HISTORY_AMBIGUOUS: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_CROSS_TENANT: http.HTTP_403_FORBIDDEN,
    EXEC_BLOCKED_PREFLIGHT_FAILED: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_JOURNAL_CONFLICT: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_AUTHOR_CONFLICT: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_DEPENDENCY_GAP: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_REPORT_DECISION_CONFLICT: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_CITATIONS_CONFLICT: http.HTTP_409_CONFLICT,
    EXEC_BLOCKED_WOS_RECORD_CONFLICT: http.HTTP_409_CONFLICT,
}

# merge_approval.py OperationResult.error values (string prefixes) -> status.
_APPROVAL_ERROR_STATUS = {
    "not_found": http.HTTP_404_NOT_FOUND,
    "permission_denied": http.HTTP_403_FORBIDDEN,
    "tenant_unresolved": http.HTTP_400_BAD_REQUEST,
    "self_merge_rejected": http.HTTP_400_BAD_REQUEST,
    "cross_tenant_rejected": http.HTTP_403_FORBIDDEN,
    "already_executed": http.HTTP_409_CONFLICT,
    "illegal_transition": http.HTTP_409_CONFLICT,
    "fingerprint_mismatch": http.HTTP_409_CONFLICT,
}


def _approval_error_status(error_code):
    if not error_code:
        return http.HTTP_400_BAD_REQUEST
    prefix = error_code.split(":", 1)[0]
    return _APPROVAL_ERROR_STATUS.get(prefix, http.HTTP_400_BAD_REQUEST)


def _approval_to_dict(a):
    if a is None:
        return None
    return {
        "approvalId": a.approval_id,
        "survivorPaperId": a.survivor_paper_id,
        "loserPaperId": a.loser_paper_id,
        "planId": a.plan_id,
        "planFingerprint": a.plan_fingerprint,
        "approvalVersion": a.approval_version,
        "tenantId": a.tenant_id,
        "status": a.status,
        "reviewedByUserId": a.reviewed_by_user_id,
        "reviewedAt": a.reviewed_at.isoformat() if a.reviewed_at else None,
        "reviewerNotes": a.reviewer_notes,
        "revokedByUserId": a.revoked_by_user_id,
        "revokedAt": a.revoked_at.isoformat() if a.revoked_at else None,
        "revocationReason": a.revocation_reason,
        "executedAt": a.executed_at.isoformat() if a.executed_at else None,
        "executionAuditLogId": a.execution_audit_log_id,
        "createdAt": a.created_at.isoformat() if a.created_at else None,
    }


# ---------------------------------------------------------------------------
# A. Duplicate detection
# ---------------------------------------------------------------------------

# GET /api/duplicates/candidates/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_candidates(request):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    # Phase 5O: tenant_id comes ONLY from request.user (never from query
    # params or any other client-supplied value -- this view never reads
    # a "tenant_id" from request.GET at all, so there is nothing for a
    # client to override). dp.load_papers_for_tenant() already refuses a
    # falsy tenant_id with ValueError as a last-resort guard deep in
    # candidate discovery; this check exists one layer higher so a
    # missing/invalid tenant_id fails as an ordinary 400 response here,
    # never an unhandled 500 from that deeper guard. In practice
    # accounts.User.tenant_id is a non-nullable IntegerField (default=1),
    # so an authenticated request can't actually reach this branch today
    # -- it is defense-in-depth, not a gap this phase found exploitable.
    tenant_id = getattr(request.user, 'tenant_id', None)
    if not tenant_id:
        return Response({'error': 'missing_tenant'}, status=http.HTTP_400_BAD_REQUEST)

    try:
        threshold = float(request.GET.get('threshold', 0.90))
        if not (0.0 < threshold <= 1.0):
            raise ValueError
    except ValueError:
        return Response({'error': 'invalid_threshold'}, status=http.HTTP_400_BAD_REQUEST)

    confidence_filter = request.GET.get('confidence') or None
    if confidence_filter not in (None, 'high', 'review'):
        return Response({'error': 'invalid_confidence_filter'}, status=http.HTTP_400_BAD_REQUEST)

    try:
        limit = min(int(request.GET.get('limit', 25)), 200)
        offset = max(int(request.GET.get('offset', 0)), 0)
    except ValueError:
        return Response({'error': 'invalid_pagination'}, status=http.HTTP_400_BAD_REQUEST)

    with connection.cursor() as cur:
        groups = svc.list_candidate_groups(cur, tenant_id, threshold, confidence_filter)

    total = len(groups)
    page = groups[offset:offset + limit]
    return Response({'count': total, 'limit': limit, 'offset': offset, 'results': page})


# ---------------------------------------------------------------------------
# B. Merge plan review
# ---------------------------------------------------------------------------

# GET /api/duplicates/pairs/<int:paper_a>/<int:paper_b>/plan/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_merge_plan(request, paper_a: int, paper_b: int):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    with connection.cursor() as cur:
        plan, error = svc.get_plan_for_pair(cur, request.user.tenant_id, paper_a, paper_b)

    if error == 'not_found':
        return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)
    return Response(plan)


# ---------------------------------------------------------------------------
# C. Merge approval
# ---------------------------------------------------------------------------

# GET  /api/duplicates/approvals/?status=PENDING&limit=&offset=  -> list
# POST /api/duplicates/approvals/                                 -> create
# Combined list+create on one path, matching campaign_views.campaign_list_create's
# exact existing convention (single @api_view(['GET', 'POST']) dispatching
# on request.method) rather than inventing a new URL-routing shape.
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def approvals_list_create(request):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        return _list_approvals(request)
    return _create_approval(request)


def _create_approval(request):
    serializer = CreateApprovalSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    v = serializer.validated_data

    with transaction.atomic():
        with connection.cursor() as cur:
            result = svc.create_approval_for_tenant(
                cur, request.user, v['survivor_id'], v['loser_id'], v['plan_id'], v['plan_fingerprint'],
            )
            if not result.ok:
                transaction.set_rollback(True)

    if not result.ok:
        return Response({'error': result.error}, status=_approval_error_status(result.error))
    return Response(_approval_to_dict(result.approval), status=http.HTTP_201_CREATED)


def _list_approvals(request):
    status_filter = request.GET.get('status', 'PENDING').upper()
    if status_filter == 'ALL':
        status_filter = None
    elif status_filter not in ma.ALL_STATUSES:
        return Response({'error': 'invalid_status'}, status=http.HTTP_400_BAD_REQUEST)

    try:
        limit = min(int(request.GET.get('limit', 50)), 200)
        offset = max(int(request.GET.get('offset', 0)), 0)
    except ValueError:
        return Response({'error': 'invalid_pagination'}, status=http.HTTP_400_BAD_REQUEST)

    with connection.cursor() as cur:
        approvals = svc.list_approvals_for_tenant(cur, request.user.tenant_id, status_filter, limit, offset)

    return Response({'results': [_approval_to_dict(a) for a in approvals]})


# GET /api/duplicates/approvals/<int:approval_id>/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_approval(request, approval_id: int):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    with connection.cursor() as cur:
        approval = svc.get_approval_for_tenant(cur, request.user.tenant_id, approval_id)

    if approval is None:
        return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)
    return Response(_approval_to_dict(approval))


# POST /api/duplicates/approvals/<int:approval_id>/approve/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def approve_approval(request, approval_id: int):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    serializer = ApprovalDecisionSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    v = serializer.validated_data

    with transaction.atomic():
        with connection.cursor() as cur:
            result = ma.approve_pending(
                cur, request.user, approval_id, v['expected_plan_fingerprint'], notes=v.get('notes'),
            )
            if not result.ok:
                transaction.set_rollback(True)

    if not result.ok:
        return Response({'error': result.error}, status=_approval_error_status(result.error))
    return Response(_approval_to_dict(result.approval))


# POST /api/duplicates/approvals/<int:approval_id>/reject/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def reject_approval(request, approval_id: int):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    serializer = ApprovalDecisionSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    v = serializer.validated_data

    with transaction.atomic():
        with connection.cursor() as cur:
            result = ma.reject_pending(
                cur, request.user, approval_id, v['expected_plan_fingerprint'], notes=v.get('notes'),
            )
            if not result.ok:
                transaction.set_rollback(True)

    if not result.ok:
        return Response({'error': result.error}, status=_approval_error_status(result.error))
    return Response(_approval_to_dict(result.approval))


# ---------------------------------------------------------------------------
# D. Merge execution
# ---------------------------------------------------------------------------

# POST /api/duplicates/approvals/<int:approval_id>/execute/
#
# Deliberately NOT /api/duplicates/merge/ with survivor_id/loser_id in the
# body -- the ONLY way to reach execute_approved_merge() through this API
# is by the ApprovalID of an existing, tenant-scoped MergeApproval row.
# survivor_id/loser_id are looked up FROM that row, never accepted from the
# request. execute_approved_merge() itself re-validates everything live
# (permission, approval status, tenant, fingerprint, idempotency,
# conflicts) before writing anything -- this view does not re-implement or
# weaken any of that; it only resolves the approval and translates the
# result.
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def execute_merge(request, approval_id: int):
    if not _can_review_duplicates(request.user):
        return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)

    serializer = ExecuteMergeSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    expected_fp = serializer.validated_data['expected_plan_fingerprint']

    with connection.cursor() as cur:
        approval = svc.get_approval_for_tenant(cur, request.user.tenant_id, approval_id)
    if approval is None:
        return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                result = execute_approved_merge(
                    cur, request.user, approval.survivor_paper_id, approval.loser_paper_id, expected_fp,
                )
                if not result.ok:
                    transaction.set_rollback(True)
    except Exception:
        # Never surface the raw exception (RuntimeError on a profile-
        # preservation violation or a bad audit-evidence read-back, etc.)
        # to the client -- the transaction has already rolled back by the
        # time this is reached (transaction.atomic()'s own __exit__
        # handles that). Server-side logging of the real exception is a
        # follow-up (see the implementation report's "Error handling"
        # section -- not wired up in this phase).
        return Response(
            {'error': 'execution_error', 'message': 'the merge could not be completed; no changes were made'},
            status=http.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if not result.ok:
        status_code = _BLOCKED_REASON_STATUS.get(result.blocked_reason, http.HTTP_409_CONFLICT)
        return Response(
            {'ok': False, 'blockedReason': result.blocked_reason, 'detail': result.detail},
            status=status_code,
        )
    return Response({
        'ok': True,
        'approvalId': result.approval_id,
        'auditLogId': result.audit_log_id,
    })
