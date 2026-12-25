"""
Public read-only API for the supervisor dashboard.

The supervisor (مشرف) views the college's research output without logging
in, so these endpoints are fully public, read-only, and strip sensitive
fields (Email, tracker IDs). DRF's anonymous throttle keeps scraping in
check. If access control is ever needed, the route shape lets us drop a
single @require_public_token decorator on the whole module.

Endpoints: overview, departments, researchers (+profile), papers (+detail),
kpis, trends, and an Excel export mirroring the admin layout.
"""

from __future__ import annotations

from typing import Any

from django.db import connection
from rest_framework import decorators, response
from rest_framework.permissions import AllowAny

import academic_rank
from .network_views import _display_name_expr
from .paper_enrichment import EXPORT_HEADERS, export_cells, fetch_paper_enrichment
from .researcher_views import _normalize_interests

# English name for the public Excel export: same fallback as
# analytics/exports.py, except that the last resort is the public Litrix_ID
# instead of the email -- this export needs no login and must never carry an
# email address.
_PUBLIC_NAME_SQL = (
    f"COALESCE({_display_name_expr('u')}, u.\"Litrix_ID\", 'Researcher #' || u.\"UserID\")"
)


def _join_authors(id_name_pairs):
    """[[UserID, name], ...] -> 'Name A, Name B'. The query dedupes by UserID,
    so two people with the same name are both listed."""
    return ', '.join(sorted(name for _uid, name in id_name_pairs))


def _resolve_tenant_or_404(tenant_slug):
    """Resolve a public URL's <tenant_slug> to a real, active Tenant's
    TenantID. Returns (tenant_id, None) on success or (None, 404 Response)
    on failure — missing, unknown, or inactive slugs ALWAYS 404; there is
    no default tenant and no fallback to TenantID 1. Every public_views
    query must be scoped by the tenant_id this returns, never by anything
    else (there is no request.user on these AllowAny endpoints)."""
    if not tenant_slug:
        return None, response.Response({'error': 'Not found'}, status=404)
    with connection.cursor() as cur:
        cur.execute(
            'SELECT "TenantID" FROM "Tenant" WHERE "Slug" = %s AND "Status" = \'active\'',
            [tenant_slug],
        )
        row = cur.fetchone()
    if not row:
        return None, response.Response({'error': 'Not found'}, status=404)
    return row[0], None


# Dashboard scope: the current biennium. Every PubYear aggregation is
# constrained to these so the supervisor sees current output, not the
# lifetime archive. To add a year later, append here and redeploy.
DASHBOARD_YEARS = (2025, 2026)

# Retracted papers must never count toward metrics (NCAAA/ABET/Scimago all
# exclude them). We match on title because the scrapers don't populate a
# flag consistently — Scholar uses "[retracted]", Scopus "RETRACTED:",
# retraction notes start with "Retraction note:". Embed NOT_RETRACTED_SQL
# in any WHERE clause.
RETRACTION_PATTERNS = (
    "rp.\"Title\" ILIKE 'RETRACTED:%%'",
    "rp.\"Title\" ILIKE 'RETRACTED %%'",
    "rp.\"Title\" ILIKE '[retracted]%%'",
    "rp.\"Title\" ILIKE 'Retraction Note%%'",
    "rp.\"Title\" ILIKE 'Retraction note%%'",
    "rp.\"Title\" ILIKE 'Withdrawn:%%'",
)
# 2026-12-09: also folds in the non-paper-record exclusion (committee/
# editorial-board/call-for-papers/etc., see
# reports/non_paper_scholar_records_audit_2026-12-09.sql) -- same
# "don't count this row at all" category as a retraction, so every
# existing NOT_RETRACTED_SQL call site picks it up with no site-level
# change needed.
NOT_RETRACTED_SQL = "(NOT (" + " OR ".join(RETRACTION_PATTERNS) + ') AND rp."ExcludedReason" IS NULL)'


# Excludes papers definitively verified as NOT-Al-Baha (set by
# affiliation_verifier.py). Decision matrix:
#   TRUE  → include (confirmed Al-Baha)
#   NULL  → EXCLUDE (unverified = UNKNOWN, not proof of Al-Baha)
#   FALSE → exclude (confirmed authored elsewhere)
# Policy (2026-08-02): NULL is no longer counted as Al-Baha. Counting unverified
# papers inflated the institution's numbers without evidence (not defensible for
# an accreditation body). The public figures are now confirmed-only; the ~389
# unverified papers are a data-quality backlog surfaced separately, not folded
# into the headline. See analytics/stats.py::verified_affil_clause for the rule.
AFFILIATION_VERIFIED_SQL = '(rp."AffiliationVerified" = TRUE)'


# A journal-venue paper (refereed journal article), as opposed to a
# conference/book/preprint record -- for metrics that are specifically
# about journal articles (e.g. KPI-P-11, see _compute_kpis()). Paper-level
# VenueType wins; Journals.VenueType is the fallback; NULL is
# journal-eligible. Same convention as v_department_stats's journal_papers
# column (20261205b_department_attribution_year_rule.sql) and exports.py's
# _JELIG; requires a "Journals" j join aliased exactly "j". %% -> % once
# this runs through execute()'s own %-param substitution.
JOURNAL_VENUE_SQL = (
    '(COALESCE(rp."VenueType", j."VenueType") IS NULL'
    ' OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE \'Conference%%\''
    ' AND COALESCE(rp."VenueType", j."VenueType") NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))'
)


# Compute h-index live from the paper × citations data rather than trust the
# stale Researcher.H_Index column. Definition: a researcher has h-index h if
# h of their papers each have >= h citations. We rank papers per author by
# citations DESC and take MAX(rank) where cites >= rank. Returns ("UserID",
# h_index); researchers with no attributed papers drop out (COALESCE downstream).
CITES_EXPR = (
    'COALESCE('
    '(rp."RawData_Log"->\'cited_by\'->>\'value\')::int,'
    '(rp."RawData_Log"->>\'cited_by_count\')::int,'
    '0)'
)
H_INDEX_PER_USER_SQL = f'''
    SELECT "UserID", COALESCE(MAX(rnk), 0)::int AS h_index
    FROM (
        SELECT
            a."UserID",
            {CITES_EXPR} AS cites,
            ROW_NUMBER() OVER (
                PARTITION BY a."UserID"
                ORDER BY {CITES_EXPR} DESC
            ) AS rnk
        FROM "Authors" a
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        WHERE {NOT_RETRACTED_SQL}
          AND rp."TenantID" = %s
    ) ranked
    WHERE cites >= rnk
    GROUP BY "UserID"
'''
# Every embedding of H_INDEX_PER_USER_SQL adds exactly ONE new %s to its
# parent query (the TenantID above) -- insert tenant_id into the parent's
# param list at the matching textual position.


# Decorator stack shared by every public endpoint. No throttle here so the
# dashboard stays snappy — if scraping becomes a problem, add a
# throttle_classes decorator and register its rate in REST_FRAMEWORK.
public_endpoint = [
    decorators.api_view(['GET']),
    decorators.permission_classes([AllowAny]),
]


def _apply_decorators(decorators_list):
    """Apply a list of decorators in order (outermost last)."""
    def wrapper(func):
        for dec in reversed(decorators_list):
            func = dec(func)
        return func
    return wrapper


def _resolve_years(request) -> list[int]:
    """Years to scope by from the `year` param. A single in-range year gives
    [year]; 'all', absent, or anything out of DASHBOARD_YEARS gives them all."""
    raw = (request.query_params.get('year') or '').strip().lower()
    if raw and raw != 'all' and raw.isdigit():
        y = int(raw)
        if y in DASHBOARD_YEARS:
            return [y]
    return list(DASHBOARD_YEARS)


@_apply_decorators(public_endpoint)
def overview(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/overview/[?year=2025|2026|all]
    College-wide aggregated KPIs for the dashboard header, scoped by the
    global year filter AND by the tenant resolved from tenant_slug.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    years = _resolve_years(request)
    with connection.cursor() as cur:
        # Join every paper-derived metric with Authors so orphan papers (no
        # Litrix researcher attached) don't inflate the totals. The JOIN +
        # DISTINCT gives consistent "attributed to our faculty" semantics.
        cur.execute(f'''
            WITH attributed_papers AS (
                SELECT DISTINCT
                    rp."PaperID",
                    rp."JournalID",
                    rp."PubYear",
                    rp."VenueType",
                    COALESCE(
                        (rp."RawData_Log"->'cited_by'->>'value')::int,
                        (rp."RawData_Log"->>'cited_by_count')::int,
                        0
                    ) AS cites
                FROM "ResearchPaper" rp
                JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                WHERE rp."PubYear" = ANY(%s)
                  AND rp."TenantID" = %s
                  AND {NOT_RETRACTED_SQL}
              AND {AFFILIATION_VERIFIED_SQL}
            )
            SELECT
                (SELECT COUNT(DISTINCT "PaperID") FROM attributed_papers)      AS total_papers,
                (SELECT COUNT(DISTINCT u."UserID")
                   FROM "Users" u
                   WHERE u."UserType" = 'Researcher'
                     AND u."TenantID" = %s)                                    AS total_researchers,
                (SELECT COALESCE(SUM(cites), 0) FROM attributed_papers)        AS total_citations,
                -- Q1 is a JOURNAL ranking: exclude Conference/Book venues.
                (SELECT COUNT(DISTINCT ap."PaperID")
                   FROM attributed_papers ap
                   WHERE paper_quartile(ap."JournalID", ap."PubYear") = 'Q1'
                     AND (ap."VenueType" IS NULL
                      OR (ap."VenueType" NOT ILIKE 'Conference%%'
                          AND ap."VenueType" NOT IN ('Book', 'BookChapter', 'Preprint'))))    AS q1_papers,
                (SELECT COALESCE(ROUND(AVG(h_index))::int, 0)
                   FROM ({H_INDEX_PER_USER_SQL}) hi
                   WHERE h_index > 0)                                          AS avg_h_index,
                -- Independent data-quality metric: attributed papers whose
                -- Al-Baha affiliation is not yet verified (NULL). NOT counted in
                -- total_papers above (which is confirmed-only).
                (SELECT COUNT(DISTINCT rp."PaperID")
                   FROM "ResearchPaper" rp
                   JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                   WHERE rp."PubYear" = ANY(%s)
                     AND rp."TenantID" = %s
                     AND {NOT_RETRACTED_SQL}
                     AND rp."AffiliationVerified" IS NULL)                     AS pending_review
        ''', [years, tenant_id, tenant_id, tenant_id, years, tenant_id])
        row = cur.fetchone()
    return response.Response({
        'total_papers':       row[0] or 0,
        'total_researchers':  row[1] or 0,
        'total_citations':    row[2] or 0,
        'q1_papers':          row[3] or 0,
        'avg_h_index':        int(row[4] or 0),
        'pending_review':     row[5] or 0,
    })


@_apply_decorators(public_endpoint)
def departments_list(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/departments/[?year=2025|2026|all]
    Per-department summary stats — drives the department-card row. Scoped by
    the global year filter and by the tenant resolved from tenant_slug.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    years = _resolve_years(request)
    with connection.cursor() as cur:
        # Paper counters are year-scoped; researchers_count stays current
        # faculty (a member exists regardless of publishing — the KPI section
        # already shows the "published in year X" subset).
        # Citations need their own CTE: when co-authors share a department,
        # the Authors JOIN duplicates the (dept, paper) row, so a plain SUM
        # would multiply. COUNT(DISTINCT PaperID) is fine; SUM is not — hence
        # one row per (dept, paper) in dept_citations, then SUM that.
        #
        # COUNTING, not access (this whole module is AllowAny, no permission
        # concept at all): papers_count/q1_papers/total_citations are
        # attributed via department_for_paper() - same rule as
        # v_department_stats. researchers_count stays current-Works_In-based.
        # Each CTE keeps its own pre-existing filter set exactly as before
        # (paper_counts never filtered NOT_RETRACTED/AFFILIATION_VERIFIED;
        # dept_citations always did) - only the department attribution changed.
        cur.execute(f'''
            WITH paper_counts AS (
                SELECT DISTINCT
                    department_for_paper(w."DepartmentID", rp."PubYear") AS "DepartmentID",
                    rp."PaperID",
                    rp."PubYear",
                    paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile",
                    rp."VenueType"
                FROM "Works_In" w
                JOIN "Authors" a ON a."UserID" = w."UserID"
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                WHERE w."IsCurrentPosition" = TRUE
                  AND rp."ExcludedReason" IS NULL
            ),
            dept_citations AS (
                SELECT DISTINCT
                    department_for_paper(w."DepartmentID", rp."PubYear") AS "DepartmentID",
                    rp."PaperID",
                    COALESCE(
                        (rp."RawData_Log"->'cited_by'->>'value')::int,
                        (rp."RawData_Log"->>'cited_by_count')::int,
                        0
                    ) AS cites
                FROM "Works_In" w
                JOIN "Authors" a
                    ON a."UserID" = w."UserID"
                JOIN "ResearchPaper" rp
                    ON rp."PaperID" = a."PaperID"
                WHERE rp."PubYear" = ANY(%s)
                  AND w."IsCurrentPosition" = TRUE
                  AND rp."TenantID" = %s
                  AND {NOT_RETRACTED_SQL}
              AND {AFFILIATION_VERIFIED_SQL}
            )
            SELECT
                d."DepartmentID",
                d."DepartmentName",
                COUNT(DISTINCT w."UserID")                              AS researchers_count,
                COUNT(DISTINCT pc."PaperID")
                    FILTER (WHERE pc."PubYear" = ANY(%s))               AS papers_count,
                COUNT(DISTINCT pc."PaperID")
                    FILTER (WHERE pc."Quartile" = 'Q1'
                              AND pc."PubYear" = ANY(%s)
                              AND (pc."VenueType" IS NULL
                                   OR (pc."VenueType" NOT ILIKE 'Conference%%'
                                       AND pc."VenueType" NOT IN ('Book', 'BookChapter', 'Preprint'))))   AS q1_papers,
                COALESCE(
                    (SELECT SUM(cites) FROM dept_citations dc
                     WHERE dc."DepartmentID" = d."DepartmentID"),
                    0
                )                                                       AS total_citations
            FROM "Department" d
            LEFT JOIN "Works_In" w
                ON w."DepartmentID" = d."DepartmentID"
               AND w."IsCurrentPosition" = TRUE
            LEFT JOIN paper_counts pc
                ON pc."DepartmentID" = d."DepartmentID"
            WHERE d."TenantID" = %s
            GROUP BY d."DepartmentID", d."DepartmentName"
            ORDER BY papers_count DESC, d."DepartmentName"
        ''', [years, tenant_id, years, years, tenant_id])
        rows = cur.fetchall()
    return response.Response({
        'results': [
            {
                'department_id':     r[0],
                'department_name':   r[1],
                'researchers_count': r[2] or 0,
                'papers_count':      r[3] or 0,
                'q1_papers':         r[4] or 0,
                'total_citations':   r[5] or 0,
            }
            for r in rows
        ]
    })


@_apply_decorators(public_endpoint)
def researchers_list(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/researchers/[?department_id=N][&year=2025|2026|all]
    Researcher list (academic fields only). Paper/citation counts reflect
    the selected year (or both if 'all'), scoped to the resolved tenant.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    years = _resolve_years(request)
    dept_id = request.query_params.get('department_id')
    where_params: list[Any] = [tenant_id]
    where = "WHERE u.\"UserType\" = 'Researcher' AND u.\"TenantID\" = %s"
    if dept_id and dept_id.isdigit():
        where += " AND w.\"DepartmentID\" = %s"
        where_params.append(int(dept_id))

    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT
                u."UserID",
                u."Litrix_ID",
                u."FullName_Ar",
                COALESCE(NULLIF(u."ScholarDisplayName", ''),
                         TRIM(CONCAT_WS(' ', u."FirstName", u."MiddleName", u."LastName")))
                                                                AS full_name_en,
                d."DepartmentID",
                d."DepartmentName",
                r."AcademicRank",
                r."Specialization",
                COALESCE(hi.h_index, 0)                         AS h_index,
                (SELECT COUNT(*)
                   FROM "Authors" a
                   JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                   WHERE a."UserID" = u."UserID"
                     AND rp."PubYear" = ANY(%s)
                     AND rp."TenantID" = %s
                     AND {NOT_RETRACTED_SQL}
                     AND {AFFILIATION_VERIFIED_SQL})                AS total_papers,
                COALESCE((
                    SELECT SUM(COALESCE(
                        (rp."RawData_Log"->'cited_by'->>'value')::int,
                        (rp."RawData_Log"->>'cited_by_count')::int,
                        0))
                    FROM "Authors" a
                    JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                    WHERE a."UserID" = u."UserID"
                      AND rp."PubYear" = ANY(%s)
                      AND rp."TenantID" = %s
                      AND {NOT_RETRACTED_SQL}
                      AND {AFFILIATION_VERIFIED_SQL}
                ), 0)                                           AS total_citations,
                u."PhotoURL"
            FROM "Users" u
            LEFT JOIN "Researcher" r       ON r."UserID" = u."UserID"
            LEFT JOIN "Works_In" w
                ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Department" d       ON d."DepartmentID" = w."DepartmentID"
            LEFT JOIN ({H_INDEX_PER_USER_SQL}) hi ON hi."UserID" = u."UserID"
            {where}
            ORDER BY total_papers DESC NULLS LAST, u."FullName_Ar"
        ''', [years, tenant_id, years, tenant_id, tenant_id] + where_params)
        rows = cur.fetchall()
    return response.Response({
        'results': [
            {
                'user_id':         r[0],
                'litrix_id':       r[1],
                'full_name_ar':    r[2],
                'full_name_en':    r[3],
                'department_id':   r[4],
                'department_name': r[5],
                'academic_rank':   r[6],
                'specialization':  r[7],
                'h_index':         r[8] or 0,
                'total_papers':    r[9] or 0,
                'total_citations': r[10] or 0,
                'photo_url':       r[11],
            }
            for r in rows
        ]
    })


@_apply_decorators(public_endpoint)
def researcher_profile(request, litrix_id: str, tenant_slug=None):
    """
    GET /u/<tenant_slug>/researchers/{litrix_id}/profile/
    Researcher metadata + papers + per-year citation series. Resolves
    Litrix_ID (e.g. "Lit-000042") to UserID internally, scoped to the
    resolved tenant — a litrix_id from another tenant 404s exactly like an
    unknown one, never leaks that it exists elsewhere.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    with connection.cursor() as cur:
        cur.execute(
            'SELECT "UserID" FROM "Users" WHERE "Litrix_ID" = %s AND "TenantID" = %s LIMIT 1',
            [litrix_id, tenant_id],
        )
        row = cur.fetchone()
        if not row:
            return response.Response({'error': 'researcher not found'}, status=404)
        user_id = row[0]

        cur.execute(f'''
            SELECT
                u."UserID",
                u."Litrix_ID",
                u."FullName_Ar",
                COALESCE(NULLIF(u."ScholarDisplayName", ''),
                         TRIM(CONCAT_WS(' ', u."FirstName", u."MiddleName", u."LastName")))
                                                            AS full_name_en,
                d."DepartmentID",
                d."DepartmentName",
                r."AcademicRank",
                r."Specialization",
                COALESCE(hi.h_index, 0)                     AS h_index,
                r."Scopus_ID",
                r."ORCID_ID",
                r."CitationsByYear",
                u."PhotoURL",
                r."ResearchInterests",
                u."WosResearcherID"
            FROM "Users" u
            LEFT JOIN "Researcher" r       ON r."UserID" = u."UserID"
            LEFT JOIN "Works_In" w
                ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Department" d       ON d."DepartmentID" = w."DepartmentID"
            LEFT JOIN ({H_INDEX_PER_USER_SQL}) hi ON hi."UserID" = u."UserID"
            WHERE u."UserID" = %s AND u."TenantID" = %s
        ''', [tenant_id, user_id, tenant_id])
        bio = cur.fetchone()

        # Lifetime stats here, not biennium — a profile page should show the
        # full career when a supervisor drills into one person.
        cur.execute('''
            SELECT
                COUNT(DISTINCT rp."PaperID")                         AS total_papers,
                COALESCE(SUM(COALESCE(
                    (rp."RawData_Log"->'cited_by'->>'value')::int,
                    (rp."RawData_Log"->>'cited_by_count')::int,
                    0)), 0)                                          AS total_citations,
                COUNT(DISTINCT rp."PaperID")
                    FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q1'
                              AND (rp."VenueType" IS NULL
                                   OR (rp."VenueType" NOT ILIKE 'Conference%%'
                                       AND rp."VenueType" NOT IN ('Book', 'BookChapter', 'Preprint')))) AS q1_papers,
                MIN(rp."PubYear")                                    AS first_year,
                MAX(rp."PubYear")                                    AS last_year
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            WHERE a."UserID" = %s AND rp."TenantID" = %s
              AND rp."ExcludedReason" IS NULL
        ''', [user_id, tenant_id])
        stats_row = cur.fetchone()

        # Papers list — lifetime, no year filter, so the whole record shows.
        cur.execute('''
            SELECT
                rp."PaperID",
                rp."Title",
                rp."DOI",
                rp."PubYear",
                rp."Source",
                rp."CitationsByYear",
                COALESCE(
                    (rp."RawData_Log"->'cited_by'->>'value')::int,
                    (rp."RawData_Log"->>'cited_by_count')::int,
                    0)                                              AS citations,
                j."JournalName",
                paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile",
                jr."ImpactFactor"
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            LEFT JOIN LATERAL (
                SELECT "ImpactFactor" FROM "JournalRankings"
                WHERE "JournalID" = rp."JournalID"
                ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1
            ) jr ON TRUE
            WHERE a."UserID" = %s AND rp."TenantID" = %s
              AND rp."ExcludedReason" IS NULL
            ORDER BY rp."PubYear" DESC NULLS LAST, rp."PaperID" DESC
        ''', [user_id, tenant_id])
        papers = cur.fetchall()
        extra = fetch_paper_enrichment(cur, tenant_id, [p[0] for p in papers])

        # Co-authors: everyone sharing a paper with this researcher. Platform
        # members (non-null UserID -> on the Al-Baha roster) carry a Litrix_ID
        # so the card can link to their profile; external names come through
        # with is_albaha = false. Al-Baha first, then by shared-paper count.
        cur.execute('''
            SELECT user_id, litrix_id, name, photo_url,
                   COUNT(DISTINCT paper_id) AS shared_papers
            FROM (
                SELECT
                    co."UserID"    AS user_id,
                    cu."Litrix_ID" AS litrix_id,
                    cu."PhotoURL"  AS photo_url,
                    COALESCE(
                        NULLIF(cu."ScholarDisplayName", ''),
                        NULLIF(TRIM(CONCAT_WS(' ', cu."FirstName", cu."LastName")), ''),
                        co."AuthorNameRaw"
                    )              AS name,
                    co."PaperID"   AS paper_id
                FROM "Authors" me
                JOIN "ResearchPaper" mp ON mp."PaperID" = me."PaperID"
                                        AND mp."TenantID" = %s
                                        AND mp."ExcludedReason" IS NULL
                JOIN "Authors" co ON co."PaperID" = me."PaperID"
                                  AND co."UserID" IS DISTINCT FROM me."UserID"
                LEFT JOIN "Users" cu ON cu."UserID" = co."UserID"
                WHERE me."UserID" = %s
                  AND COALESCE(NULLIF(cu."ScholarDisplayName", ''),
                               NULLIF(TRIM(CONCAT_WS(' ', cu."FirstName", cu."LastName")), ''),
                               co."AuthorNameRaw") IS NOT NULL
            ) sub
            GROUP BY user_id, litrix_id, name, photo_url
            ORDER BY (user_id IS NOT NULL) DESC, shared_papers DESC, name
            LIMIT 200
        ''', [tenant_id, user_id])
        coauthors = [
            {
                'user_id':       r[0],
                'litrix_id':     r[1],
                'name':          r[2],
                'photo_url':     r[3],
                'shared_papers': r[4],
                'is_albaha':     r[0] is not None,
            }
            for r in cur.fetchall()
        ]

    # Build the citations-by-year series from the researcher row (if any).
    citations_by_year_chart: list[dict] = []
    raw_cby = bio[11] if bio else None
    if raw_cby:
        import json as _json
        if isinstance(raw_cby, str):
            try:
                raw_cby = _json.loads(raw_cby)
            except Exception:
                raw_cby = {}
        citations_by_year_chart = sorted(
            ({'year': int(y), 'citations': int(v)}
             for y, v in (raw_cby or {}).items()
             if str(y).isdigit()),
            key=lambda x: x['year'],
        )

    return response.Response({
        'user_id':         bio[0] if bio else None,
        'litrix_id':       bio[1] if bio else litrix_id,
        'full_name_ar':    bio[2] if bio else None,
        'full_name_en':    bio[3] if bio else None,
        'department_id':   bio[4] if bio else None,
        'department_name': bio[5] if bio else None,
        'academic_rank':   bio[6] if bio else None,
        'specialization':  bio[7] if bio else None,
        'h_index':         bio[8] if bio else 0,
        'scopus_id':       bio[9] if bio else None,
        'orcid_id':        bio[10] if bio else None,
        'wos_researcher_id': bio[14] if bio else None,
        'photo_url':       bio[12] if bio else None,
        'research_interests': _normalize_interests(bio[13]) if bio else [],
        'stats': {
            'total_papers':     stats_row[0] or 0,
            'total_citations':  stats_row[1] or 0,
            'q1_papers':        stats_row[2] or 0,
            'first_year':       stats_row[3],
            'last_year':        stats_row[4],
        },
        'citations_by_year_chart': citations_by_year_chart,
        'papers': [
            {
                'paper_id':         p[0],
                'title':            p[1],
                'doi':              p[2],
                'pub_year':         p[3],
                'source':           p[4],
                'citations_by_year': p[5],
                'citations':        p[6] or 0,
                'journal_name':     p[7],
                'quartile':         p[8],
                'impact_factor':    p[9],
                **extra[p[0]],
            }
            for p in papers
        ],
        'coauthors': coauthors,
    })


@_apply_decorators(public_endpoint)
def papers_list(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/papers/?department_id=N&year=Y&quartile=Q1&page=1
    Paginated paper list for the dashboard's papers tab, scoped to the
    resolved tenant.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    dept_id  = request.query_params.get('department_id')
    year     = request.query_params.get('year')
    quartile = request.query_params.get('quartile')
    page     = int(request.query_params.get('page', 1))
    page_size = min(int(request.query_params.get('page_size', 50)), 200)
    offset = (page - 1) * page_size

    params: list[Any] = [tenant_id]
    filters_sql: list[str] = ['rp."TenantID" = %s', 'rp."ExcludedReason" IS NULL']
    if dept_id and dept_id.isdigit():
        # COUNTING, not access (AllowAny, no permission concept here):
        # filters on the paper's ATTRIBUTED department, same rule as
        # v_department_stats.
        filters_sql.append('department_for_paper(w."DepartmentID", rp."PubYear") = %s')
        params.append(int(dept_id))
    if year and year.isdigit():
        filters_sql.append('rp."PubYear" = %s')
        params.append(int(year))
    if quartile in ('Q1', 'Q2', 'Q3', 'Q4'):
        filters_sql.append('paper_quartile(rp."JournalID", rp."PubYear") = %s')
        params.append(quartile)

    where = "WHERE 1=1"
    if filters_sql:
        where += " AND " + " AND ".join(filters_sql)

    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT COUNT(DISTINCT rp."PaperID")
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            LEFT JOIN "Works_In" w
                ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
            {where}
        ''', params)
        total = cur.fetchone()[0]

        cur.execute(f'''
            SELECT DISTINCT
                rp."PaperID",
                rp."Title",
                rp."DOI",
                rp."PubYear",
                rp."Source",
                COALESCE(
                    (rp."RawData_Log"->'cited_by'->>'value')::int,
                    (rp."RawData_Log"->>'cited_by_count')::int,
                    0)                                              AS citations,
                j."JournalName",
                paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile"
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            LEFT JOIN "Works_In" w
                ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            {where}
            ORDER BY rp."PubYear" DESC NULLS LAST, citations DESC
            LIMIT %s OFFSET %s
        ''', params + [page_size, offset])
        rows = cur.fetchall()
        extra = fetch_paper_enrichment(cur, tenant_id, [r[0] for r in rows])

    return response.Response({
        'count':    total,
        'page':     page,
        'page_size': page_size,
        'results': [
            {
                'paper_id':     r[0],
                'title':        r[1],
                'doi':          r[2],
                'pub_year':     r[3],
                'source':       r[4],
                'citations':    r[5] or 0,
                'journal_name': r[6],
                'quartile':     r[7],
                **extra[r[0]],
            }
            for r in rows
        ]
    })



@_apply_decorators(public_endpoint)
def paper_detail(request, paper_id: int, tenant_slug=None):
    """
    GET /u/<tenant_slug>/papers/{paper_id}/detail/
    Rich metadata for one paper — drives the detail modal opened from a
    researcher profile. A paper_id from another tenant 404s exactly like an
    unknown one.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    with connection.cursor() as cur:
        cur.execute('''
            SELECT
                rp."PaperID",
                rp."Title",
                rp."Title_En",
                rp."Abstract",
                rp."DOI",
                rp."PubYear",
                rp."Volume",
                rp."Issue",
                rp."Pages",
                rp."Language",
                rp."Source",
                rp."CitationsByYear",
                COALESCE(
                    (rp."RawData_Log"->'cited_by'->>'value')::int,
                    (rp."RawData_Log"->>'cited_by_count')::int,
                    0)                                              AS citations,
                j."JournalName",
                j."Publisher",
                paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile",
                jr."ImpactFactor",
                jr."Category"
            FROM "ResearchPaper" rp
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            LEFT JOIN LATERAL (
                SELECT "ImpactFactor", "Category"
                FROM "JournalRankings"
                WHERE "JournalID" = rp."JournalID"
                ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1
            ) jr ON TRUE
            WHERE rp."PaperID" = %s AND rp."TenantID" = %s
              AND rp."ExcludedReason" IS NULL
        ''', [paper_id, tenant_id])
        row = cur.fetchone()
        if not row:
            return response.Response({'error': 'paper not found'}, status=404)
        enrichment = fetch_paper_enrichment(cur, tenant_id, [paper_id])[paper_id]

        # Internal authors (registered researchers)
        cur.execute('''
            SELECT u."UserID", u."Litrix_ID",
                   COALESCE(NULLIF(u."ScholarDisplayName", ''),
                            NULLIF(TRIM(CONCAT_WS(' ', u."FirstName", u."LastName")), '')),
                   a."AuthorOrder", a."IsCorrespondingAuthor"
            FROM "Authors" a
            JOIN "Users" u ON u."UserID" = a."UserID" AND u."TenantID" = %s
            WHERE a."PaperID" = %s
            ORDER BY a."AuthorOrder" NULLS LAST
        ''', [tenant_id, paper_id])
        internal_authors = [
            {
                'user_id': r[0],
                'litrix_id': r[1],
                'name': r[2],
                'order': r[3],
                'is_corresponding': r[4],
            }
            for r in cur.fetchall()
        ]

        # External co-authors (not registered)
        cur.execute('''
            SELECT "FullName", "Affiliation"
            FROM "ExternalAuthors"
            WHERE "PaperID" = %s
            ORDER BY "ExtAuthorID"
        ''', [paper_id])
        external_authors = [
            {'name': r[0], 'affiliation': r[1]} for r in cur.fetchall()
        ]

        # No ExternalAuthors row (common for older Scholar/OpenAlex/ORCID
        # papers) → parse the raw scraper JSON. Each source stores authors
        # differently under RawData_Log:
        #   Scopus           "Authors" (capital A), pipe-separated
        #   Google Scholar   "authors" (lowercase), comma-separated
        #   OpenAlex / ORCID "authorships" -> [{author: {display_name}}]
        if not external_authors:
            cur.execute(
                'SELECT "RawData_Log" FROM "ResearchPaper" WHERE "PaperID" = %s',
                [paper_id],
            )
            raw = cur.fetchone()
            raw_log = raw[0] if raw else None
            if raw_log:
                import json as _json
                if isinstance(raw_log, str):
                    try:
                        raw_log = _json.loads(raw_log)
                    except Exception:
                        raw_log = {}
                if not isinstance(raw_log, dict):
                    raw_log = {}

                seen = {ia['name'] for ia in internal_authors if ia.get('name')}

                def _add(name: str, affiliation=None):
                    clean = (name or '').strip()
                    if not clean or clean in seen:
                        return
                    seen.add(clean)
                    external_authors.append(
                        {'name': clean, 'affiliation': affiliation}
                    )

                # Scopus: pipe-separated
                scopus_field = raw_log.get('Authors')
                if isinstance(scopus_field, str) and '|' in scopus_field:
                    for raw_name in scopus_field.split('|'):
                        _add(raw_name)

                # Google Scholar: comma-separated string (sometimes a list)
                scholar_field = raw_log.get('authors')
                if isinstance(scholar_field, str) and scholar_field:
                    parts = (
                        scholar_field.split(',')
                        if ',' in scholar_field
                        else [scholar_field]
                    )
                    for raw_name in parts:
                        # Strip the truncation marks Scholar sometimes adds
                        clean = raw_name.replace('…', '').replace('...', '').strip()
                        if clean and clean not in ('and', '...'):
                            _add(clean)

                # OpenAlex / ORCID: "authorships" list — only when it actually
                # belongs to this paper. A few works carry enrichment from a
                # different paper (e.g. Japanese names on a Saudi one); the
                # Scholar author string is the reliable reference, so skip the
                # authorships when they share no name token with it.
                authorships = raw_log.get('authorships')
                if isinstance(authorships, list):
                    import re as _re
                    _scholar = raw_log.get('authors')
                    _ref = ((_scholar if isinstance(_scholar, str) else '')
                            + ' ' + ' '.join(seen)).lower()
                    _oa = ' '.join(
                        ((s.get('author') or {}).get('display_name')
                         or s.get('display_name') or '')
                        for s in authorships if isinstance(s, dict)
                    ).lower()
                    _toks = [t for t in _re.split(r'[\s,;.]+', _ref)
                             if len(t) >= 3 and t.isascii() and t.isalpha()]
                    _oa_ok = (not _toks) or any(t in _oa for t in _toks)
                    for ship in (authorships if _oa_ok else []):
                        if not isinstance(ship, dict):
                            continue
                        author = ship.get('author') or {}
                        name = (
                            author.get('display_name')
                            or author.get('name')
                            or ship.get('display_name')
                            or ship.get('name')
                        )
                        # Surface a primary affiliation if present
                        affs = ship.get('institutions') or []
                        aff_name = None
                        if affs and isinstance(affs[0], dict):
                            aff_name = affs[0].get('display_name')
                        _add(name, aff_name)

                # Generic: "authors" as a list of strings/dicts (manual imports)
                generic_authors = raw_log.get('authors')
                if isinstance(generic_authors, list):
                    for entry in generic_authors:
                        if isinstance(entry, dict):
                            _add(
                                entry.get('display_name') or entry.get('name'),
                                (entry.get('affiliation') or
                                 (entry.get('institutions') or [{}])[0].get('display_name')
                                 if entry.get('institutions') else None),
                            )
                        elif isinstance(entry, str):
                            _add(entry)

    return response.Response({
        'paper_id':         row[0],
        'title':            row[1],
        'title_en':         row[2],
        'abstract':         row[3],
        'doi':              row[4],
        'pub_year':         row[5],
        'volume':           row[6],
        'issue':            row[7],
        'pages':            row[8],
        'language':         row[9],
        'source':           row[10],
        'citations_by_year': row[11],
        'citations':        row[12] or 0,
        'journal_name':     row[13],
        'publisher':        row[14],
        'quartile':         row[15],
        'impact_factor':    row[16],
        'category':         row[17],
        **enrichment,
        'internal_authors': internal_authors,
        'external_authors': external_authors,
    })


def _compute_kpis(tenant_id, year, department_id=None):
    """Pure computation behind kpis() (below) - the SAME query/result shape
    reused by the AI chat's get_public_institution_totals tool (see
    ai_tools.py) and by tools/kpi_report.py's --year department breakdown
    (which calls this once per department plus once with department_id=None
    for the college total), so every caller reports identical numbers from
    one definition, never independently-maintained copies. Takes an already-
    resolved tenant_id/department_id (int or None), never request params
    directly, so callers that aren't HTTP views (the chat tool, the report
    script) don't need to fake a request.

    NCAAA correctness fixes (2026-12-17), replacing the previous (buggy)
    definitions:
      - "Faculty" now means eligible faculty only: Users.UserType=
        'Researcher', IsActive=TRUE, a CURRENT Works_In row, AND an
        academic_rank.classify_rank() of 'eligible' (Professor/Associate
        Professor/Assistant Professor, Arabic or English spelling -- see
        academic_rank.py, the one shared definition also used by
        tools/kpi_report.py). Lecturer/Teaching Assistant are excluded.
        Previously this counted EVERY UserType='Researcher' row, including
        lecturers/TAs, and (with no department filter) didn't even require
        a current Works_In row.
      - KPI-P-09 (was "kpi_13"): eligible faculty with >=1 official paper
        in `year`, attributed to this dept, / eligible faculty in dept * 100.
      - KPI-P-10 (was "kpi_14"): distinct official papers in `year` with
        >=1 eligible-faculty author attributed to this dept, / eligible
        faculty in dept. Previously this counted papers regardless of
        whether any author was even a Researcher, let alone an eligible one.
      - KPI-P-11 (was "kpi_15" -- meaning changed, see below): total
        citations of this dept's distinct official JOURNAL-venue papers
        (JOURNAL_VENUE_SQL -- conference/book/preprint excluded) authored
        by eligible faculty, all years as of today, / eligible faculty in
        dept. Citations use CITES_EXPR -- the exact same expression as
        v_paper_citations -- but, unlike that view, this also requires
        AffiliationVerified=TRUE (an "official" paper per rule 2), which
        v_paper_citations intentionally does not check. Previously this
        divided by PUBLICATION count (not faculty count) and didn't filter
        to verified/journal-venue papers at all, so a single highly-cited,
        non-official, or conference paper could distort the whole figure.
        'citations_this_year'/'publications_this_year' and
        'citations_per_paper' are supplementary fields over the same
        all-time journal-paper population, not separate queries.
      - 'unknown_rank_faculty'/'unknown_rank_faculty_count': faculty in
        scope whose AcademicRank is empty or unrecognized -- excluded from
        every KPI above (never silently counted as eligible), but reported
        here so nothing is silently dropped either.

    The existing kpi_13_*/kpi_14_*/kpi_15_* JSON keys are kept exactly
    (every existing consumer, incl. the frontend and the AI chat tool,
    reads these) -- only their values/definitions are corrected, and new
    fields are added alongside, never removed.
    """
    # Two filters, not one: `dept_filter_people` restricts the eligible-
    # faculty roster (current Works_In membership - unaffected by the
    # paper-year rule). `dept_filter_papers` restricts anything that counts
    # a PAPER toward a department (published_count/pubs_in_year/the journal
    # citations CTE) - these are COUNTING sites, so they filter on the
    # paper's ATTRIBUTED department (department_for_paper()), same rule as
    # v_department_stats. This module is AllowAny with no permission
    # concept, so there is no "access" site here at all.
    dept_filter_people = ""
    dept_filter_papers = ""
    dept_params: list = []
    if department_id:
        dept_filter_people = ' AND w."DepartmentID" = %s'
        dept_filter_papers = ' AND department_for_paper(w."DepartmentID", rp."PubYear") = %s'
        dept_params = [department_id]

    eligible_sql, eligible_keys = academic_rank.eligible_rank_sql('r."AcademicRank"')
    excluded_sql, excluded_keys = academic_rank.excluded_rank_sql('r."AcademicRank"')

    with connection.cursor() as cur:
        # Tenant-wide eligible faculty (current Works_In row, active,
        # eligible rank) -- deliberately NOT dept-restricted. Which
        # department a given PAPER counts toward is department_for_paper()'s
        # job (dept_filter_papers below, applied against THAT author's own
        # current Works_In row) -- the same dept-attribution convention
        # already used everywhere else (20261205b migration): an author
        # currently in department X can still have an old paper redirect to
        # X's predecessor department. Restricting this set by department_id
        # up front would silently drop exactly that redirect case.
        cur.execute(f'''
            SELECT u."UserID"
            FROM "Users" u
            JOIN "Researcher" r ON r."UserID" = u."UserID"
            JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s
              AND u."IsActive" = TRUE
              AND {eligible_sql}
        ''', [tenant_id, eligible_keys])
        eligible_user_ids = [r[0] for r in cur.fetchall()]

        # Eligible-faculty HEADCOUNT, dept-scoped by CURRENT Works_In
        # membership if a department filter was given -- the denominator
        # for every KPI below (rule 1: "a current Works_In row", i.e. who
        # works here today, not which department their old papers redirect
        # to).
        cur.execute(f'''
            SELECT COUNT(DISTINCT u."UserID")
            FROM "Users" u
            JOIN "Researcher" r ON r."UserID" = u."UserID"
            JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s
              AND u."IsActive" = TRUE
              AND {eligible_sql}{dept_filter_people}
        ''', [tenant_id, eligible_keys] + dept_params)
        total_faculty = cur.fetchone()[0] or 0

        # Faculty in scope (same dept-scoping as the headcount above) whose
        # rank is neither eligible nor explicitly excluded (empty/
        # unrecognized) -- never silently folded into total_faculty either
        # way; reported as a warning.
        cur.execute(f'''
            SELECT u."UserID",
                   COALESCE(u."FullName_Ar", u."FirstName" || ' ' || u."LastName"),
                   r."AcademicRank"
            FROM "Users" u
            JOIN "Researcher" r ON r."UserID" = u."UserID"
            JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s
              AND u."IsActive" = TRUE
              AND NOT {eligible_sql} AND NOT {excluded_sql}{dept_filter_people}
        ''', [tenant_id, eligible_keys, excluded_keys] + dept_params)
        unknown_rank_faculty = [
            {'user_id': r[0], 'name': r[1], 'academic_rank': r[2]}
            for r in cur.fetchall()
        ]

        if not eligible_user_ids:
            published_count = 0
            pubs_in_year = 0
            journal_papers_all = 0
            journal_citations_all = 0
            journal_citations_this_year = 0
            journal_papers_this_year = 0
        else:
            # KPI-P-09 numerator: eligible faculty with >=1 official paper
            # in `year` attributed to this dept.
            cur.execute(f'''
                SELECT COUNT(DISTINCT a."UserID")
                FROM "Authors" a
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
                WHERE a."UserID" = ANY(%s)
                  AND rp."PubYear" = %s
                  AND rp."TenantID" = %s
                  AND {NOT_RETRACTED_SQL}
                  AND {AFFILIATION_VERIFIED_SQL}{dept_filter_papers}
            ''', [eligible_user_ids, year, tenant_id] + dept_params)
            published_count = cur.fetchone()[0] or 0

            # KPI-P-10 numerator: distinct official papers in `year` with
            # >=1 eligible-faculty author attributed to this dept.
            cur.execute(f'''
                SELECT COUNT(DISTINCT rp."PaperID")
                FROM "ResearchPaper" rp
                JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
                WHERE a."UserID" = ANY(%s)
                  AND rp."PubYear" = %s
                  AND rp."TenantID" = %s{dept_filter_papers}
                  AND {NOT_RETRACTED_SQL}
                  AND {AFFILIATION_VERIFIED_SQL}
            ''', [eligible_user_ids, year, tenant_id] + dept_params)
            pubs_in_year = cur.fetchone()[0] or 0

            # KPI-P-11: distinct official JOURNAL-venue papers by eligible
            # faculty, all years as of today. The CTE collapses (paper ×
            # author) duplicates so a paper co-authored by several eligible
            # faculty in the same dept still counts once.
            cur.execute(f'''
                WITH distinct_journal_papers AS (
                    SELECT DISTINCT rp."PaperID", rp."PubYear", {CITES_EXPR} AS cites
                    FROM "ResearchPaper" rp
                    JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                    JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
                    LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                    WHERE a."UserID" = ANY(%s)
                      AND rp."TenantID" = %s{dept_filter_papers}
                      AND {NOT_RETRACTED_SQL}
                      AND {AFFILIATION_VERIFIED_SQL}
                      AND {JOURNAL_VENUE_SQL}
                )
                SELECT
                    COUNT(*),
                    COALESCE(SUM(cites), 0),
                    COALESCE(SUM(cites) FILTER (WHERE "PubYear" = %s), 0),
                    COUNT(*) FILTER (WHERE "PubYear" = %s)
                FROM distinct_journal_papers
            ''', [eligible_user_ids, tenant_id] + dept_params + [year, year])
            row = cur.fetchone()
            journal_papers_all = row[0] or 0
            journal_citations_all = row[1] or 0
            journal_citations_this_year = row[2] or 0
            journal_papers_this_year = row[3] or 0

    kpi_p09 = (published_count / total_faculty * 100)        if total_faculty > 0 else 0
    kpi_p10 = (pubs_in_year / total_faculty)                 if total_faculty > 0 else 0
    kpi_p11 = (journal_citations_all / total_faculty)        if total_faculty > 0 else 0
    citations_per_paper = (journal_citations_all / journal_papers_all) if journal_papers_all > 0 else 0

    return {
        'year': year,
        'department_id': department_id,
        'unknown_rank_faculty_count': len(unknown_rank_faculty),
        'unknown_rank_faculty': unknown_rank_faculty,
        'kpi_13_percent_faculty_published': {
            'value': round(kpi_p09, 1),
            'published_count': published_count,
            'total_faculty': total_faculty,
            'label': '% Faculty Published',
        },
        'kpi_14_avg_publications_per_faculty': {
            'value': round(kpi_p10, 2),
            'total_publications': pubs_in_year,
            'total_faculty': total_faculty,
            'label': 'Avg Publications/Faculty',
        },
        'kpi_15_avg_citations_per_publication': {
            'value': round(kpi_p11, 2),
            'total_citations': journal_citations_all,
            'total_publications': journal_papers_all,
            'total_faculty': total_faculty,
            'citations_this_year': journal_citations_this_year,
            'publications_this_year': journal_papers_this_year,
            'citations_per_paper': round(citations_per_paper, 2),
            'label': 'Avg Citations/Faculty Member (journal papers)',
        },
    }


@_apply_decorators(public_endpoint)
def kpis(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/kpis/?year=2026[&department_id=N]
    Three NCAAA-style KPIs, keyed by their original JSON field names for
    backward compatibility but corrected to the NCAAA definitions (see
    _compute_kpis()'s docstring for the 2026-12-17 fix):
        kpi_13_percent_faculty_published   (NCAAA KPI-P-09)
        kpi_14_avg_publications_per_faculty (NCAAA KPI-P-10)
        kpi_15_avg_citations_per_publication (NCAAA KPI-P-11 -- despite the
            key name, this is now avg citations PER ELIGIBLE FACULTY MEMBER
            over journal-venue papers, not per publication)
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    from datetime import datetime
    year_param = request.query_params.get('year')
    try:
        year = int(year_param) if year_param else datetime.now().year
    except ValueError:
        year = datetime.now().year

    dept_id = request.query_params.get('department_id')
    department_id = int(dept_id) if dept_id and dept_id.isdigit() else None

    return response.Response(_compute_kpis(tenant_id, year, department_id))


@_apply_decorators(public_endpoint)
def export_excel(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/export/excel/?years=2025,2026&sheets=overview,summary,departments,researchers,journals,conferences

    Workbook mirroring the admin export layout, scoped to the resolved
    tenant:
        Overview      — once
        Summary YYYY  — one per picked year
        Departments YYYY — one per year (journal/conference split + Q1-Q4)
        Researchers   — once (window + all-time + h-index)
        Journals YYYY / Conferences YYYY — one per picked year
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from django.http import HttpResponse
    from datetime import datetime

    # Parse + validate filters.
    years_param = (request.query_params.get('years') or '').strip()
    if years_param:
        requested = [int(y.strip()) for y in years_param.split(',') if y.strip().isdigit()]
        years = sorted([y for y in requested if y in DASHBOARD_YEARS]) or sorted(DASHBOARD_YEARS)
    else:
        years = sorted(DASHBOARD_YEARS)

    allowed_sheets = {'overview', 'summary', 'departments',
                      'researchers', 'journals', 'conferences'}
    sheets_param = (request.query_params.get('sheets') or '').strip()
    if sheets_param:
        sheets = ({s.strip().lower() for s in sheets_param.split(',') if s.strip()}
                  & allowed_sheets) or allowed_sheets
    else:
        sheets = allowed_sheets

    wb = Workbook()
    wb.remove(wb.active)

    # Shared styling.
    header_font = Font(bold=True, color='FFFFFF', size=11)
    header_fill = PatternFill('solid', fgColor='1D1D1F')
    header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    title_font = Font(bold=True, size=18, color='1D1D1F')
    label_font = Font(bold=True, size=10, color='86868B')
    big_value_font = Font(bold=True, size=24, color='1D1D1F')
    sublabel_font = Font(size=9, color='86868B')

    def _header_row(ws, headers):
        for col, h in enumerate(headers, 1):
            c = ws.cell(row=1, column=col, value=h)
            c.font = header_font; c.fill = header_fill; c.alignment = header_align
        ws.row_dimensions[1].height = 28

    # Venue classifier to split journals from conferences. The paper-level
    # VenueType (set by classification/dblp_venue.py from Crossref + DBLP) wins;
    # then the journal-level VenueType; then, since both are often blank, we
    # sniff the JournalName for the usual conference/proceedings tokens. `p` is
    # the paper alias (rp or the attributed_papers CTE alias ap).
    def _venue_case(p):
        return f'''
        CASE
            WHEN LOWER(COALESCE({p}."VenueType", '')) LIKE 'conference%%' THEN 'conference'
            WHEN LOWER(COALESCE({p}."VenueType", '')) = 'proceedings' THEN 'conference'
            WHEN LOWER(COALESCE(j."VenueType", '')) LIKE 'conference%%' THEN 'conference'
            WHEN LOWER(COALESCE(j."VenueType", '')) = 'proceedings' THEN 'conference'
            WHEN LOWER(COALESCE(j."JournalName", '')) LIKE '%%conference%%' THEN 'conference'
            WHEN LOWER(COALESCE(j."JournalName", '')) LIKE '%%proceedings%%' THEN 'conference'
            WHEN LOWER(COALESCE(j."JournalName", '')) LIKE '%%symposium%%' THEN 'conference'
            WHEN LOWER(COALESCE(j."JournalName", '')) LIKE '%%workshop%%' THEN 'conference'
            ELSE 'journal'
        END
    '''
    venue_case_ap = _venue_case('ap')
    venue_case_rp = _venue_case('rp')

    # Quartile eligibility: a Scopus Quartile is a JOURNAL ranking, so it counts
    # only for journal-venue papers -- exclude Conference proceedings and Book
    # chapters. Paper-level VenueType (curated, fully populated bar a few NULLs);
    # NULL is journal-eligible. %% -> % (these queries run through execute params).
    jelig_ap = ('(ap."VenueType" IS NULL '
                'OR (ap."VenueType" NOT ILIKE \'Conference%%\' '
                'AND ap."VenueType" NOT IN (\'Book\', \'Preprint\')))')

    years_label = ', '.join(str(y) for y in years)

    # --- Overview sheet ---
    if 'overview' in sheets:
        ws = wb.create_sheet('Overview')
        ws['A1'] = 'Litrix — Research Analytics Overview'
        ws['A1'].font = title_font
        ws.row_dimensions[1].height = 30
        ws['A2'] = f'Window: {years_label}'
        ws['A2'].font = sublabel_font

        with connection.cursor() as cur:
            # Same CTE-with-Authors-JOIN approach as the overview() endpoint,
            # so the Excel header totals match the dashboard exactly.
            cur.execute(f'''
                WITH attributed_papers AS (
                    SELECT DISTINCT
                        rp."PaperID",
                        rp."JournalID",
                        rp."PubYear",
                        rp."VenueType",
                        COALESCE(
                            (rp."RawData_Log"->'cited_by'->>'value')::int,
                            (rp."RawData_Log"->>'cited_by_count')::int,
                            0) AS cites
                    FROM "ResearchPaper" rp
                    JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                    WHERE rp."PubYear" = ANY(%s)
                      AND rp."TenantID" = %s
                      AND {NOT_RETRACTED_SQL}
                      AND {AFFILIATION_VERIFIED_SQL}
                )
                SELECT
                    (SELECT COUNT(DISTINCT u."UserID")
                       FROM "Users" u WHERE u."UserType" = 'Researcher'
                         AND u."TenantID" = %s),
                    (SELECT COUNT(DISTINCT a."UserID")
                       FROM "Authors" a
                       JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                       JOIN "Users" u ON u."UserID" = a."UserID"
                       WHERE u."UserType" = 'Researcher'
                         AND rp."PubYear" = ANY(%s)
                         AND rp."TenantID" = %s
                         AND {NOT_RETRACTED_SQL}
                         AND {AFFILIATION_VERIFIED_SQL}),
                    (SELECT COUNT(DISTINCT "PaperID") FROM attributed_papers),
                    (SELECT COUNT(DISTINCT ap."PaperID")
                       FROM attributed_papers ap
                       WHERE paper_quartile(ap."JournalID", ap."PubYear") = 'Q1'
                         AND (ap."VenueType" IS NULL
                          OR (ap."VenueType" NOT ILIKE 'Conference%%'
                              AND ap."VenueType" NOT IN ('Book', 'BookChapter', 'Preprint')))),
                    (SELECT COALESCE(SUM(cites), 0) FROM attributed_papers),
                    (SELECT COALESCE(ROUND(AVG(h_index)::numeric, 1), 0)
                       FROM ({H_INDEX_PER_USER_SQL}) hi WHERE h_index > 0)
            ''', [years, tenant_id, tenant_id, years, tenant_id, tenant_id])
            (total_researchers, active_researchers, total_papers,
             q1_papers, total_citations, avg_h) = cur.fetchone()

        labels = ['RESEARCHERS', 'PUBLICATIONS', 'CITATIONS', 'H-INDEX']
        values = [total_researchers, total_papers, total_citations, float(avg_h or 0)]
        subs = [f'{active_researchers} active',
                f'{q1_papers} in Q1 journals',
                f'received in {years_label}',
                'avg h-index']

        for col, (lbl, val, sub) in enumerate(zip(labels, values, subs)):
            c1 = ws.cell(row=4, column=col * 2 + 1, value=lbl); c1.font = label_font
            c2 = ws.cell(row=5, column=col * 2 + 1, value=val); c2.font = big_value_font
            c3 = ws.cell(row=6, column=col * 2 + 1, value=sub); c3.font = sublabel_font
        ws.row_dimensions[5].height = 36
        for ch in 'ABCDEFG':
            ws.column_dimensions[ch].width = 18

    # --- Summary YYYY sheets ---
    if 'summary' in sheets:
        for year in years:
            ws = wb.create_sheet(f'Summary {year}')
            _header_row(ws, ['Metric', 'Value'])
            with connection.cursor() as cur:
                # The CTE dedupes (author × paper) rows so each paper counts
                # once despite co-authorship, and the Authors JOIN drops
                # orphan papers — same "attributed to our faculty" semantics
                # as the dashboard.
                cur.execute(f'''
                    WITH attributed_papers AS (
                        SELECT DISTINCT
                            rp."PaperID",
                            rp."JournalID",
                            rp."PubYear",
                            rp."VenueType",
                            COALESCE(
                                (rp."RawData_Log"->'cited_by'->>'value')::int,
                                (rp."RawData_Log"->>'cited_by_count')::int, 0) AS cites
                        FROM "ResearchPaper" rp
                        JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                        WHERE rp."PubYear" = %s
                          AND rp."TenantID" = %s
                          AND {NOT_RETRACTED_SQL}
                          AND {AFFILIATION_VERIFIED_SQL}
                    )
                    SELECT
                        COUNT(DISTINCT ap."PaperID"),
                        COALESCE(SUM(ap.cites), 0),
                        COUNT(DISTINCT ap."PaperID")
                            FILTER (WHERE {venue_case_ap} = 'journal'),
                        COUNT(DISTINCT ap."PaperID")
                            FILTER (WHERE {venue_case_ap} = 'conference'),
                        COUNT(DISTINCT ap."PaperID") FILTER (WHERE paper_quartile(ap."JournalID", ap."PubYear") = 'Q1' AND {jelig_ap}),
                        COUNT(DISTINCT ap."PaperID") FILTER (WHERE paper_quartile(ap."JournalID", ap."PubYear") = 'Q2' AND {jelig_ap}),
                        COUNT(DISTINCT ap."PaperID") FILTER (WHERE paper_quartile(ap."JournalID", ap."PubYear") = 'Q3' AND {jelig_ap}),
                        COUNT(DISTINCT ap."PaperID") FILTER (WHERE paper_quartile(ap."JournalID", ap."PubYear") = 'Q4' AND {jelig_ap})
                    FROM attributed_papers ap
                    LEFT JOIN "Journals" j ON j."JournalID" = ap."JournalID"
                ''', [year, tenant_id])
                row = cur.fetchone()
            (total, citations, journals_c, confs_c, q1, q2, q3, q4) = row
            rows = [
                ('Year', year),
                ('Total Papers', total or 0),
                ('Total Citations', citations or 0),
                ('Journal Papers', journals_c or 0),
                ('Conference Papers', confs_c or 0),
                ('Q1 Papers', q1 or 0),
                ('Q2 Papers', q2 or 0),
                ('Q3 Papers', q3 or 0),
                ('Q4 Papers', q4 or 0),
            ]
            for ri, (m, v) in enumerate(rows, 2):
                ws.cell(row=ri, column=1, value=m)
                ws.cell(row=ri, column=2, value=v)
            ws.column_dimensions['A'].width = 22
            ws.column_dimensions['B'].width = 14

    # --- Departments YYYY sheets ---
    if 'departments' in sheets:
        for year in years:
            ws = wb.create_sheet(f'Departments {year}')
            _header_row(ws, [
                'Department', 'Researchers', 'Journal Papers', 'Conference Papers',
                'Total Papers', 'Citations', 'Q1', 'Q2', 'Q3', 'Q4',
            ])
            with connection.cursor() as cur:
                cur.execute(f'''
                    WITH dept_papers AS (
                        -- COUNTING, not access (AllowAny export, no permission
                        -- concept): attributed via department_for_paper(),
                        -- same rule as v_department_stats.
                        SELECT DISTINCT
                            department_for_paper(w."DepartmentID", rp."PubYear") AS "DepartmentID",
                            rp."PaperID",
                            {venue_case_rp} AS venue,
                            paper_quartile(rp."JournalID", rp."PubYear") AS quartile,
                            COALESCE(
                                (rp."RawData_Log"->'cited_by'->>'value')::int,
                                (rp."RawData_Log"->>'cited_by_count')::int, 0) AS cites
                        FROM "Works_In" w
                        JOIN "Authors" a ON a."UserID" = w."UserID"
                        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                        WHERE rp."PubYear" = %s
                          AND w."IsCurrentPosition" = TRUE
                          AND rp."TenantID" = %s
                          AND {NOT_RETRACTED_SQL}
                          AND {AFFILIATION_VERIFIED_SQL}
                    )
                    SELECT
                        d."DepartmentName",
                        (SELECT COUNT(DISTINCT w2."UserID") FROM "Works_In" w2
                           WHERE w2."DepartmentID" = d."DepartmentID"
                             AND w2."IsCurrentPosition" = TRUE) AS researchers,
                        COUNT(DISTINCT dp."PaperID") FILTER (WHERE dp.venue = 'journal'),
                        COUNT(DISTINCT dp."PaperID") FILTER (WHERE dp.venue = 'conference'),
                        COUNT(DISTINCT dp."PaperID"),
                        COALESCE(SUM(dp.cites), 0),
                        COUNT(DISTINCT dp."PaperID") FILTER (WHERE dp.quartile = 'Q1'),
                        COUNT(DISTINCT dp."PaperID") FILTER (WHERE dp.quartile = 'Q2'),
                        COUNT(DISTINCT dp."PaperID") FILTER (WHERE dp.quartile = 'Q3'),
                        COUNT(DISTINCT dp."PaperID") FILTER (WHERE dp.quartile = 'Q4')
                    FROM "Department" d
                    LEFT JOIN dept_papers dp ON dp."DepartmentID" = d."DepartmentID"
                    WHERE d."TenantID" = %s
                    GROUP BY d."DepartmentID", d."DepartmentName"
                    ORDER BY 5 DESC NULLS LAST
                ''', [year, tenant_id, tenant_id])
                for ri, row in enumerate(cur.fetchall(), 2):
                    for ci, v in enumerate(row, 1):
                        ws.cell(row=ri, column=ci, value=v or 0)
            widths = [28, 14, 16, 18, 14, 14, 8, 8, 8, 8]
            for ch, w in zip('ABCDEFGHIJ', widths):
                ws.column_dimensions[ch].width = w

    # --- Researchers sheet ---
    if 'researchers' in sheets:
        ws = wb.create_sheet('Researchers')
        _header_row(ws, [
            'Researcher', 'Department', 'Rank',
            'Papers (window)', 'Citations (window)',
            'Papers (all-time)', 'Citations (all-time)',
            'h-index (all-time)', 'Status', 'Scholar ID', 'ORCID',
        ])
        with connection.cursor() as cur:
            cur.execute(f'''
                SELECT
                    {_PUBLIC_NAME_SQL},
                    d."DepartmentName",
                    r."AcademicRank",
                    COALESCE((SELECT COUNT(*) FROM "Authors" a
                       JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                       WHERE a."UserID" = u."UserID"
                         AND rp."PubYear" = ANY(%s)
                         AND rp."TenantID" = %s
                         AND {NOT_RETRACTED_SQL}
                         AND {AFFILIATION_VERIFIED_SQL}), 0),
                    COALESCE((SELECT SUM(COALESCE(
                        (rp."RawData_Log"->'cited_by'->>'value')::int,
                        (rp."RawData_Log"->>'cited_by_count')::int, 0))
                        FROM "Authors" a JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                        WHERE a."UserID" = u."UserID"
                          AND rp."PubYear" = ANY(%s)
                          AND rp."TenantID" = %s
                          AND {NOT_RETRACTED_SQL}
                          AND {AFFILIATION_VERIFIED_SQL}), 0),
                    COALESCE((SELECT COUNT(*) FROM "Authors" a
                       JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                       WHERE a."UserID" = u."UserID"
                         AND rp."TenantID" = %s
                         AND {NOT_RETRACTED_SQL}
                         AND {AFFILIATION_VERIFIED_SQL}), 0),
                    COALESCE((SELECT SUM(COALESCE(
                        (rp."RawData_Log"->'cited_by'->>'value')::int,
                        (rp."RawData_Log"->>'cited_by_count')::int, 0))
                        FROM "Authors" a JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                        WHERE a."UserID" = u."UserID"
                          AND rp."TenantID" = %s
                          AND {NOT_RETRACTED_SQL}
                          AND {AFFILIATION_VERIFIED_SQL}), 0),
                    COALESCE(hi.h_index, 0),
                    CASE WHEN u."Email" LIKE '%%@litrix.placeholder' THEN 'Pending'
                         ELSE 'Active' END,
                    COALESCE(u."Scholar_ID", ''),
                    COALESCE(r."ORCID_ID", '')
                FROM "Users" u
                LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
                LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
                LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
                LEFT JOIN ({H_INDEX_PER_USER_SQL}) hi ON hi."UserID" = u."UserID"
                WHERE u."UserType" = 'Researcher'
                  AND u."TenantID" = %s
                ORDER BY 4 DESC NULLS LAST, 1, u."UserID"
            ''', [years, tenant_id, years, tenant_id, tenant_id, tenant_id, tenant_id, tenant_id])
            for ri, row in enumerate(cur.fetchall(), 2):
                row = list(row)
                row[2] = academic_rank.canonical_rank_or_raw(row[2])
                for ci, v in enumerate(row, 1):
                    ws.cell(row=ri, column=ci, value=v if v is not None else '')
        widths = [32, 22, 16, 14, 14, 14, 16, 12, 10, 14, 22]
        for ch, w in zip('ABCDEFGHIJK', widths):
            ws.column_dimensions[ch].width = w

    # --- Journals YYYY sheets ---
    if 'journals' in sheets:
        for year in years:
            ws = wb.create_sheet(f'Journals {year}')
            _header_row(ws, [
                'Department', 'Title',
                'Al-Baha Researchers', 'All Authors (raw)',
                'Journal', 'Quartile', 'IF', 'Indexing', 'Citations', 'DOI', *EXPORT_HEADERS,
            ])
            with connection.cursor() as cur:
                cur.execute(f'''
                    SELECT
                        string_agg(DISTINCT d."DepartmentName", ', '),
                        rp."Title",
                        array_agg(DISTINCT ARRAY[u."UserID"::text, {_PUBLIC_NAME_SQL}]),
                        COALESCE(rp."RawData_Log"->>'Authors',
                                 rp."RawData_Log"->>'authors', ''),
                        j."JournalName",
                        paper_quartile(rp."JournalID", rp."PubYear"),
                        jr."ImpactFactor",
                        rp."Indexing",
                        COALESCE(
                            (rp."RawData_Log"->'cited_by'->>'value')::int,
                            (rp."RawData_Log"->>'cited_by_count')::int, 0),
                        rp."DOI",
                        rp."PaperID"
                    FROM "ResearchPaper" rp
                    JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                    JOIN "Users" u ON u."UserID" = a."UserID"
                    LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
                    LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
                    LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                    LEFT JOIN LATERAL (
                        SELECT "ImpactFactor" FROM "JournalRankings"
                        WHERE "JournalID" = rp."JournalID"
                        ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1
                    ) jr ON TRUE
                    WHERE rp."PubYear" = %s
                      AND rp."TenantID" = %s
                      AND {venue_case_rp} = 'journal'
                      AND {NOT_RETRACTED_SQL}
                      AND {AFFILIATION_VERIFIED_SQL}
                    GROUP BY rp."PaperID", rp."Title", rp."JournalID",
                             rp."RawData_Log", j."JournalName",
                             jr."ImpactFactor", rp."Indexing", rp."DOI"
                    ORDER BY 9 DESC
                ''', [year, tenant_id])
                rows = cur.fetchall()
                extra = fetch_paper_enrichment(cur, tenant_id, [r[-1] for r in rows])
                for ri, row in enumerate(rows, 2):
                    row = [*row[:-1], *export_cells(extra.get(row[-1]))]
                    row[2] = _join_authors(row[2])
                    for ci, v in enumerate(row, 1):
                        ws.cell(row=ri, column=ci, value=v if v is not None else '')
            widths = [22, 60, 28, 50, 30, 10, 8, 12, 10, 30, 16, 16, 40]
            for ch, w in zip('ABCDEFGHIJKLM', widths):
                ws.column_dimensions[ch].width = w

    # --- Conferences YYYY sheets ---
    if 'conferences' in sheets:
        for year in years:
            ws = wb.create_sheet(f'Conferences {year}')
            _header_row(ws, [
                'Department', 'Title',
                'Al-Baha Researchers', 'All Authors (raw)',
                'Conference', 'Indexing', 'Citations', 'DOI', *EXPORT_HEADERS,
            ])
            with connection.cursor() as cur:
                cur.execute(f'''
                    SELECT
                        string_agg(DISTINCT d."DepartmentName", ', '),
                        rp."Title",
                        array_agg(DISTINCT ARRAY[u."UserID"::text, {_PUBLIC_NAME_SQL}]),
                        COALESCE(rp."RawData_Log"->>'Authors',
                                 rp."RawData_Log"->>'authors', ''),
                        j."JournalName",
                        rp."Indexing",
                        COALESCE(
                            (rp."RawData_Log"->'cited_by'->>'value')::int,
                            (rp."RawData_Log"->>'cited_by_count')::int, 0),
                        rp."DOI",
                        rp."PaperID"
                    FROM "ResearchPaper" rp
                    JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                    JOIN "Users" u ON u."UserID" = a."UserID"
                    LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
                    LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
                    LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                    WHERE rp."PubYear" = %s
                      AND rp."TenantID" = %s
                      AND {venue_case_rp} = 'conference'
                      AND {NOT_RETRACTED_SQL}
                      AND {AFFILIATION_VERIFIED_SQL}
                    GROUP BY rp."PaperID", rp."Title",
                             rp."RawData_Log", j."JournalName", rp."Indexing", rp."DOI"
                    ORDER BY 7 DESC
                ''', [year, tenant_id])
                rows = cur.fetchall()
                extra = fetch_paper_enrichment(cur, tenant_id, [r[-1] for r in rows])
                for ri, row in enumerate(rows, 2):
                    row = [*row[:-1], *export_cells(extra.get(row[-1]))]
                    row[2] = _join_authors(row[2])
                    for ci, v in enumerate(row, 1):
                        ws.cell(row=ri, column=ci, value=v if v is not None else '')
            widths = [22, 60, 28, 50, 40, 12, 10, 30, 16, 16, 40]
            for ch, w in zip('ABCDEFGHIJK', widths):
                ws.column_dimensions[ch].width = w

    if not wb.sheetnames:
        ws = wb.create_sheet('Empty')
        ws['A1'] = 'No sheets were selected. Pick at least one option and try again.'

    resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    fname = f'litrix-export-{datetime.now().strftime("%Y-%m-%d")}.xlsx'
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    wb.save(resp)
    return resp


@_apply_decorators(public_endpoint)
def trends(request, tenant_slug=None):
    """
    GET /u/<tenant_slug>/trends/
    Yearly papers + citations across the dashboard window, scoped to the
    resolved tenant. Retracted papers excluded so the chart lines up with
    the other KPIs.
    """
    tenant_id, err = _resolve_tenant_or_404(tenant_slug)
    if err is not None:
        return err
    years = list(DASHBOARD_YEARS)
    with connection.cursor() as cur:
        cur.execute(f'''
            WITH attributed_papers AS (
                SELECT DISTINCT
                    rp."PaperID",
                    rp."PubYear",
                    COALESCE(
                        (rp."RawData_Log"->'cited_by'->>'value')::int,
                        (rp."RawData_Log"->>'cited_by_count')::int,
                        0) AS cites
                FROM "ResearchPaper" rp
                JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                WHERE rp."PubYear" = ANY(%s)
                  AND rp."TenantID" = %s
                  AND {NOT_RETRACTED_SQL}
                  AND {AFFILIATION_VERIFIED_SQL}
            )
            SELECT
                "PubYear"                       AS year,
                COUNT(DISTINCT "PaperID")       AS papers,
                COALESCE(SUM(cites), 0)         AS citations
            FROM attributed_papers
            GROUP BY "PubYear"
            ORDER BY "PubYear"
        ''', [years, tenant_id])
        rows = cur.fetchall()
    return response.Response({
        'results': [
            {'year': r[0], 'papers': r[1] or 0, 'citations': r[2] or 0}
            for r in rows
        ]
    })
