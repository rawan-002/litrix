"""Read-only: for the OFFICIAL set ("AffiliationVerified" = TRUE AND
"ExcludedReason" IS NULL), what quartile the dashboard views actually
show TODAY for each paper, vs. what Scimago's 2025 SJR data says for
that paper's journal -- 2026-12-12. NO writes anywhere.

"Today" is computed with the EXACT LATERAL rule the real views use
(analytics/stats.py, same shape repeated at lines ~225 and ~278):
    LEFT JOIN LATERAL (SELECT ... FROM "JournalRankings"
        WHERE "JournalID" = rp."JournalID"
        ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1) jr ON TRUE
-- i.e. whichever JournalRankings row for that paper's Journal sorts
first by RankingYear descending (NULLs last), then by Source ascending,
wins. This is deliberately NOT "the most trustworthy ranking" -- see
validate_journal_rankings.py for that -- it is literally what the
dashboard shows a user right now, bug-for-bug.

SJR 2025 lookup per paper tries the Journal's OWN ISSN first
(ISSN_Print, then ISSN_Online), then -- only if neither of those is in
the SJR file -- the paper's own independently-RESOLVED ISSN from the
venue audit v2 (reports/paper_venue_audit_2026-12-11_v2/per_paper.csv's
ResolvedIssnL/ResolvedIssns; DOI-less papers in the official set have
no resolved ISSN at all and fall back to "own ISSN only"). Reuses
validate_journal_rankings.py's discover_sjr_files()/load_sjr_index()/
sjr_lookup() verbatim.

Department attribution replicates analytics/stats.py's own dept_papers
CTE shape exactly: Works_In w JOIN Authors a JOIN ResearchPaper rp,
WHERE w."IsCurrentPosition" = TRUE, department = department_for_paper()
(the existing SQL function -- see analytics/migrations/
20261205b_department_attribution_year_rule.sql). A paper co-authored by
Al-Baha researchers in more than one department is attributed to EACH
of those departments in the per-department summary, same as the real
view's COUNT(DISTINCT PaperID) GROUP BY department_for_paper(...) --
this is not double-counting-by-mistake, it is what the dashboard itself
does.

Outputs (reports/effective_quartile_audit_2026-12-12/):
  per_paper.csv -- one row per official-set paper: PaperID, DOI, Title,
    PubYear, JournalID, JournalName, Departments (semicolon-joined
    names), OfficialQuartile (today, per the LATERAL rule), WinningRankingID/
    WinningSource/WinningRankingYear (which JournalRankings row won),
    Sjr2025Quartile, Sjr2025IssnUsed, Sjr2025IssnField, Differs.
  summary.json -- official-today vs SJR-2025 quartile bucket counts
    (Q1/Q2/Q3/Q4/unranked), overall, by winning Source, and by
    department; the list of papers whose quartile differs, sorted by
    impact (whichever of the two quartiles is more prestigious sorts
    first: Q1 ahead of Q2 ahead of ... ahead of unranked); and
    pub_year_policy (see item 3 below).

Item 3 (publication-year policy, informational only, downloads nothing):
  lists the distinct PubYear values present in the official set, and
  which of those years already have a scimagojr<YEAR>.csv file in the
  repo vs. which would need to be sourced if quartiles were ever
  compared against the SJR data for a paper's OWN publication year
  instead of always 2025.

Usage (run from backend/, DATABASE_URL set to the target DB -- read-only,
never falls back to Django settings):
    DATABASE_URL=... python effective_quartile_audit.py
"""
import argparse
import csv
import json
import os
import sys

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import db, guard_host, require_explicit_local, resolve_host, setup_utf8_stdout  # noqa: E402
from classification.scimago_import import normalize_issn  # noqa: E402
from validate_journal_rankings import discover_sjr_files, load_sjr_index, sjr_lookup  # noqa: E402

DEFAULT_PER_PAPER_RESOLVED = os.path.join(
    'reports', 'paper_venue_audit_2026-12-11_v2', 'per_paper.csv')
DEFAULT_OUT_DIR = os.path.join('reports', 'effective_quartile_audit_2026-12-12')

QUARTILE_RANK = {'Q1': 1, 'Q2': 2, 'Q3': 3, 'Q4': 4, 'unranked': 5, 'other': 6}

PER_PAPER_FIELDS = [
    'PaperID', 'DOI', 'Title', 'PubYear', 'JournalID', 'JournalName', 'Departments',
    'OfficialQuartile', 'WinningRankingID', 'WinningSource', 'WinningRankingYear',
    'Sjr2025Quartile', 'Sjr2025IssnUsed', 'Sjr2025IssnField', 'Differs',
]


def bucket_quartile(q):
    """'-' is SCImago's own literal marker for "no quartile" (see e.g.
    "Journal of Physics: Conference Series", ISSN 17426588, which has
    Quartile='-' in scimagojr2025.csv) -- load_sjr_index() keeps it
    as-is rather than converting it to None, so it must be treated as
    unranked here too, same as a blank/missing value, or every SJR-
    unranked journal falls into a meaningless 'other' bucket instead of
    comparing cleanly against our own 'unranked'."""
    q = (q or '').strip().upper()
    if not q or q == '-':
        return 'unranked'
    return q if q in ('Q1', 'Q2', 'Q3', 'Q4') else 'other'


def load_resolved_issns(path):
    """PaperID (int) -> list of normalized ISSNs from the venue audit
    v2's own network-resolved per-paper data. Missing file / DOI-less
    papers simply get an empty list -- never a new network call here."""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            pid = row.get('PaperID')
            if not pid:
                continue
            issns = []
            for raw in (row.get('ResolvedIssnL') or '').replace(';', ',').split(','):
                n = normalize_issn(raw.strip())
                if n:
                    issns.append(n)
            for raw in (row.get('ResolvedIssns') or '').replace(';', ',').split(','):
                n = normalize_issn(raw.strip())
                if n and n not in issns:
                    issns.append(n)
            if issns:
                out[int(pid)] = issns
    return out


def fetch_official_set(conn):
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        '''
        SELECT rp."PaperID", rp."DOI", rp."Title", rp."PubYear", rp."JournalID",
               j."JournalName", j."ISSN_Print", j."ISSN_Online",
               jr."RankingID", jr."Source", jr."RankingYear", jr."Quartile"
        FROM "ResearchPaper" rp
        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        LEFT JOIN LATERAL (
            SELECT "RankingID", "Source", "RankingYear", "Quartile"
            FROM "JournalRankings"
            WHERE "JournalID" = rp."JournalID"
            ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1
        ) jr ON TRUE
        WHERE rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
        '''
    )
    rows = cur.fetchall()
    cur.close()
    return rows


def fetch_departments_by_paper(conn):
    """PaperID -> set of DepartmentIDs, via the exact same Works_In/
    Authors/department_for_paper() join analytics/stats.py's dept_papers
    CTE uses -- a paper co-authored across departments appears under
    each one, same as the real view."""
    cur = conn.cursor()
    cur.execute(
        '''
        SELECT DISTINCT a."PaperID", department_for_paper(w."DepartmentID", rp."PubYear") AS department_id
        FROM "Works_In" w
        JOIN "Authors" a ON a."UserID" = w."UserID"
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        WHERE w."IsCurrentPosition" = TRUE
          AND rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
        '''
    )
    out = {}
    for paper_id, dept_id in cur.fetchall():
        if dept_id is not None:
            out.setdefault(paper_id, set()).add(dept_id)
    cur.close()
    return out


def fetch_department_names(conn):
    cur = conn.cursor()
    cur.execute('SELECT "DepartmentID", "DepartmentName" FROM "Department"')
    out = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()
    return out


def sjr_2025_for_paper(own_issns, resolved_issns, sjr_indexes_by_year):
    """own ISSN(s) first, then the paper's independently-resolved
    ISSN(s). Returns (quartile_or_None, issn_used_or_None, field_used)."""
    for issn in own_issns:
        norm = normalize_issn(issn) if issn else None
        if not norm:
            continue
        _, entry = sjr_lookup(sjr_indexes_by_year, norm, 2025)
        if entry:
            return entry['quartile'], norm, 'OwnIssn'
    for norm in resolved_issns:
        _, entry = sjr_lookup(sjr_indexes_by_year, norm, 2025)
        if entry:
            return entry['quartile'], norm, 'ResolvedIssn'
    return None, None, ''


def main():
    setup_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--per-paper-resolved', default=DEFAULT_PER_PAPER_RESOLVED)
    ap.add_argument('--out-dir', default=DEFAULT_OUT_DIR)
    ap.add_argument('--local', action='store_true',
                     help='Allow running against local DB_* Postgres when DATABASE_URL is empty')
    args = ap.parse_args()

    require_explicit_local(args.local)

    database_url = os.environ.get('DATABASE_URL')
    if database_url:
        guard_host(resolve_host(database_url))

    try:
        conn = db() if not database_url else psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    sjr_files = discover_sjr_files()
    print(f'SJR files found at repo root: {sorted(sjr_files.values()) or "NONE"}')
    sjr_indexes_by_year = {year: load_sjr_index(path) for year, path in sjr_files.items()}

    resolved_by_paper = load_resolved_issns(args.per_paper_resolved)
    print(f'Resolved ISSNs available for {len(resolved_by_paper)} papers (from {args.per_paper_resolved})')

    rows = fetch_official_set(conn)
    print(f'Official set (AffiliationVerified=TRUE AND ExcludedReason IS NULL): {len(rows)} papers')

    dept_ids_by_paper = fetch_departments_by_paper(conn)
    dept_names = fetch_department_names(conn)
    conn.close()

    per_paper = []
    pub_years_present = set()
    for r in rows:
        own_issns = [r['ISSN_Print'], r['ISSN_Online']]
        resolved_issns = resolved_by_paper.get(r['PaperID'], [])
        sjr_q, sjr_issn, sjr_field = sjr_2025_for_paper(own_issns, resolved_issns, sjr_indexes_by_year)

        official_bucket = bucket_quartile(r['Quartile'])
        sjr_bucket = bucket_quartile(sjr_q)
        dept_names_for_paper = sorted(
            dept_names.get(did, f'#{did}') for did in dept_ids_by_paper.get(r['PaperID'], set())
        )
        pub_years_present.add(r['PubYear'])

        per_paper.append({
            'PaperID': r['PaperID'], 'DOI': r['DOI'] or '', 'Title': r['Title'] or '',
            'PubYear': r['PubYear'] if r['PubYear'] is not None else '',
            'JournalID': r['JournalID'] if r['JournalID'] is not None else '',
            'JournalName': r['JournalName'] or '',
            'Departments': '; '.join(dept_names_for_paper),
            'OfficialQuartile': official_bucket,
            'WinningRankingID': r['RankingID'] if r['RankingID'] is not None else '',
            'WinningSource': r['Source'] or '',
            'WinningRankingYear': r['RankingYear'] if r['RankingYear'] is not None else '',
            'Sjr2025Quartile': sjr_bucket,
            'Sjr2025IssnUsed': sjr_issn or '',
            'Sjr2025IssnField': sjr_field,
            'Differs': official_bucket != sjr_bucket,
        })

    os.makedirs(args.out_dir, exist_ok=True)
    per_paper_path = os.path.join(args.out_dir, 'per_paper.csv')
    with open(per_paper_path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=PER_PAPER_FIELDS)
        w.writeheader()
        w.writerows(per_paper)

    def empty_buckets():
        return {k: 0 for k in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked', 'other')}

    overall_official, overall_sjr = empty_buckets(), empty_buckets()
    by_source = {}
    by_department = {}
    differs_list = []

    for row in per_paper:
        overall_official[row['OfficialQuartile']] += 1
        overall_sjr[row['Sjr2025Quartile']] += 1

        source_key = row['WinningSource'] or 'NONE'
        by_source.setdefault(source_key, {
            'official': empty_buckets(), 'sjr2025': empty_buckets(), 'differs': 0,
        })
        by_source[source_key]['official'][row['OfficialQuartile']] += 1
        by_source[source_key]['sjr2025'][row['Sjr2025Quartile']] += 1
        if row['Differs']:
            by_source[source_key]['differs'] += 1

        dept_list = [d for d in row['Departments'].split('; ') if d]
        for dept in dept_list:
            by_department.setdefault(dept, {
                'official': empty_buckets(), 'sjr2025': empty_buckets(), 'differs': 0,
            })
            by_department[dept]['official'][row['OfficialQuartile']] += 1
            by_department[dept]['sjr2025'][row['Sjr2025Quartile']] += 1
            if row['Differs']:
                by_department[dept]['differs'] += 1

        if row['Differs']:
            differs_list.append(row)

    differs_list.sort(key=lambda row: (
        min(QUARTILE_RANK[row['OfficialQuartile']], QUARTILE_RANK[row['Sjr2025Quartile']]),
        row['PaperID'],
    ))

    pub_years_sorted = sorted(y for y in pub_years_present if y is not None)
    pub_year_policy = {
        'years_present_in_official_set': pub_years_sorted,
        'years_with_sjr_file_in_repo': sorted(y for y in pub_years_sorted if y in sjr_files),
        'years_missing_sjr_file': sorted(y for y in pub_years_sorted if y not in sjr_files),
    }

    summary = {
        'papers_in_official_set': len(per_paper),
        'overall': {'official_today': overall_official, 'sjr_2025': overall_sjr},
        'by_winning_source': by_source,
        'by_department': by_department,
        'papers_where_quartile_differs': differs_list,
        'pub_year_policy': pub_year_policy,
    }
    summary_path = os.path.join(args.out_dir, 'summary.json')
    with open(summary_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'\n{per_paper_path}: {len(per_paper)} rows')
    print(f'{summary_path}')
    print(f'Official today buckets: {overall_official}')
    print(f'SJR 2025 buckets:       {overall_sjr}')
    print(f'Papers where quartile differs: {len(differs_list)}')
    print(f'PubYears present in official set: {pub_years_sorted}')
    print(f'PubYears with no scimagojr<YEAR>.csv file: {pub_year_policy["years_missing_sjr_file"]}')


if __name__ == '__main__':
    main()
