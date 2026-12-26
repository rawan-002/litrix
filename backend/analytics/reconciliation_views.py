"""
Admin author-reconciliation endpoints — the page where an admin works
through author matches that were not strong enough to link automatically
(author_linking.py), one at a time.

    GET  /api/admin/author-review-queue/                        → one page of items
    GET  /api/admin/author-review-queue/stats/                  → counters
    POST /api/admin/author-review-queue/<id>/decide/            → CONFIRM / REJECT / SKIP
    POST /api/admin/author-review-queue/unlinked/<id>/confirm/  → link again a
         member who was unlinked by hand (<id> is the "Authors" row)

Admin only (user_type = 'Admin'), and only papers and members of the admin's
own tenant. Papers excluded as 'wrong_author' are included, because a
suggestion may be about their real author; papers excluded for any other
reason are not shown and cannot be decided.

Every check runs before the first write: returning a Response inside
transaction.atomic() COMMITS, so nothing may be written before a refusal.
"""
import re

from django.db import connection, transaction
from rest_framework import status as http
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

import author_linking
from accounts.views import audit

_VISIBLE = 'rp."TenantID" = %s AND (rp."ExcludedReason" IS NULL OR rp."ExcludedReason" = \'wrong_author\')'

# "Authors" rows whose member was unlinked by hand: who it was is in the text.
_UNLINKED_USER = '''substring(a."MappingCriteria" from '^unlinked_.*_was_user_([0-9]+)$')'''

# Suggestions written by the matching used before author_linking.py.
_OLD_REASONS = {
    'orcid_match': "An online profile with the member's ORCID lists this paper",
    'openalex_match': "The member's OpenAlex profile lists this paper",
    'name_albaha_match': 'Only the name and an Al-Baha address agree',
    'fuzzy_name_match': 'Only a similar name',
}

# What a person may still change. CONFIRMED is final here.
_ALLOWED = {
    'PENDING': ('CONFIRMED', 'REJECTED', 'SKIPPED'),
    'SKIPPED': ('CONFIRMED', 'REJECTED'),
    'REJECTED': ('CONFIRMED',),
}


def _is_admin(user) -> bool:
    return user.is_authenticated and user.user_type == 'Admin'


def _denied():
    return Response({'error': 'permission_denied'}, status=http.HTTP_403_FORBIDDEN)


_MEMBER_COLUMNS = '''
    COALESCE(NULLIF(u."ScholarDisplayName", ''),
             NULLIF(TRIM(CONCAT(u."FirstName", ' ', u."LastName")), ''), u."FullName_Ar") AS member,
    (SELECT d."DepartmentName" FROM "Works_In" w JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
     WHERE w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
     ORDER BY w."StartDate" DESC NULLS LAST, w."DepartmentID" LIMIT 1) AS department
'''


def _rows(cur, sql, params):
    cur.execute(sql, params)
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, r)) for r in cur.fetchall()]


def _item(r):
    reason = r['reason']
    return {
        'reviewId':            r.get('review_id'),
        'authorLinkId':        r.get('author_link_id'),
        'paperId':             r['paper_id'],
        'paperTitle':          r['title'] or '',
        'doi':                 r['doi'],
        'pubYear':             r['pub_year'],
        # Only what is printed on the paper. Empty means there is none; the
        # member's own name is never shown in its place.
        'scrapedName':         (r['printed_name'] or '').strip() or None,
        'scrapedAffiliation':  r['printed_address'],
        'hasAuthorList':       reason != 'no_author_list',
        'suggestedUserId':     r['user_id'],
        'suggestedName':       (r['member'] or '').strip() or None,
        'suggestedDepartment': r['department'],
        'suggestedCriteria':   reason,
        'reason':              author_linking.REASONS.get(reason) or _OLD_REASONS.get(reason) or reason,
        'excludedAsWrongAuthor': r['excluded'] == author_linking.WRONG_AUTHOR,
        'status':              r['status'],
        'createdAt':           r['created_at'].isoformat() if r['created_at'] else None,
    }


_PAGE_SIZE, _MAX_PAGE_SIZE = 20, 200

# Where the next page starts: after this queue row (q) or this unlinked
# "Authors" row (u). By ID and not by offset, because a decided item leaves the
# list and an offset would then skip one.
_CURSOR_RE = re.compile(r'(q|u)-([1-9][0-9]{0,9})')
_MAX_ID = 2**31 - 1


def _parse_cursor(text, has_unlinked):
    """(part, last ID already sent), or None when it is not a valid cursor."""
    m = _CURSOR_RE.fullmatch(text)
    if not m or int(m.group(2)) > _MAX_ID or (m.group(1) == 'u' and not has_unlinked):
        return None
    return m.group(1), int(m.group(2))


# GET /api/admin/author-review-queue/?status=&cursor=&limit=
# {"items": [...], "nextCursor": string or null}. Queue rows come first, newest
# first; REJECTED and ALL continue with the members unlinked by hand.
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def review_queue_list(request):
    if not _is_admin(request.user):
        return _denied()

    status_filter = request.GET.get('status', 'PENDING').upper()
    if status_filter not in ('PENDING', 'CONFIRMED', 'REJECTED', 'SKIPPED', 'ALL'):
        return Response({'error': 'invalid_status'}, status=http.HTTP_400_BAD_REQUEST)

    has_unlinked = status_filter in ('REJECTED', 'ALL')
    part, after = 'q', _MAX_ID + 1
    if 'cursor' in request.GET:
        cursor = _parse_cursor(request.GET['cursor'], has_unlinked)
        if not cursor:
            return Response({'error': 'invalid_cursor'}, status=http.HTTP_400_BAD_REQUEST)
        part, after = cursor

    try:
        limit = max(1, min(int(request.GET.get('limit', _PAGE_SIZE)), _MAX_PAGE_SIZE))
    except ValueError:
        limit = _PAGE_SIZE
    wanted = limit + 1  # the extra row only tells whether there is a next page

    tenant_id = request.user.tenant_id
    with connection.cursor() as cur:
        rows = [] if part == 'u' else _rows(cur, f'''
            SELECT q."ReviewID" AS review_id, q."PaperID" AS paper_id, rp."Title" AS title, rp."DOI" AS doi,
                   rp."PubYear" AS pub_year, rp."ExcludedReason" AS excluded, q."ScrapedName" AS printed_name,
                   q."ScrapedAffiliation" AS printed_address, u."UserID" AS user_id,
                   q."SuggestedCriteria" AS reason, q."Status" AS status, q."CreatedAt" AS created_at,
                   {_MEMBER_COLUMNS}
            FROM "AuthorReviewQueue" q
            JOIN "ResearchPaper" rp ON rp."PaperID" = q."PaperID"
            LEFT JOIN "Users" u     ON u."UserID" = q."SuggestedUserID" AND u."TenantID" = rp."TenantID"
            WHERE {_VISIBLE} AND (%s = 'ALL' OR q."Status" = %s) AND q."ReviewID" < %s
            ORDER BY q."ReviewID" DESC
            LIMIT %s
        ''', [tenant_id, status_filter, status_filter, after, wanted])
        if has_unlinked and len(rows) < wanted:
            rows += _rows(cur, f'''
                SELECT a."AuthorLinkID" AS author_link_id, a."PaperID" AS paper_id, rp."Title" AS title,
                       rp."DOI" AS doi, rp."PubYear" AS pub_year, rp."ExcludedReason" AS excluded,
                       a."AuthorNameRaw" AS printed_name, a."AffiliationRaw" AS printed_address,
                       u."UserID" AS user_id, 'unlinked_by_hand' AS reason, 'UNLINKED' AS status,
                       NULL::timestamptz AS created_at, {_MEMBER_COLUMNS}
                FROM "Authors" a
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                JOIN "Users" u ON u."UserID"::text = {_UNLINKED_USER} AND u."TenantID" = rp."TenantID"
                WHERE {_VISIBLE} AND a."UserID" IS NULL AND a."AuthorLinkID" < %s
                  AND NOT EXISTS (SELECT 1 FROM "Authors" l
                                  WHERE l."PaperID" = a."PaperID" AND l."UserID" = u."UserID")
                  AND NOT EXISTS (SELECT 1 FROM "AuthorReviewQueue" q
                                  WHERE q."PaperID" = a."PaperID" AND q."SuggestedUserID" = u."UserID")
                ORDER BY a."AuthorLinkID" DESC
                LIMIT %s
            ''', [tenant_id, after if part == 'u' else _MAX_ID + 1, wanted - len(rows)])

    page, next_cursor = rows[:limit], None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = f"q-{last['review_id']}" if last.get('review_id') else f"u-{last['author_link_id']}"
    return Response({'items': [_item(r) for r in page], 'nextCursor': next_cursor})


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------

def _member_in_tenant(cur, user_id, tenant_id):
    cur.execute('SELECT 1 FROM "Users" WHERE "UserID" = %s AND "TenantID" = %s', [user_id, tenant_id])
    return cur.fetchone() is not None


def _link_member(cur, paper_id, user_id, printed_name):
    """The person's decision to link. The caller has locked the paper and made
    every check. Returns what happens to the paper's verification:
    'will_verify', 'needs_manual_review' (another lock is on the paper and
    stays), or 'unchanged' (the paper already has a verdict)."""
    # The member's own unlinked row comes back to life, so the author is not
    # listed twice.
    cur.execute(f'''
        UPDATE "Authors" SET "UserID" = %s, "MappingConfidence" = 1.0, "MappingCriteria" = 'admin_reconcile',
                             "Is_Verified" = TRUE
        WHERE "AuthorLinkID" = (SELECT a."AuthorLinkID" FROM "Authors" a
                                WHERE a."PaperID" = %s AND a."UserID" IS NULL AND {_UNLINKED_USER} = %s
                                ORDER BY a."AuthorLinkID" LIMIT 1)
          AND NOT EXISTS (SELECT 1 FROM "Authors" l WHERE l."PaperID" = %s AND l."UserID" = %s)
    ''', [user_id, paper_id, str(user_id), paper_id, user_id])
    if cur.rowcount == 0:
        cur.execute('''
            INSERT INTO "Authors" (
                "UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified"
            )
            VALUES (%s, %s, NULL, FALSE, 1.0, 'admin_reconcile', %s, TRUE)
            ON CONFLICT ("UserID", "PaperID") DO UPDATE
            SET "MappingConfidence" = GREATEST("Authors"."MappingConfidence", EXCLUDED."MappingConfidence"),
                "MappingCriteria"   = 'admin_reconcile',
                "Is_Verified"       = TRUE
        ''', [user_id, paper_id, printed_name or ''])

    cur.execute('''UPDATE "ResearchPaper" SET "ExcludedReason" = NULL, "ExcludedAt" = NULL
                   WHERE "PaperID" = %s AND "ExcludedReason" = 'wrong_author\'''', [paper_id])

    cur.execute('SELECT "AffiliationVerified", "VerificationSource" FROM "ResearchPaper" WHERE "PaperID" = %s',
                [paper_id])
    verified, source = cur.fetchone()
    if verified is not None:
        return 'unchanged'
    if source == 'manual-review':
        return 'will_verify' if author_linking.release_link_review_lock(cur, paper_id) else 'needs_manual_review'
    cur.execute('UPDATE "ResearchPaper" SET "VerificationSource" = NULL WHERE "PaperID" = %s', [paper_id])
    return 'will_verify'


def _exclude_if_nobody_linked(cur, paper_id):
    cur.execute('''
        UPDATE "ResearchPaper" rp SET "ExcludedReason" = 'wrong_author', "ExcludedAt" = NOW()
        WHERE rp."PaperID" = %s AND rp."ExcludedReason" IS NULL
          AND NOT EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID" AND a."UserID" IS NOT NULL)
    ''', [paper_id])
    return cur.rowcount == 1


# POST /api/admin/author-review-queue/<id>/decide/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def review_queue_decide(request, review_id: int):
    if not _is_admin(request.user):
        return _denied()

    decision = str(request.data.get('decision') or '').upper()
    if decision not in ('CONFIRMED', 'REJECTED', 'SKIPPED'):
        return Response({'error': 'invalid_decision'}, status=http.HTTP_400_BAD_REQUEST)
    notes = str(request.data.get('notes') or '').strip() or None
    tenant_id = request.user.tenant_id

    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(f'''
                SELECT q."PaperID", q."ScrapedName", q."SuggestedUserID", q."Status", q."SuggestedCriteria"
                FROM "AuthorReviewQueue" q
                JOIN "ResearchPaper" rp ON rp."PaperID" = q."PaperID"
                WHERE {_VISIBLE} AND q."ReviewID" = %s
                FOR UPDATE OF q, rp
            ''', (tenant_id, review_id))
            row = cur.fetchone()
            if not row:
                return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)
            paper_id, printed_name, user_id, current_status, reason = row
            if decision not in _ALLOWED.get(current_status, ()):
                return Response({'error': 'already_decided', 'currentStatus': current_status},
                                status=http.HTTP_409_CONFLICT)
            if decision == 'CONFIRMED' and not (user_id and _member_in_tenant(cur, user_id, tenant_id)):
                return Response({'error': 'no_suggested_user'}, status=http.HTTP_400_BAD_REQUEST)

            # Every check passed: write.
            cur.execute('''
                UPDATE "AuthorReviewQueue"
                SET "Status" = %s, "ReviewedByUserID" = %s, "ReviewedAt" = NOW(), "ReviewerNotes" = %s
                WHERE "ReviewID" = %s
            ''', (decision, request.user.user_id, notes, review_id))
            verification = _link_member(cur, paper_id, user_id, printed_name) if decision == 'CONFIRMED' else None
            excluded = decision == 'REJECTED' and _exclude_if_nobody_linked(cur, paper_id)

        # Audit outside the cursor block — audit() opens its own cursor.
        audit(
            user_id=request.user.user_id,
            tenant_id=tenant_id,
            action=f'author_review.{decision.lower()}',
            target_type='AuthorReviewQueue',
            target_id=review_id,
            metadata={
                'paperId':         paper_id,
                'scrapedName':     printed_name,
                'suggestedUserId': user_id,
                'reason':          reason,
                'previousStatus':  current_status,
                'verification':    verification,
                'paperExcluded':   excluded,
                'notes':           notes,
            },
            request=request,
        )

    return Response({'ok': True, 'reviewId': review_id, 'status': decision,
                     'verification': verification, 'paperExcluded': excluded})


# POST /api/admin/author-review-queue/unlinked/<id>/confirm/
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def review_unlinked_confirm(request, author_link_id: int):
    """Undo an unlink made by hand. Only a person can: every script skips
    these members (author_linking.py)."""
    if not _is_admin(request.user):
        return _denied()
    tenant_id = request.user.tenant_id

    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(f'''
                SELECT a."PaperID", a."AuthorNameRaw", u."UserID"
                FROM "Authors" a
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                JOIN "Users" u ON u."UserID"::text = {_UNLINKED_USER} AND u."TenantID" = rp."TenantID"
                WHERE {_VISIBLE} AND a."AuthorLinkID" = %s AND a."UserID" IS NULL
                FOR UPDATE OF a, rp
            ''', (tenant_id, author_link_id))
            row = cur.fetchone()
            if not row:
                return Response({'error': 'not_found'}, status=http.HTTP_404_NOT_FOUND)
            paper_id, printed_name, user_id = row
            verification = _link_member(cur, paper_id, user_id, printed_name)

        audit(
            user_id=request.user.user_id,
            tenant_id=tenant_id,
            action='author_review.relinked',
            target_type='ResearchPaper',
            target_id=paper_id,
            metadata={'paperId': paper_id, 'authorLinkId': author_link_id, 'userId': user_id,
                      'verification': verification},
            request=request,
        )

    return Response({'ok': True, 'status': 'CONFIRMED', 'verification': verification, 'paperExcluded': False})


# GET /api/admin/author-review-queue/stats/
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def review_queue_stats(request):
    """Cheap counters for the page's tabs."""
    if not _is_admin(request.user):
        return _denied()

    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT q."Status", COUNT(*)
            FROM "AuthorReviewQueue" q
            JOIN "ResearchPaper" rp ON rp."PaperID" = q."PaperID"
            WHERE {_VISIBLE}
            GROUP BY q."Status"
        ''', [request.user.tenant_id])
        by_status = {r[0]: r[1] for r in cur.fetchall()}

        cur.execute('''
            SELECT COUNT(*) FROM "ResearchPaper" rp
            WHERE rp."TenantID" = %s
              AND rp."ExcludedReason" IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"
            )
        ''', [request.user.tenant_id])
        orphans = cur.fetchone()[0]

    return Response({
        'pending':   by_status.get('PENDING', 0),
        'confirmed': by_status.get('CONFIRMED', 0),
        'rejected':  by_status.get('REJECTED', 0),
        'skipped':   by_status.get('SKIPPED', 0),
        'orphanedPapers': orphans,
    })
