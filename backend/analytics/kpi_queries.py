"""The one definition of KPI-P-09, P-10 and P-11, and of the lists behind them.

A number is never counted separately from its list: population() returns the people
and the papers, and figures() is their length or their sum. Used by
public_views._compute_kpis() (public dashboard, AI chat), kpi_views (the
Accreditation KPIs page and its Excel file) and tools/kpi_report.py.

No Django here: every function takes a cursor, so the psycopg2 tools can use it too.
Read-only. For what the KPIs mean see _compute_kpis().
"""
from typing import NamedTuple, Optional

import academic_rank

# Retracted papers must never count toward metrics (NCAAA/ABET/Scimago all
# exclude them). We match on title because the scrapers don't populate a
# flag consistently — Scholar uses "[retracted]", Scopus "RETRACTED:",
# retraction notes start with "Retraction note:". Embed NOT_RETRACTED_SQL
# in any WHERE clause. %% -> % once this runs through execute()'s own
# %-param substitution, here and below.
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
# about journal articles (KPI-P-11). Paper-level VenueType wins;
# Journals.VenueType is the fallback; NULL is journal-eligible. Same
# convention as v_department_stats's journal_papers column
# (20261205b_department_attribution_year_rule.sql) and exports.py's
# _JELIG; requires a "Journals" j join aliased exactly "j".
JOURNAL_VENUE_SQL = (
    '(COALESCE(rp."VenueType", j."VenueType") IS NULL'
    ' OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE \'Conference%%\''
    ' AND COALESCE(rp."VenueType", j."VenueType") NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))'
)

# The same expression as v_paper_citations.
CITES_EXPR = (
    'COALESCE('
    '(rp."RawData_Log"->\'cited_by\'->>\'value\')::int,'
    '(rp."RawData_Log"->>\'cited_by_count\')::int,'
    '0)'
)

# An official paper: confirmed Al-Baha, not retracted, not excluded.
OFFICIAL_SQL = f'({AFFILIATION_VERIFIED_SQL} AND {NOT_RETRACTED_SQL})'

# The one definition of the official h-index: the public site, the signed-in pages
# with the Al-Baha filter, their Excel files and Litrix AI.
# Compute h-index live from the paper × citations data rather than trust the
# stale Researcher.H_Index column. Definition: a researcher has h-index h if
# h of their papers each have >= h citations. We rank papers per author by
# citations DESC and take MAX(rank) where cites >= rank. Returns ("UserID",
# h_index); researchers with no attributed papers drop out (COALESCE downstream).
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
        WHERE {OFFICIAL_SQL}
          AND rp."TenantID" = %s
    ) ranked
    WHERE cites >= rnk
    GROUP BY "UserID"
'''
# Every embedding of H_INDEX_PER_USER_SQL adds exactly ONE new %s to its
# parent query (the TenantID above) -- insert tenant_id into the parent's
# param list at the matching textual position.


class Member(NamedTuple):
    """An active researcher in one current position (two positions, two rows)."""
    user_id: int
    department_id: Optional[int]
    rank: Optional[str]
    eligible: bool      # Professor, Associate or Assistant Professor
    unknown_rank: bool  # neither eligible nor a rank we leave out on purpose


class OfficialRow(NamedTuple):
    """An official paper of one eligible member, for one department."""
    user_id: int
    paper_id: int
    year: Optional[int]
    department_id: Optional[int]    # the one the paper counts for, see department_for_paper()
    is_journal: bool
    citations: int


class Population(NamedTuple):
    """The people and papers behind the KPIs of one year and one department (or
    the college). `published` can name someone who is not in `faculty`: papers from
    before their department was founded count for the department it came from."""
    faculty: list           # UserIDs, the denominator of every KPI
    unknown_rank: list      # Members, in no KPI
    published: dict         # {UserID: set of PaperIDs}, P-09
    papers: set             # PaperIDs, P-10
    journal_papers: dict    # {PaperID: (year, citations)}, P-11, all years

    @property
    def published_outside_faculty(self):
        return sorted(self.published.keys() - set(self.faculty))


def fetch_members(cur, tenant_id):
    eligible_sql, eligible_keys = academic_rank.eligible_rank_sql('r."AcademicRank"')
    excluded_sql, excluded_keys = academic_rank.excluded_rank_sql('r."AcademicRank"')
    cur.execute(f'''
        SELECT u."UserID", w."DepartmentID", r."AcademicRank", {eligible_sql}, {excluded_sql}
        FROM "Users" u
        JOIN "Researcher" r ON r."UserID" = u."UserID"
        JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
        WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s AND u."IsActive" = TRUE
        ORDER BY u."UserID", w."DepartmentID"
    ''', [eligible_keys, excluded_keys, tenant_id])
    return [Member(uid, dept, rank, eligible, not eligible and not excluded)
            for uid, dept, rank, eligible, excluded in cur.fetchall()]


def eligible_ids(members, department_id=None):
    return sorted({m.user_id for m in members
                   if m.eligible and (not department_id or m.department_id == department_id)})


def fetch_official_rows(cur, tenant_id, user_ids):
    """Every official paper, all years, of `user_ids`: the eligible faculty of the
    WHOLE tenant, also when only one department is asked for. Which department a
    paper counts for is department_for_paper()'s job, and that can differ from the
    author's own."""
    if not user_ids:
        return []
    cur.execute(f'''
        SELECT DISTINCT a."UserID", rp."PaperID", rp."PubYear",
               department_for_paper(w."DepartmentID", rp."PubYear"),
               {JOURNAL_VENUE_SQL}, {CITES_EXPR}
        FROM "ResearchPaper" rp
        JOIN "Authors" a ON a."PaperID" = rp."PaperID"
        JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        WHERE a."UserID" = ANY(%s)
          AND rp."TenantID" = %s
          AND {NOT_RETRACTED_SQL}
          AND {AFFILIATION_VERIFIED_SQL}
    ''', [list(user_ids), tenant_id])
    return [OfficialRow(*r) for r in cur.fetchall()]


def population(members, rows, year, department_id=None):
    if department_id:
        rows = [r for r in rows if r.department_id == department_id]
    published = {}
    for r in rows:
        if r.year == year:
            published.setdefault(r.user_id, set()).add(r.paper_id)
    return Population(
        faculty=eligible_ids(members, department_id),
        unknown_rank=[m for m in members
                      if m.unknown_rank and (not department_id or m.department_id == department_id)],
        published=published,
        papers={pid for pids in published.values() for pid in pids},
        journal_papers={r.paper_id: (r.year, r.citations) for r in rows if r.is_journal},
    )


def figures(pop, year):
    """The numbers of a Population. Every one is the length or the sum of a list."""
    faculty, journal = len(pop.faculty), list(pop.journal_papers.values())
    citations = sum(cites for _year, cites in journal)
    return {
        'eligible_faculty': faculty,
        'published': len(pop.published),
        'p09': round(len(pop.published) / faculty * 100, 1) if faculty else 0,
        'papers': len(pop.papers),
        'p10': round(len(pop.papers) / faculty, 2) if faculty else 0,
        'journal_papers': len(journal),
        'citations': citations,
        'p11': round(citations / faculty, 2) if faculty else 0,
        'journal_papers_this_year': sum(y == year for y, _cites in journal),
        'citations_this_year': sum(cites for y, cites in journal if y == year),
        'citations_per_paper': round(citations / len(journal), 2) if journal else 0,
    }


def fetch_all_official(cur, tenant_id, year):
    """{PaperID: set of DepartmentIDs} for every official paper of `year` with any
    linked member: also former members and ranks outside the KPIs. The same papers
    as "total papers" on the public dashboard. A former member counts for the last
    department they worked in."""
    cur.execute(f'''
        SELECT DISTINCT rp."PaperID", department_for_paper(w."DepartmentID", rp."PubYear")
        FROM "ResearchPaper" rp
        JOIN "Authors" a ON a."PaperID" = rp."PaperID"
        LEFT JOIN LATERAL (
            SELECT "DepartmentID" FROM (
                SELECT x."DepartmentID", RANK() OVER (
                    ORDER BY COALESCE(x."IsCurrentPosition", FALSE) DESC,
                             CASE WHEN x."IsCurrentPosition" THEN NULL ELSE x."StartDate" END DESC NULLS LAST
                ) AS place
                FROM "Works_In" x WHERE x."UserID" = a."UserID"
            ) positions WHERE place = 1
        ) w ON TRUE
        WHERE rp."TenantID" = %s AND rp."PubYear" = %s
          AND {NOT_RETRACTED_SQL}
          AND {AFFILIATION_VERIFIED_SQL}
    ''', [tenant_id, year])
    papers = {}
    for paper_id, department_id in cur.fetchall():
        papers.setdefault(paper_id, set()).add(department_id)
    return papers
