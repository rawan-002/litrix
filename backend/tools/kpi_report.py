"""Read-only NCAAA research KPI report (2026-12-17): KPI-P-09/P-10/P-11 per
department plus a college total, using the exact same eligible-faculty
definition as analytics.public_views._compute_kpis() (academic_rank.py --
the shared source of truth for "who counts as eligible faculty": Professor/
Associate Professor/Assistant Professor only, Arabic or English spelling;
Lecturer/Teaching Assistant explicitly excluded; an unrecognized rank is
excluded too and reported, never silently counted).

The KPI SQL itself is re-expressed here in raw psycopg2 rather than
imported from analytics.public_views, because that module is Django-only
(django.db.connection, needs the app registry/settings loaded) while this
script follows the same standalone psycopg2 + litrix_db.db() architecture
as every other backend/ and backend/tools/ script (see CLAUDE.md's
two-write-path note). Every formula/filter below (NOT_RETRACTED_SQL,
AFFILIATION_VERIFIED_SQL, JOURNAL_VENUE_SQL, CITES_EXPR, and the
published_count/pubs_in_year/distinct_journal_papers queries) is kept
byte-for-byte equivalent to _compute_kpis() -- if one changes, change both.

NO WRITES anywhere. Read-only.

KPI-P-09 = eligible faculty with >=1 official paper in --year attributed
    to the dept / eligible faculty in dept * 100.
KPI-P-10 = distinct official papers in --year with >=1 eligible-faculty
    author attributed to the dept / eligible faculty in dept.
KPI-P-11 = total citations (same expression as v_paper_citations) of the
    dept's distinct official JOURNAL-venue papers by eligible faculty, all
    years as of today, / eligible faculty in dept. Supplementary fields:
    the same total restricted to papers published in --year, and
    citations-per-paper.
KPI-PG-12 (students) is NOT computed here -- summary.csv carries an empty
    column with a note, per the explicit scope of this task; it needs a
    student list and enrolment totals this script has no access to.

Output (reports/kpi_<year>/):
    summary.csv -- one row per department + a "College Total" row:
        DepartmentID, DepartmentName, EligibleFaculty, PublishedFaculty,
        KPI_P09_PercentPublished, Papers, KPI_P10_AvgPublicationsPerFaculty,
        Citations, KPI_P11_AvgCitationsPerFaculty, CitationsThisYear,
        PublicationsThisYear, CitationsPerPaper, UnknownRankFacultyCount,
        KPI_PG12_Students, KPI_PG12_Note
    evidence_dept_<DepartmentID>_faculty.csv -- one row per eligible
        faculty member of that department: UserID, Name, AcademicRank,
        PapersInYear, CitationsAllTimeJournal. Names and ranks are in
        English (see display_name()), here and in the papers file
    evidence_dept_<DepartmentID>_papers.csv -- one row per distinct
        official paper attributed to that department (any year, any
        eligible author): PaperID, Title, DOI, PubYear, Venue, Citations,
        CountsForP10 (yes = PubYear is --year; also the P-09 papers),
        CountsForP11 (yes = journal venue, any year), EligibleAuthors
        (names of the eligible faculty who make the paper count for THIS
        department, "; "-separated). Reconciles with summary.csv:
            rows with CountsForP10=yes                      = Papers
            SUM(Citations) where CountsForP11=yes           = Citations
            the same two, CountsForP10=yes AND CountsForP11=yes
                              = PublicationsThisYear / CitationsThisYear
        A paper shared by two departments is listed in both files, so the
        per-department files do not add up to the College Total row.

Usage (run from backend/):
    python tools/kpi_report.py --tenant-slug <slug> [--year 2026] [--local]
--local is required whenever DATABASE_URL is empty (litrix_db.
require_explicit_local()). A non-local DATABASE_URL (production) is
refused unless LITRIX_ALLOW_PROD=1 is set in the environment
(litrix_db.guard_host()) -- this script never sets that itself.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
import academic_rank  # noqa: E402
from analytics.display_name import resolve_display_name  # noqa: E402  (pure, no Django)

setup_utf8_stdout()

# Kept byte-for-byte equivalent to analytics/public_views.py's own
# NOT_RETRACTED_SQL/AFFILIATION_VERIFIED_SQL/JOURNAL_VENUE_SQL/CITES_EXPR --
# see that module for the rationale behind each. %% -> % once this runs
# through execute()'s own %-param substitution.
RETRACTION_PATTERNS = (
    "rp.\"Title\" ILIKE 'RETRACTED:%%'",
    "rp.\"Title\" ILIKE 'RETRACTED %%'",
    "rp.\"Title\" ILIKE '[retracted]%%'",
    "rp.\"Title\" ILIKE 'Retraction Note%%'",
    "rp.\"Title\" ILIKE 'Retraction note%%'",
    "rp.\"Title\" ILIKE 'Withdrawn:%%'",
)
NOT_RETRACTED_SQL = "(NOT (" + " OR ".join(RETRACTION_PATTERNS) + ') AND rp."ExcludedReason" IS NULL)'
AFFILIATION_VERIFIED_SQL = '(rp."AffiliationVerified" = TRUE)'
JOURNAL_VENUE_SQL = (
    '(COALESCE(rp."VenueType", j."VenueType") IS NULL'
    ' OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE \'Conference%%\''
    ' AND COALESCE(rp."VenueType", j."VenueType") NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))'
)
CITES_EXPR = (
    'COALESCE('
    '(rp."RawData_Log"->\'cited_by\'->>\'value\')::int,'
    '(rp."RawData_Log"->>\'cited_by_count\')::int,'
    '0)'
)

SUMMARY_FIELDS = [
    'DepartmentID', 'DepartmentName', 'EligibleFaculty', 'PublishedFaculty',
    'KPI_P09_PercentPublished', 'Papers', 'KPI_P10_AvgPublicationsPerFaculty',
    'Citations', 'KPI_P11_AvgCitationsPerFaculty', 'CitationsThisYear',
    'PublicationsThisYear', 'CitationsPerPaper', 'UnknownRankFacultyCount',
    'KPI_PG12_Students', 'KPI_PG12_Note',
]
FACULTY_EVIDENCE_FIELDS = ['UserID', 'Name', 'AcademicRank', 'PapersInYear', 'CitationsAllTimeJournal']
PAPER_EVIDENCE_FIELDS = [
    'PaperID', 'Title', 'DOI', 'PubYear', 'Venue', 'Citations',
    'CountsForP10', 'CountsForP11', 'EligibleAuthors',
]


# ---------------------------------------------------------------------------
# DB reads (read-only)
# ---------------------------------------------------------------------------

def fetch_tenant_id(conn, tenant_slug):
    with conn.cursor() as cur:
        cur.execute('SELECT "TenantID" FROM "Tenant" WHERE "Slug" = %s AND "Status" = \'active\'', [tenant_slug])
        row = cur.fetchone()
    if not row:
        raise SystemExit(f'No active tenant with slug {tenant_slug!r}')
    return row[0]


def fetch_departments(conn, tenant_id):
    with conn.cursor() as cur:
        cur.execute('SELECT "DepartmentID", "DepartmentName" FROM "Department" '
                    'WHERE "TenantID" = %s ORDER BY "DepartmentID"', [tenant_id])
        return [{'DepartmentID': r[0], 'DepartmentName': r[1]} for r in cur.fetchall()]


def fetch_tenant_wide_eligible_user_ids(conn, tenant_id):
    """Every eligible faculty member tenant-wide (current Works_In row,
    active, eligible rank) -- deliberately NOT dept-restricted, for the
    same reason as _compute_kpis(): department_for_paper() (applied per
    query below) decides which department a given PAPER counts toward, and
    that can differ from an author's own current department (the year-
    rule redirect)."""
    eligible_sql, eligible_keys = academic_rank.eligible_rank_sql('r."AcademicRank"')
    with conn.cursor() as cur:
        cur.execute(f'''
            SELECT u."UserID"
            FROM "Users" u
            JOIN "Researcher" r ON r."UserID" = u."UserID"
            JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s
              AND u."IsActive" = TRUE
              AND {eligible_sql}
        ''', [tenant_id, eligible_keys])
        return [r[0] for r in cur.fetchall()]


def display_name(user_id, scholar_name, first_name, last_name, email):
    """English display name with the same fallback as analytics/exports.py:
    ScholarDisplayName, else a genuine Latin FirstName + LastName, else the
    email -- never FullName_Ar."""
    return resolve_display_name(scholar_name, first_name, last_name) or email or f'User #{user_id}'


def _person(row):
    return {'UserID': row[0], 'Name': display_name(*row[:5]),
            'AcademicRank': academic_rank.canonical_rank_or_raw(row[5])}


def fetch_dept_roster(conn, tenant_id, department_id):
    """Eligible-faculty headcount roster (current Works_In membership),
    dept-scoped if department_id is given -- (UserID, Name, AcademicRank).
    This is the KPI denominator for that department (or the whole tenant
    when department_id is None)."""
    eligible_sql, eligible_keys = academic_rank.eligible_rank_sql('r."AcademicRank"')
    dept_clause = ' AND w."DepartmentID" = %s' if department_id else ''
    params = [tenant_id, eligible_keys] + ([department_id] if department_id else [])
    with conn.cursor() as cur:
        cur.execute(f'''
            SELECT u."UserID", u."ScholarDisplayName", u."FirstName", u."LastName", u."Email",
                   r."AcademicRank"
            FROM "Users" u
            JOIN "Researcher" r ON r."UserID" = u."UserID"
            JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s
              AND u."IsActive" = TRUE
              AND {eligible_sql}{dept_clause}
            ORDER BY u."UserID"
        ''', params)
        return [_person(r) for r in cur.fetchall()]


def fetch_unknown_rank_faculty(conn, tenant_id, department_id):
    """Faculty in scope (same dept-scoping as fetch_dept_roster) whose rank
    is neither eligible nor explicitly excluded -- never silently folded
    into the roster either way."""
    eligible_sql, eligible_keys = academic_rank.eligible_rank_sql('r."AcademicRank"')
    excluded_sql, excluded_keys = academic_rank.excluded_rank_sql('r."AcademicRank"')
    dept_clause = ' AND w."DepartmentID" = %s' if department_id else ''
    params = [tenant_id, eligible_keys, excluded_keys] + ([department_id] if department_id else [])
    with conn.cursor() as cur:
        cur.execute(f'''
            SELECT u."UserID", u."ScholarDisplayName", u."FirstName", u."LastName", u."Email",
                   r."AcademicRank"
            FROM "Users" u
            JOIN "Researcher" r ON r."UserID" = u."UserID"
            JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            WHERE u."UserType" = 'Researcher' AND u."TenantID" = %s
              AND u."IsActive" = TRUE
              AND NOT {eligible_sql} AND NOT {excluded_sql}{dept_clause}
            ORDER BY u."UserID"
        ''', params)
        return [_person(r) for r in cur.fetchall()]


def compute_department_kpi_counts(conn, tenant_id, eligible_user_ids, department_id, year):
    """published_count (P-09 numerator), pubs_in_year (P-10 numerator),
    and the P-11 journal-paper population -- see module docstring; kept in
    lockstep with _compute_kpis()'s own queries."""
    if not eligible_user_ids:
        return {
            'published_count': 0, 'pubs_in_year': 0, 'journal_papers_all': 0,
            'journal_citations_all': 0, 'journal_citations_this_year': 0,
            'journal_papers_this_year': 0,
        }

    dept_filter_papers = ' AND department_for_paper(w."DepartmentID", rp."PubYear") = %s' if department_id else ''
    dept_params = [department_id] if department_id else []

    with conn.cursor() as cur:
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

    return {
        'published_count': published_count,
        'pubs_in_year': pubs_in_year,
        'journal_papers_all': row[0] or 0,
        'journal_citations_all': row[1] or 0,
        'journal_citations_this_year': row[2] or 0,
        'journal_papers_this_year': row[3] or 0,
    }


def fetch_faculty_evidence(conn, user_ids, year):
    """{UserID: {'PapersInYear': n, 'CitationsAllTimeJournal': n}} -- each
    person's OWN official papers (any venue) in `year`, and their own
    official JOURNAL-venue papers' total citations, all years. Per-person
    evidence, not department_for_paper()-attributed (that's a department-
    counting concept, not a personal one)."""
    result = {uid: {'PapersInYear': 0, 'CitationsAllTimeJournal': 0} for uid in user_ids}
    if not user_ids:
        return result
    with conn.cursor() as cur:
        cur.execute(f'''
            SELECT a."UserID", COUNT(DISTINCT rp."PaperID")
            FROM "Authors" a JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
            WHERE a."UserID" = ANY(%s) AND rp."PubYear" = %s
              AND {NOT_RETRACTED_SQL} AND {AFFILIATION_VERIFIED_SQL}
            GROUP BY a."UserID"
        ''', [user_ids, year])
        for uid, count in cur.fetchall():
            result[uid]['PapersInYear'] = count

        cur.execute(f'''
            WITH distinct_journal_papers AS (
                SELECT DISTINCT a."UserID", rp."PaperID", {CITES_EXPR} AS cites
                FROM "ResearchPaper" rp
                JOIN "Authors" a ON a."PaperID" = rp."PaperID"
                LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                WHERE a."UserID" = ANY(%s)
                  AND {NOT_RETRACTED_SQL} AND {AFFILIATION_VERIFIED_SQL} AND {JOURNAL_VENUE_SQL}
            )
            SELECT "UserID", COALESCE(SUM(cites), 0)
            FROM distinct_journal_papers
            GROUP BY "UserID"
        ''', [user_ids])
        for uid, cites in cur.fetchall():
            result[uid]['CitationsAllTimeJournal'] = cites
    return result


def fetch_dept_papers_evidence(conn, tenant_id, eligible_user_ids, department_id, year):
    """Every distinct official paper (any year), authored by >=1 eligible
    faculty member, attributed to `department_id` via department_for_paper()
    -- the full population underlying both P-10 and P-11. CountsForP10 /
    CountsForP11 say which KPI each row feeds, using the same year filter
    and the same JOURNAL_VENUE_SQL as compute_department_kpi_counts(), so
    the columns reconcile with summary.csv (see module docstring).
    EligibleAuthors lists only the authors whose own row passes the
    department filter -- a co-author from another department is not named
    here. Authors are de-duplicated by UserID, never by name."""
    if not eligible_user_ids:
        return []
    dept_filter_papers = ' AND department_for_paper(w."DepartmentID", rp."PubYear") = %s' if department_id else ''
    dept_params = [department_id] if department_id else []
    with conn.cursor() as cur:
        cur.execute(f'''
            SELECT rp."PaperID", rp."Title", rp."DOI", rp."PubYear",
                   COALESCE(rp."VenueType", j."VenueType") AS venue,
                   {CITES_EXPR} AS cites,
                   COALESCE(rp."PubYear" = %s, FALSE) AS counts_for_p10,
                   {JOURNAL_VENUE_SQL} AS counts_for_p11,
                   array_agg(DISTINCT ARRAY[
                       u."UserID"::text, u."ScholarDisplayName", u."FirstName", u."LastName", u."Email"
                   ]::text[]) AS eligible_authors
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            JOIN "Users" u ON u."UserID" = a."UserID"
            JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            WHERE a."UserID" = ANY(%s)
              AND rp."TenantID" = %s{dept_filter_papers}
              AND {NOT_RETRACTED_SQL}
              AND {AFFILIATION_VERIFIED_SQL}
            GROUP BY rp."PaperID", j."JournalID"
            ORDER BY rp."PubYear" DESC, rp."PaperID"
        ''', [year, eligible_user_ids, tenant_id] + dept_params)
        return [
            {
                'PaperID': r[0], 'Title': r[1], 'DOI': r[2], 'PubYear': r[3], 'Venue': r[4] or '',
                'Citations': r[5],
                'CountsForP10': 'yes' if r[6] else 'no',
                'CountsForP11': 'yes' if r[7] else 'no',
                'EligibleAuthors': '; '.join(sorted(display_name(*author) for author in r[8])),
            }
            for r in cur.fetchall()
        ]


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------

def build_summary_row(department_id, department_name, roster, unknown_rank, kpi):
    total_faculty = len(roster)
    p09 = round(kpi['published_count'] / total_faculty * 100, 1) if total_faculty else 0
    p10 = round(kpi['pubs_in_year'] / total_faculty, 2) if total_faculty else 0
    p11 = round(kpi['journal_citations_all'] / total_faculty, 2) if total_faculty else 0
    citations_per_paper = (
        round(kpi['journal_citations_all'] / kpi['journal_papers_all'], 2)
        if kpi['journal_papers_all'] else 0
    )
    return {
        'DepartmentID': department_id if department_id is not None else '',
        'DepartmentName': department_name,
        'EligibleFaculty': total_faculty,
        'PublishedFaculty': kpi['published_count'],
        'KPI_P09_PercentPublished': p09,
        'Papers': kpi['pubs_in_year'],
        'KPI_P10_AvgPublicationsPerFaculty': p10,
        'Citations': kpi['journal_citations_all'],
        'KPI_P11_AvgCitationsPerFaculty': p11,
        'CitationsThisYear': kpi['journal_citations_this_year'],
        'PublicationsThisYear': kpi['journal_papers_this_year'],
        'CitationsPerPaper': citations_per_paper,
        'UnknownRankFacultyCount': len(unknown_rank),
        'KPI_PG12_Students': '',
        'KPI_PG12_Note': 'needs student list and enrolment totals',
    }


def build_faculty_evidence_rows(roster, evidence_by_user):
    return [
        {
            'UserID': m['UserID'],
            'Name': m['Name'],
            'AcademicRank': m['AcademicRank'],
            'PapersInYear': evidence_by_user[m['UserID']]['PapersInYear'],
            'CitationsAllTimeJournal': evidence_by_user[m['UserID']]['CitationsAllTimeJournal'],
        }
        for m in roster
    ]


# ---------------------------------------------------------------------------
# Orchestration + output
# ---------------------------------------------------------------------------

def run_report(conn, tenant_id, year, departments):
    """Returns (summary_rows, faculty_evidence_by_dept, paper_evidence_by_dept).
    `departments` is fetch_departments()'s own list; the college total uses
    department_id=None, exactly like _compute_kpis()'s own convention."""
    eligible_user_ids_all = fetch_tenant_wide_eligible_user_ids(conn, tenant_id)

    summary_rows = []
    faculty_evidence_by_dept = {}
    paper_evidence_by_dept = {}

    scopes = [(d['DepartmentID'], d['DepartmentName']) for d in departments]
    scopes.append((None, 'College Total'))

    for department_id, department_name in scopes:
        roster = fetch_dept_roster(conn, tenant_id, department_id)
        unknown_rank = fetch_unknown_rank_faculty(conn, tenant_id, department_id)
        kpi = compute_department_kpi_counts(conn, tenant_id, eligible_user_ids_all, department_id, year)
        summary_rows.append(build_summary_row(department_id, department_name, roster, unknown_rank, kpi))

        if department_id is not None:
            per_user_evidence = fetch_faculty_evidence(conn, [m['UserID'] for m in roster], year)
            faculty_evidence_by_dept[department_id] = build_faculty_evidence_rows(roster, per_user_evidence)
            paper_evidence_by_dept[department_id] = fetch_dept_papers_evidence(
                conn, tenant_id, eligible_user_ids_all, department_id, year)

    return summary_rows, faculty_evidence_by_dept, paper_evidence_by_dept


def write_outputs(summary_rows, faculty_evidence_by_dept, paper_evidence_by_dept, output_dir):
    os.makedirs(output_dir, exist_ok=True)

    summary_path = os.path.join(output_dir, 'summary.csv')
    with open(summary_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        for row in summary_rows:
            writer.writerow(row)
    print(f'summary.csv: {len(summary_rows)} rows -> {summary_path}')

    for department_id, rows in faculty_evidence_by_dept.items():
        path = os.path.join(output_dir, f'evidence_dept_{department_id}_faculty.csv')
        with open(path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=FACULTY_EVIDENCE_FIELDS)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        print(f'evidence_dept_{department_id}_faculty.csv: {len(rows)} rows -> {path}')

    for department_id, rows in paper_evidence_by_dept.items():
        path = os.path.join(output_dir, f'evidence_dept_{department_id}_papers.csv')
        with open(path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=PAPER_EVIDENCE_FIELDS)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        print(f'evidence_dept_{department_id}_papers.csv: {len(rows)} rows -> {path}')


# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to report on.')
    parser.add_argument('--year', type=int, default=datetime.now().year,
                         help='Report year for KPI-P-09/P-10 and the P-11 "this year" supplementary fields.')
    parser.add_argument('--local', action='store_true',
                         help='Confirm running against local Postgres (DATABASE_URL empty).')
    args = parser.parse_args()

    require_explicit_local(args.local)

    conn = db()
    conn.set_session(readonly=True)
    try:
        tenant_id = fetch_tenant_id(conn, args.tenant_slug)
        departments = fetch_departments(conn, tenant_id)
        summary_rows, faculty_evidence_by_dept, paper_evidence_by_dept = run_report(
            conn, tenant_id, args.year, departments)
    finally:
        conn.close()
    print(f'DB connection closed. {len(departments)} department(s) + college total reported for {args.year}.')

    output_dir = os.path.join('reports', f'kpi_{args.year}')
    write_outputs(summary_rows, faculty_evidence_by_dept, paper_evidence_by_dept, output_dir)


if __name__ == '__main__':
    main()
