"""
Phase 3.5, Slice 1 -- Affiliation Attestation & Reviewer Queue HTTP API.
REVIEWER_DIRECT entry point only.

    GET  /api/affiliation-review/papers/                  -> the reviewer
         queue: ResearchPaper rows with AffiliationVerified IS NULL,
         tenant-scoped (Authors -> Users.TenantID -- see
         affiliation_review_service.py's own warning), default
         ?year_min=2024, plus optional ?departmentId=&hasDoi=&source=&
         q=&limit=&offset=. `q` searches title, DOI, author and member
         names, and the paper ID.
    POST /api/affiliation-review/papers/<id>/decide/       -> REVIEWER_DIRECT:
         {"decision": true|false, "reason": "..."} -> writes
         AffiliationVerified on the paper and one AffiliationAttestation
         row (Status='APPROVED' immediately -- see service module
         docstring for why there is no PENDING state for this entry
         point).

Permission: `review_affiliation`, checked inside the service layer (not
by a DRF permission_classes gate) so the SAME conflict-of-interest and
tenant-scoping checks apply uniformly regardless of how the endpoint is
reached -- mirrors paper_submission_views.py's own posture (IsAuthenticated
at the decorator level, the real authorization decided server-side,
deeper in the call).

Pattern mirrors paper_submission_views.py exactly: @api_view +
permission_classes([IsAuthenticated]), raw django.db.connection cursors,
one transaction.atomic() per write, audit() called directly AFTER a
successful write (never inside the atomic block), every notification
scheduled via transaction.on_commit() from INSIDE that same atomic block.
"""
import logging

from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.views import audit

from . import affiliation_review_notifications as notifications
from . import affiliation_review_service as svc
from .affiliation_review_serializers import DecideReviewerDirectSerializer

logger = logging.getLogger(__name__)

_ERROR_STATUS = {
    "permission_denied": http.HTTP_403_FORBIDDEN,
    "conflict_of_interest": http.HTTP_403_FORBIDDEN,
    "not_found": http.HTTP_404_NOT_FOUND,
    "illegal_transition": http.HTTP_409_CONFLICT,
    "reason_required": http.HTTP_400_BAD_REQUEST,
    "invalid_decision_value": http.HTTP_400_BAD_REQUEST,
    "invalid_query_param": http.HTTP_400_BAD_REQUEST,
}


def _error_response(exc: "svc.AffiliationReviewError"):
    return Response(
        {"error": exc.code, "message": exc.message},
        status=_ERROR_STATUS.get(exc.code, http.HTTP_400_BAD_REQUEST),
    )


def _parse_int(params, key, default=None):
    raw = params.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise svc.AffiliationReviewError("invalid_query_param", f"{key} must be an integer")


def _parse_bool(params, key, default=None):
    raw = params.get(key)
    if raw is None or raw == "":
        return default
    lowered = str(raw).strip().lower()
    if lowered in ("true", "1"):
        return True
    if lowered in ("false", "0"):
        return False
    raise svc.AffiliationReviewError("invalid_query_param", f"{key} must be true or false")


# GET /api/affiliation-review/papers/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def null_affiliation_papers(request):
    params = request.GET
    try:
        # yearMin needs THREE distinguishable states, not two: omitted
        # entirely -> the default (2024, per the brief's stated priority);
        # present but EMPTY ('yearMin=') -> explicitly "All years" (the
        # frontend's own "All years" filter option sends exactly this, to
        # bypass the default without the caller having to know what the
        # default even is); present with a value -> that value. A plain
        # _parse_int(..., default=2024) cannot express the middle case
        # (it treats "" the same as "omitted" and returns the default),
        # so this one param is parsed inline instead of via that helper.
        if 'yearMin' in params:
            raw_year_min = params.get('yearMin')
            if raw_year_min == '':
                year_min = None
            else:
                try:
                    year_min = int(raw_year_min)
                except (TypeError, ValueError):
                    raise svc.AffiliationReviewError(
                        "invalid_query_param", "yearMin must be an integer, or empty for all years")
        else:
            year_min = 2024
        department_id = _parse_int(params, 'departmentId', default=None)
        has_doi = _parse_bool(params, 'hasDoi', default=None)
        source = params.get('source') or None
        limit = _parse_int(params, 'limit', default=50)
        offset = _parse_int(params, 'offset', default=0)

        with connection.cursor() as cur:
            papers, total = svc.list_null_affiliation_papers(
                cur, request.user, year_min=year_min, department_id=department_id,
                has_doi=has_doi, source=source, limit=limit, offset=offset,
                q=params.get('q'),
            )
    except svc.AffiliationReviewError as exc:
        return _error_response(exc)

    return Response({"papers": papers, "total": total, "limit": limit, "offset": offset})


# GET /api/affiliation-review/papers/<id>/wos-evidence/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def wos_evidence(request, paper_id: int):
    try:
        with connection.cursor() as cur:
            evidence = svc.get_wos_evidence(cur, request.user, paper_id)
    except svc.AffiliationReviewError as exc:
        return _error_response(exc)
    return Response({"evidence": evidence})


# POST /api/affiliation-review/papers/<id>/decide/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def decide_reviewer_direct(request, paper_id: int):
    serializer = DecideReviewerDirectSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({'error': 'invalid_request', 'details': serializer.errors},
                         status=http.HTTP_400_BAD_REQUEST)
    decision = serializer.validated_data['decision']
    reason = serializer.validated_data['reason']

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                result = svc.decide_reviewer_direct(cur, request.user, paper_id, decision, reason)
                transaction.on_commit(
                    lambda: notifications.notify_reviewer_direct_decision(result["attestationId"]))
                for superseded_id in result["supersededAttestationIds"]:
                    transaction.on_commit(
                        lambda sid=superseded_id: notifications.notify_attestation_superseded(sid))
    except svc.AffiliationReviewError as exc:
        return _error_response(exc)
    except Exception:
        # Never surface the raw exception to the client -- same posture as
        # paper_submission_views.approve_submission()'s own catch-all. The
        # transaction has already rolled back by the time this is reached.
        logger.exception("decide_reviewer_direct failed for PaperID %s", paper_id)
        return Response(
            {'error': 'decision_error', 'message': 'the decision could not be recorded; no changes were made'},
            status=http.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    audit(
        user_id=request.user.user_id, tenant_id=request.user.tenant_id,
        action='affiliation_review.reviewer_direct_decision', target_type='ResearchPaper',
        target_id=paper_id,
        metadata={'attestationId': result['attestationId'], 'decision': decision, 'reason': reason},
        request=request,
    )
    return Response({
        'ok': True, 'paperId': paper_id, 'attestationId': result['attestationId'],
        'decision': decision, 'supersededAttestationIds': result['supersededAttestationIds'],
    })
