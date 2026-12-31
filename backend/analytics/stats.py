"""Shared stats logic for the dashboard and reports.

Holds the year window, HoD scoping, the affiliation-filter parse, the canonical
citation/affiliation SQL fragments, and the per-department / per-researcher
windowed aggregates. The views and the Excel export both import from here so
their numbers can't drift apart.
"""
from .kpi_queries import H_INDEX_PER_USER_SQL
from .paper_enrichment import IN_WOS

# A member who is shown on the site and counted as a researcher ("Users" is `u`).
# NULL is active: only an explicit FALSE deactivates. For lists and head counts of
# people only -- a paper, its citations and its author names never depend on it.
ACTIVE_USER_SQL = 'u."IsActive" IS NOT FALSE'

# YEAR_FLOOR is the institutional "all-time" floor: the College of Computing
# was founded in 2011, so cumulative KPIs (totals strip, per-dept tables) start
# there. CHART_YEAR_FLOOR (2019) is the trend-chart floor — stretching the
# yearly charts back to 2011 just gives a sparse X-axis and buries recent
# growth. Both upper bounds slide forward with the current year.
YEAR_FLOOR        = 2011
CHART_YEAR_FLOOR  = 2019


def _default_focus_years():
    from datetime import datetime
    current = datetime.now().year
    return list(range(YEAR_FLOOR, current + 1))


def _default_chart_years():
    """Used by the time-series chart payload — see CHART_YEAR_FLOOR."""
    from datetime import datetime
    current = datetime.now().year
    return list(range(CHART_YEAR_FLOOR, current + 1))


FOCUS_YEARS = _default_focus_years()


def _resolve_years(request) -> list:
    """Read the year filter from ?year= / ?years= — one year, a comma list, or
    nothing (defaults to FOCUS_YEARS). Non-numeric entries in the list are
    dropped so a stray comma or trailing space won't 500 the dashboard.
    """
    raw = (
        request.query_params.get('year')
        or request.query_params.get('years')
        or ''
    )
    if raw:
        years = []
        for part in raw.split(','):
            part = part.strip()
            if part.isdigit():
                years.append(int(part))
        if years:
            return years
    return list(FOCUS_YEARS)


def _hod_scope_department_id(request):
    """The one department a HoD-scoped user is limited to, or None for
    institution-wide roles (Admin/Dean).

    A HoD has `view_dept_researchers` but not `view_all_researchers`. We resolve
    their department from `Department.HeadID` first, then their current
    `Works_In` position — invite-provisioned HoDs are linked via Works_In, not
    HeadID. Returns the sentinel -1 when a HoD has no department at all, so
    callers scope to nothing rather than leaking every department.
    """
    u = getattr(request, 'user', None)
    if not (u and u.is_authenticated):
        return None
    if not u.has_litrix_perm('view_dept_researchers'):
        return None
    if u.has_litrix_perm('view_all_researchers'):
        return None

    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(
            'SELECT "DepartmentID" FROM "Department" WHERE "HeadID" = %s LIMIT 1',
            [u.user_id],
        )
        r = cur.fetchone()
        if not r:
            cur.execute(
                'SELECT "DepartmentID" FROM "Works_In" '
                'WHERE "UserID" = %s AND "IsCurrentPosition" = TRUE '
                'ORDER BY "StartDate" DESC LIMIT 1',
                [u.user_id],
            )
            r = cur.fetchone()
    return r[0] if r else -1


def _albaha_only(request):
    """True when papers of another university are left out. Always for everybody
    who is not an Admin, whatever the request says: this is the one place that
    decides it. An Admin asks for it with ?affiliation=albaha."""
    if getattr(getattr(request, 'user', None), 'user_type', None) != 'Admin':
        return True
    qp = getattr(request, 'query_params', None) or getattr(request, 'GET', {})
    v = (qp.get('affiliation') or '').strip().lower()
    return v in ('albaha', 'al-baha', 'verified', 'true', '1')


# Single source of truth for two SQL fragments every dashboard/report surface
# needs: the per-paper "citations received in a set of years" sum and the
# Al-Baha affiliation filter. These were copy-pasted across overview(), the
# /departments helpers, and export_excel(), which is exactly how those surfaces
# drifted apart before — change the rule here and it propagates everywhere.
# `alias` is the ResearchPaper alias in the target query (rp, rp_all, rp2,
# rp_w, ...). `_cites_expr` emits one %s per year; the caller appends
# [str(y) for y in years] to its params where the expr appears.

def _cites_expr(alias, years):
    """Per-paper citations RECEIVED in `years` (sum of CitationsByYear keys)."""
    return ' + '.join(
        f'COALESCE(({alias}."CitationsByYear"->>%s)::int, 0)' for _ in years
    ) or '0'


# Two INTENT-REVEALING affiliation filters. There used to be one `_affil_clause`
# doing double duty, which is exactly how a screen ends up silently counting
# unverified papers as Al-Baha. Splitting it forces every caller to make a
# conscious choice — "do I want VERIFIED facts, or the ACTIVE working set?" —
# so the wrong filter can never be picked just because it "looked right".
#
# Policy (2026-08-02): AffiliationVerified is a tri-state — TRUE (confirmed
# Al-Baha), FALSE (confirmed authored elsewhere), NULL (not yet verified =
# UNKNOWN). NULL is NOT proof of Al-Baha, so it must never inflate an official
# number.
#
#   Component                         Filter
#   --------------------------------- --------------------------------
#   KPIs (papers/citations/Q/...)     verified_affil_clause  (TRUE only)
#   KPI drill-down lists              verified_affil_clause  (must match the KPI)
#   Official Excel export             verified_affil_clause
#   Top Papers highlight list         active_affil_clause    (TRUE+NULL, badged)
#   Verification screen / queue       no filter (shows all three states)

def verified_affil_clause(albaha_only, alias):
    """CONFIRMED Al-Baha only (AffiliationVerified = TRUE), or '' when the
    filter is off. Use for every OFFICIAL number: KPIs, their drill-downs, and
    the official export — so the figure is defensible and a KPI always equals
    the rows you see when you open it.

    2026-12-09: unconditionally excludes non-paper Scholar-imported records
    (committee/editorial-board/call-for-papers/etc., see
    reports/non_paper_scholar_records_audit_2026-12-09.sql) regardless of
    albaha_only — exclusion ≠ affiliation, a junk row is never a real paper
    no matter which Al-Baha filter state the dashboard is in."""
    excluded = f' AND ({alias}."ExcludedReason" IS NULL)'
    if not albaha_only:
        return excluded
    return excluded + f' AND ({alias}."AffiliationVerified" = TRUE)'


def active_affil_clause(albaha_only, alias):
    """The ACTIVE working set: keep TRUE + not-yet-verified NULL, drop only
    confirmed-elsewhere FALSE. Use for highlight/working lists that should still
    surface unverified papers WITH a 'Pending' badge rather than hide them.
    NEVER use this for an official count.

    (The Top Papers list in views.overview() is the current consumer of this
    policy; it applies the same `IS DISTINCT FROM FALSE` predicate inline as a
    correlated subquery because it selects from the v_top_papers view, which has
    no `rp` alias to hang this clause on. New list endpoints should call this.)

    2026-12-09: unconditionally excludes non-paper records, same reasoning
    as verified_affil_clause() above."""
    excluded = f' AND ({alias}."ExcludedReason" IS NULL)'
    if not albaha_only:
        return excluded
    return excluded + f' AND ({alias}."AffiliationVerified" IS DISTINCT FROM FALSE)'


def h_index_source(albaha_only, tenant_id):
    """(SQL, params) of the rows "UserID", h_index, to join as `(SQL) hi`: the official
    h-index with the Al-Baha filter, the one of every paper without it. A member can
    have no row."""
    if albaha_only:
        return H_INDEX_PER_USER_SQL, [tenant_id]
    return 'SELECT "UserID", h_index FROM v_researcher_h_index', []


def sort_rows(rows, ordering):
    """Sort serialized rows by the numbers they show, for terms like '-h_index'. No
    value counts as the largest one, as in the database."""
    for term in reversed(ordering or ()):
        key = term.lstrip('-')
        rows.sort(key=lambda r: (r[key] is None, 0 if r[key] is None else r[key]), reverse=term.startswith('-'))


def dept_head_stats(albaha_only, tenant_id):
    """{department_id: head counts and h-index of its active researchers}. The same
    definitions as v_department_stats, which counts inactive members too. With the
    Al-Baha filter the h-index is the official one, of the departments of the tenant."""
    from django.db import connection
    h_sql, h_params = h_index_source(albaha_only, tenant_id)
    tenant = 'WHERE d."TenantID" = %s' if albaha_only else ''
    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT d."DepartmentID" AS department_id,
                   COUNT(m."UserID") AS total_researchers,
                   COUNT(m."UserID") FILTER (WHERE m."LastSyncedAt" IS NOT NULL) AS active_researchers,
                   COALESCE(ROUND(AVG(m.h_index), 1), 0) AS avg_h_index,
                   COALESCE(MAX(m.h_index), 0) AS max_h_index
            FROM "Department" d
            LEFT JOIN (
                SELECT DISTINCT w."DepartmentID", u."UserID", r."LastSyncedAt",
                       COALESCE(hi.h_index, 0) AS h_index
                FROM "Users" u
                JOIN "Researcher" r ON r."UserID" = u."UserID"
                JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
                LEFT JOIN ({h_sql}) hi ON hi."UserID" = u."UserID"
                WHERE u."UserType" = 'Researcher' AND {ACTIVE_USER_SQL}
            ) m ON m."DepartmentID" = d."DepartmentID"
            {tenant}
            GROUP BY d."DepartmentID"
        ''', h_params + ([tenant_id] if albaha_only else []))
        cols = [c[0] for c in cur.description][1:]
        return {row[0]: dict(zip(cols, row[1:])) for row in cur.fetchall()}


# This-period (FOCUS_YEARS) per-paper stats for the /departments page.
# v_department_stats / v_researcher_stats are all-time + lifetime citations,
# which disagreed with the overview dashboard. Rather than rewrite those shared
# views (a researcher's lifetime total is legitimately different elsewhere), we
# recompute the period-scoped numbers here with the overview's definition and
# override them onto the serialized rows.
def _dept_cards_windowed(years, albaha_only=False):
    """Returns {department_id: {windowed paper/citation fields}} matching the
    overview dashboard's departments block. Citations are deduped per
    (department, paper) so a paper co-authored within a department counts once.
    When albaha_only, papers confirmed authored elsewhere (AffiliationVerified
    = FALSE) are dropped — same predicate the overview uses."""
    from django.db import connection
    year_strs = [str(y) for y in years]
    yk = _cites_expr('rp_all', years)
    affil_rp    = verified_affil_clause(albaha_only, 'rp')
    affil_rpall = verified_affil_clause(albaha_only, 'rp_all')
    # A Scopus Quartile is a JOURNAL ranking: count it only for journal-venue
    # papers (exclude Conference proceedings and Book chapters). Paper-level
    # VenueType wins, journal fallback for safety.
    jelig = ('(COALESCE(rp."VenueType", j."VenueType") IS NULL '
             'OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE \'Conference%%\' '
             'AND COALESCE(rp."VenueType", j."VenueType") NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))')
    # COUNTING, not access (this is a dashboard-serialization helper, no
    # permission concept): total_papers/q1-q4/scopus/isi/venue-split and
    # total_citations are attributed via department_for_paper() (dept_papers/
    # dept_citations CTEs below), same rule as v_department_stats. The
    # researcher roster is not read here at all (department_id is the only
    # key), so there is nothing current-Works_In-based left to preserve.
    sql = f'''
        WITH dept_citations AS (
            SELECT department_for_paper(dept, pub_year) AS did, SUM(cites) AS total_citations FROM (
                SELECT DISTINCT w."DepartmentID" AS dept, rp_all."PubYear" AS pub_year, rp_all."PaperID" AS pid,
                       ({yk}) AS cites
                FROM "Works_In" w
                JOIN "Authors" a ON a."UserID" = w."UserID"
                JOIN "ResearchPaper" rp_all ON rp_all."PaperID" = a."PaperID"
                WHERE w."IsCurrentPosition" = TRUE{affil_rpall}
            ) ded GROUP BY department_for_paper(dept, pub_year)
        ),
        dept_papers AS (
            SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
                COUNT(DISTINCT rp."PaperID") AS total_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q1' AND {jelig}) AS total_q1_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q2' AND {jelig}) AS total_q2_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q3' AND {jelig}) AS total_q3_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q4' AND {jelig}) AS total_q4_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."Indexing" = 'Scopus' OR paper_quartile(rp."JournalID", rp."PubYear") IS NOT NULL) AS total_scopus_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE {IN_WOS}) AS total_isi_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") ILIKE 'Conference%%') AS conference_papers,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."PaperID" IS NOT NULL AND {jelig}) AS journal_papers
            FROM "Works_In" w
            JOIN "Authors" a ON a."UserID" = w."UserID"
            JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID" AND rp."PubYear" = ANY(%s){affil_rp}
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            WHERE w."IsCurrentPosition" = TRUE
            GROUP BY department_for_paper(w."DepartmentID", rp."PubYear")
        )
        SELECT d."DepartmentID" AS department_id,
            COALESCE(MAX(dp.total_papers), 0) AS total_papers,
            COALESCE(MAX(dp.total_q1_papers), 0) AS total_q1_papers,
            COALESCE(MAX(dp.total_q2_papers), 0) AS total_q2_papers,
            COALESCE(MAX(dp.total_q3_papers), 0) AS total_q3_papers,
            COALESCE(MAX(dp.total_q4_papers), 0) AS total_q4_papers,
            COALESCE(MAX(dp.total_scopus_papers), 0) AS total_scopus_papers,
            COALESCE(MAX(dp.total_isi_papers), 0) AS total_isi_papers,
            COALESCE(MAX(dp.conference_papers), 0) AS conference_papers,
            COALESCE(MAX(dp.journal_papers), 0) AS journal_papers,
            COALESCE(MAX(dc.total_citations), 0) AS total_citations
        FROM "Department" d
        LEFT JOIN dept_papers dp ON dp.department_id = d."DepartmentID"
        LEFT JOIN dept_citations dc ON dc.did = d."DepartmentID"
        GROUP BY d."DepartmentID"
    '''
    out = {}
    with connection.cursor() as cur:
        cur.execute(sql, year_strs + [years])
        cols = [c[0] for c in cur.description]
        for row in cur.fetchall():
            rec = dict(zip(cols, row))
            out[rec.pop('department_id')] = {k: int(v or 0) for k, v in rec.items()}
    return out


def official_h_index(user_ids, tenant_id):
    """{user_id: official h-index}, 0 for a member without one."""
    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(f'SELECT "UserID", h_index FROM ({H_INDEX_PER_USER_SQL}) hi WHERE "UserID" = ANY(%s)',
                    [tenant_id, list(user_ids)])
        return {**dict.fromkeys(user_ids, 0), **dict(cur.fetchall())}


def official_researcher_stats(user_ids, tenant_id):
    """{user_id: the numbers of v_researcher_stats over official papers only}. The view
    counts every paper of the member."""
    from django.db import connection
    h_index = official_h_index(user_ids, tenant_id)
    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT u.id,
                   COUNT(rp."PaperID") AS total_papers,
                   COUNT(rp."PaperID") FILTER (WHERE rp."PubYear" >= EXTRACT(year FROM CURRENT_DATE) - 4) AS papers_last_5_years,
                   COALESCE(SUM(pc.citations), 0) AS total_citations,
                   COALESCE(ROUND(SUM(pc.citations)::numeric / NULLIF(COUNT(rp."PaperID"), 0), 2), 0)::text AS avg_citations_per_paper,
                   MIN(rp."PubYear") AS first_pub_year,
                   MAX(rp."PubYear") AS last_pub_year,
                   COUNT(rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q1'
                       AND (rp."VenueType" IS NULL OR (rp."VenueType" NOT ILIKE 'Conference%%'
                            AND rp."VenueType" NOT IN ('Book', 'BookChapter', 'Preprint')))) AS q1_papers,
                   COUNT(rp."PaperID") FILTER (WHERE rp."Source" = 'Both') AS cross_validated_papers,
                   COUNT(rp."PaperID") FILTER (WHERE rp."Indexing" = 'Scopus'
                       OR paper_quartile(rp."JournalID", rp."PubYear") IS NOT NULL) AS scopus_papers,
                   COUNT(rp."PaperID") FILTER (WHERE {IN_WOS}) AS isi_papers,
                   COUNT(rp."PaperID") FILTER (WHERE rp."Source" = 'Manual') AS manual_papers
            FROM UNNEST(%s::int[]) AS u(id)
            LEFT JOIN "Authors" a ON a."UserID" = u.id
            LEFT JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"{verified_affil_clause(True, 'rp')}
            LEFT JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
            GROUP BY u.id
        ''', [list(user_ids)])
        cols = [c[0] for c in cur.description][1:]
        return {row[0]: {**dict(zip(cols, row[1:])), 'h_index': h_index[row[0]]} for row in cur.fetchall()}


def _researcher_rows_windowed(years, user_ids, albaha_only=False):
    """Returns {user_id: {total_papers, q1_papers, total_citations}} for the
    given researchers, this-period per-paper (papers PUBLISHED in window;
    citations RECEIVED in window across all their papers — matching overview).
    When albaha_only, papers confirmed authored elsewhere are dropped."""
    from django.db import connection
    if not user_ids:
        return {}
    year_strs = [str(y) for y in years]
    yk = _cites_expr('rp', years)
    affil = verified_affil_clause(albaha_only, 'rp')
    # Quartile is a journal ranking: exclude Conference/Book venues from Q1.
    jelig = ('(rp."VenueType" IS NULL '
             'OR (rp."VenueType" NOT ILIKE \'Conference%%\' AND rp."VenueType" NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))')
    sql = f'''
        SELECT a."UserID" AS uid,
            COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."PubYear" = ANY(%s)) AS total_papers,
            COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."PubYear" = ANY(%s) AND paper_quartile(rp."JournalID", rp."PubYear") = 'Q1' AND {jelig}) AS q1_papers,
            COALESCE(SUM({yk}), 0) AS total_citations
        FROM "Authors" a
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        WHERE a."UserID" = ANY(%s){affil}
        GROUP BY a."UserID"
    '''
    out = {}
    with connection.cursor() as cur:
        cur.execute(sql, [years, years] + year_strs + [list(user_ids)])
        for uid, papers, q1, cites in cur.fetchall():
            out[uid] = {
                'total_papers':    int(papers or 0),
                'q1_papers':       int(q1 or 0),
                'total_citations': int(cites or 0),
            }
    return out
