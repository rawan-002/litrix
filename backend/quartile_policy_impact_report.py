"""Read-only, no writes: for the official set ("AffiliationVerified" =
TRUE AND "ExcludedReason" IS NULL), what quartile the dashboard shows
TODAY (the existing LATERAL JournalRankings rule) vs. what the new
2026-12-12 rankings policy's paper_quartile(JournalID, PubYear) would
return for every paper -- before item 3 (replacing the LATERAL rule with
paper_quartile() everywhere) switches anything over.

"Today" uses the exact same LATERAL rule as effective_quartile_audit.py
(analytics/stats.py's own shape):
    LEFT JOIN LATERAL (SELECT ... FROM "JournalRankings"
        WHERE "JournalID" = rp."JournalID"
        ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1) jr ON TRUE

"Under the new policy" simulates paper_quartile() exactly (see
migrations/20261212_paper_quartile_function.sql): the journal's OWN
ISSN(s) only -- classification.scimago_import.extract_journal_issns()
across ISSN_Print/ISSN_Online/IssnL (if that column exists), the SAME
shared extractor validate_journal_rankings.py, import_scimago_rankings.py
and apply_journal_issnl_fill.py use, so a raw value with a baked-in
"ISSN-" label (e.g. "ISSN-22414487", confirmed on real Journals rows) or
more than one ISSN in one column is handled identically everywhere --
NEVER the paper's own independently-resolved ISSN, since the import tool
(import_scimago_rankings.py) matches Journals rows by their own ISSN, not
per-paper -- looked up in the SJR file for the paper's PubYear clamped to
[2006, 2025], EXACT year only, no falling back to a different year if
that journal/year combination isn't in the SJR file (this is the one
place this script deliberately does NOT reuse validate_journal_rankings.
sjr_lookup(), which tries other years -- that fallback is correct for
"how trustworthy is this existing row" but wrong for "what will
paper_quartile() actually return").

This does not require import_scimago_rankings.py to have actually been
run anywhere -- it looks the SJR files up directly, simulating the state
"as if" the import had completed.

Department attribution and "Differs" sort order match
effective_quartile_audit.py exactly (reused, not reimplemented).

Outputs (reports/quartile_policy_impact_2026-12-12/):
  per_paper.csv -- PaperID, DOI, Title, PubYear, JournalID, JournalName,
    Departments, OfficialQuartile (today), WinningRankingID/Source/Year,
    NewPolicyQuartile, NewPolicyIssnUsed, NewPolicyRankingYearUsed, Differs.
  summary.json -- today-vs-new-policy bucket counts (overall, by winning
    Source, by department) and the list of changed papers sorted by
    impact (Q1 first).

Usage (run from backend/, DATABASE_URL set to the target DB -- read-only,
never falls back to Django settings):
    DATABASE_URL=... python quartile_policy_impact_report.py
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
from classification.scimago_import import extract_journal_issns, normalize_issn  # noqa: E402
from validate_journal_rankings import discover_sjr_files, load_sjr_index  # noqa: E402
from effective_quartile_audit import (  # noqa: E402
    bucket_quartile, fetch_departments_by_paper, fetch_department_names, QUARTILE_RANK,
)
from apply_journal_issnl_fill import (  # noqa: E402
    compute_fill_proposals, DEFAULT_PER_PAPER_AUDIT, load_per_paper_audit,
)

DEFAULT_OUT_DIR = os.path.join('reports', 'quartile_policy_impact_2026-12-12')

PER_PAPER_FIELDS = [
    'PaperID', 'DOI', 'Title', 'PubYear', 'JournalID', 'JournalName', 'Departments',
    'OfficialQuartile', 'WinningRankingID', 'WinningSource', 'WinningRankingYear',
    'NewPolicyQuartile', 'NewPolicyIssnUsed', 'NewPolicyRankingYearUsed', 'Differs',
]


def has_issnl_column(conn):
    cur = conn.cursor()
    cur.execute('''SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'Journals' AND column_name = 'IssnL' ''')
    found = cur.fetchone() is not None
    cur.close()
    return found


def fetch_official_set(conn, issnl_col):
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        f'''
        SELECT rp."PaperID", rp."DOI", rp."Title", rp."PubYear", rp."JournalID",
               j."JournalName", j."ISSN_Print", j."ISSN_Online"{', j."IssnL"' if issnl_col else ''},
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


def clamp_year(pub_year):
    if pub_year is None:
        return None
    return min(max(pub_year, 2006), 2025)


def new_policy_quartile(own_issns, pub_year, sjr_indexes_by_year):
    """Exact paper_quartile() simulation: journal's own ISSN(s) only,
    EXACT clamped year only, no cross-year fallback. Returns
    (quartile_or_None, issn_used_or_None, ranking_year_used_or_None)."""
    year = clamp_year(pub_year)
    if year is None:
        return None, None, None
    index = sjr_indexes_by_year.get(year, {})
    for issn in own_issns:
        norm = normalize_issn(issn) if issn else None
        if not norm:
            continue
        entry = index.get(norm)
        if entry:
            return entry['quartile'], norm, year
    return None, None, year


def main():
    setup_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out-dir', default=DEFAULT_OUT_DIR)
    ap.add_argument('--simulate-issn-fill', action='store_true',
                     help="Compute apply_journal_issnl_fill.py's proposed Journals.IssnL "
                          'fills in memory (its own prepare logic, read-only) and apply them '
                          'to this report before writing output -- nothing is written to the DB.')
    ap.add_argument('--per-paper-audit', default=DEFAULT_PER_PAPER_AUDIT,
                     help='Venue audit v2 per_paper.csv -- only consulted with --simulate-issn-fill.')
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
    print(f'SJR files found at repo root: {sorted(sjr_files.keys()) or "NONE"}')
    sjr_indexes_by_year = {year: load_sjr_index(path) for year, path in sjr_files.items()}

    issnl_col = has_issnl_column(conn)
    print(f'Journals table has IssnL column: {issnl_col}')

    issnl_fill_proposals = {}
    if args.simulate_issn_fill:
        per_paper_audit = load_per_paper_audit(args.per_paper_audit)
        issnl_fill_proposals, issnl_fill_skipped = compute_fill_proposals(
            conn, per_paper_audit, sjr_indexes_by_year, issnl_col=issnl_col)
        print(f'--simulate-issn-fill: {len(issnl_fill_proposals)} Journals row(s) would get a '
              f'proposed IssnL ({len(issnl_fill_skipped)} skipped) -- applied in memory only, '
              f'nothing written to the DB')

    rows = fetch_official_set(conn, issnl_col)
    print(f'Official set (AffiliationVerified=TRUE AND ExcludedReason IS NULL): {len(rows)} papers')

    dept_ids_by_paper = fetch_departments_by_paper(conn)
    dept_names = fetch_department_names(conn)
    conn.close()

    per_paper = []
    for r in rows:
        own_issns = extract_journal_issns(r)
        if r['JournalID'] in issnl_fill_proposals:
            own_issns.append(issnl_fill_proposals[r['JournalID']]['ProposedIssnL'])
        new_q, new_issn, new_year = new_policy_quartile(own_issns, r['PubYear'], sjr_indexes_by_year)

        official_bucket = bucket_quartile(r['Quartile'])
        new_bucket = bucket_quartile(new_q)
        dept_names_for_paper = sorted(
            dept_names.get(did, f'#{did}') for did in dept_ids_by_paper.get(r['PaperID'], set())
        )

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
            'NewPolicyQuartile': new_bucket,
            'NewPolicyIssnUsed': new_issn or '',
            'NewPolicyRankingYearUsed': new_year if new_year is not None else '',
            'Differs': official_bucket != new_bucket,
        })

    os.makedirs(args.out_dir, exist_ok=True)
    per_paper_path = os.path.join(args.out_dir, 'per_paper.csv')
    with open(per_paper_path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=PER_PAPER_FIELDS)
        w.writeheader()
        w.writerows(per_paper)

    def empty_buckets():
        return {k: 0 for k in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked', 'other')}

    overall_official, overall_new = empty_buckets(), empty_buckets()
    by_source, by_department = {}, {}
    differs_list = []

    for row in per_paper:
        overall_official[row['OfficialQuartile']] += 1
        overall_new[row['NewPolicyQuartile']] += 1

        source_key = row['WinningSource'] or 'NONE'
        by_source.setdefault(source_key, {
            'official': empty_buckets(), 'new_policy': empty_buckets(), 'differs': 0,
        })
        by_source[source_key]['official'][row['OfficialQuartile']] += 1
        by_source[source_key]['new_policy'][row['NewPolicyQuartile']] += 1
        if row['Differs']:
            by_source[source_key]['differs'] += 1

        for dept in [d for d in row['Departments'].split('; ') if d]:
            by_department.setdefault(dept, {
                'official': empty_buckets(), 'new_policy': empty_buckets(), 'differs': 0,
            })
            by_department[dept]['official'][row['OfficialQuartile']] += 1
            by_department[dept]['new_policy'][row['NewPolicyQuartile']] += 1
            if row['Differs']:
                by_department[dept]['differs'] += 1

        if row['Differs']:
            differs_list.append(row)

    differs_list.sort(key=lambda row: (
        min(QUARTILE_RANK[row['OfficialQuartile']], QUARTILE_RANK[row['NewPolicyQuartile']]),
        row['PaperID'],
    ))

    summary = {
        'papers_in_official_set': len(per_paper),
        'simulate_issn_fill': bool(args.simulate_issn_fill),
        'issnl_fill_proposals_applied': len(issnl_fill_proposals) if args.simulate_issn_fill else None,
        'overall': {'official_today': overall_official, 'new_policy': overall_new},
        'by_winning_source': by_source,
        'by_department': by_department,
        'papers_where_quartile_differs': differs_list,
    }
    summary_path = os.path.join(args.out_dir, 'summary.json')
    with open(summary_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'\n{per_paper_path}: {len(per_paper)} rows')
    print(f'{summary_path}')
    print(f'Official today buckets: {overall_official}')
    print(f'New policy buckets:     {overall_new}')
    print(f'Papers where quartile differs: {len(differs_list)}')


if __name__ == '__main__':
    main()
