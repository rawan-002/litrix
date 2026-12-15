"""Read-only audit (2026-12-15): "Journals" rows that carry a real ISSN
(IssnL and/or ISSN_Print and/or ISSN_Online) but have ZERO Source='SCImago'
"JournalRankings" rows -- these journals look ranked-capable (they have an
ISSN on file) but paper_quartile() (migrations/20261212_paper_quartile_
function.sql) can never return anything but NULL for them, because that
function only ever reads a Source='SCImago' row.

Companion to audit_unranked_no_issn.py, which looks at papers whose linked
journal has NO ISSN at all; this script looks at the opposite gap -- a
journal that DOES have an ISSN yet is still unranked. This is exactly the
failure mode apply_paper_relink.py's 2026-12-15 fix addressed for NEW
journals it creates (see that file's resolve_target_journal() docstring):
before the fix, a hyphenated TargetIssnL, or an IssnL that simply isn't one
of the ISSNs the SJR files list for that series, left a brand-new Journals
row with an ISSN on file and zero rankings. This audit finds every row in
that state -- however it got there (apply_paper_relink.py's past runs,
manual journal creation, any other script) -- so a human can backfill them
by hand, same as the 4 production journals (1683, 7, 2546, 1832) noted in
that fix.

NO WRITES anywhere. This is a worklist, not an apply tool.

Population: every "Journals" row where extract_journal_issns() (the one
shared ISSN extractor across IssnL/ISSN_Print/ISSN_Online -- same helper
import_scimago_rankings.py/audit_paper_venue_links.py/
validate_journal_rankings.py/apply_journal_issnl_fill.py all already use)
returns at least one normalized ISSN, AND the row has zero "JournalRankings"
rows with Source='SCImago' (other-Source rows, e.g. 'Scopus', don't count --
paper_quartile() never reads them).

For each such journal: every one of its normalized ISSNs is matched against
EVERY scimagojr<year>.csv (2006-2025, reusing audit_unranked_no_issn.py's
load_sjr_year_index() per year -- local CSV only, no DB, no network).
Records the first matching SJR title found (any quartile) and every
(year, quartile) hit whose quartile is Q1-Q4.

Output (reports/missing_sjr_rankings_audit_<date>/journals.csv):
    JournalID, JournalName, Issns, SJRTitle, YearsWithQuartile,
    OfficialPaperCount
(YearsWithQuartile is "<year>:<quartile>; ..." for every Q1-Q4 year found.
OfficialPaperCount is AffiliationVerified=TRUE AND ExcludedReason IS NULL
papers currently on that journal -- the number of papers a backfill would
actually affect.)
summary.json: population_total, journals_with_sjr_match,
journals_with_no_sjr_match, official_papers_total,
official_papers_with_recoverable_quartile (only journals with a Q1-Q4 hit).

Usage (run from backend/):
    python audit_missing_sjr_rankings.py [--local]
--local is required whenever DATABASE_URL is empty (litrix_db.
require_explicit_local()). A non-local DATABASE_URL (production) is
refused unless LITRIX_ALLOW_PROD=1 is set in the environment
(litrix_db.guard_host()) -- this script never sets that itself.
"""
import argparse
import csv
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
from classification.scimago_import import extract_journal_issns  # noqa: E402
from import_scimago_rankings import discover_sjr_files  # noqa: E402
from audit_unranked_no_issn import load_sjr_year_index, QUARTILES  # noqa: E402

setup_utf8_stdout()

JOURNAL_FIELDS = [
    'JournalID', 'JournalName', 'Issns', 'SJRTitle', 'YearsWithQuartile',
    'OfficialPaperCount',
]


# ---------------------------------------------------------------------------
# DB reads (read-only)
# ---------------------------------------------------------------------------

def fetch_journals_missing_sjr_rankings(conn):
    """Every "Journals" row with at least one of IssnL/ISSN_Print/
    ISSN_Online non-blank AND zero Source='SCImago' "JournalRankings" rows."""
    sql = '''
        SELECT j."JournalID", j."JournalName", j."IssnL", j."ISSN_Print", j."ISSN_Online"
        FROM "Journals" j
        WHERE (
            COALESCE(TRIM(j."IssnL"), '') <> ''
            OR COALESCE(TRIM(j."ISSN_Print"), '') <> ''
            OR COALESCE(TRIM(j."ISSN_Online"), '') <> ''
        )
        AND NOT EXISTS (
            SELECT 1 FROM "JournalRankings" jr
            WHERE jr."JournalID" = j."JournalID" AND jr."Source" = 'SCImago'
        )
        ORDER BY j."JournalID"
    '''
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def fetch_official_paper_counts(conn, journal_ids):
    """{JournalID: count} of AffiliationVerified=TRUE, non-excluded papers
    -- 0 for a journal_id with no such rows (never missing from the dict)."""
    counts = {jid: 0 for jid in journal_ids}
    if not journal_ids:
        return counts
    sql = '''
        SELECT "JournalID", COUNT(*)
        FROM "ResearchPaper"
        WHERE "JournalID" = ANY(%s) AND "AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL
        GROUP BY "JournalID"
    '''
    with conn.cursor() as cur:
        cur.execute(sql, (list(journal_ids),))
        for jid, count in cur.fetchall():
            counts[jid] = count
    return counts


# ---------------------------------------------------------------------------
# Pure -- local SCImago CSVs only, no DB, no network.
# ---------------------------------------------------------------------------

def find_sjr_hits(journal_row, years=None):
    """(title, {year: quartile}) for one Journals row (a dict with some or
    all of IssnL/ISSN_Print/ISSN_Online). `title` is the first SJR title
    found for any of the row's normalized ISSNs, in ascending-year order,
    regardless of quartile; the {year: quartile} dict keeps only the years
    whose match has a real Q1-Q4 quartile. `years` defaults to every
    scimagojr<year>.csv year discovered at the repo root; a test can pass a
    smaller set."""
    issns = extract_journal_issns(journal_row)
    if not issns:
        return None, {}
    if years is None:
        years = discover_sjr_files().keys()
    title = None
    years_with_quartile = {}
    for year in sorted(years):
        index = load_sjr_year_index(year)
        for issn in issns:
            entry = index.get(issn)
            if entry is None:
                continue
            if title is None and entry.get('title'):
                title = entry['title']
            if entry.get('quartile') in QUARTILES:
                years_with_quartile[year] = entry['quartile']
            break
    return title, years_with_quartile


def build_journal_row(journal, official_paper_count):
    """Pure. `journal` is one row from fetch_journals_missing_sjr_rankings()."""
    issns = extract_journal_issns(journal)
    title, years_with_quartile = find_sjr_hits(journal)
    return {
        'JournalID': journal['JournalID'],
        'JournalName': journal['JournalName'],
        'Issns': '; '.join(issns),
        'SJRTitle': title or '',
        'YearsWithQuartile': '; '.join(f'{y}:{q}' for y, q in sorted(years_with_quartile.items())),
        'OfficialPaperCount': official_paper_count,
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def run_audit(journals, paper_counts):
    return [build_journal_row(j, paper_counts.get(j['JournalID'], 0)) for j in journals]


def write_outputs(rows, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    journals_path = os.path.join(output_dir, 'journals.csv')
    with open(journals_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    with_match = sum(1 for r in rows if r['YearsWithQuartile'])
    summary = {
        'population_total': len(rows),
        'journals_with_sjr_match': with_match,
        'journals_with_no_sjr_match': len(rows) - with_match,
        'official_papers_total': sum(r['OfficialPaperCount'] for r in rows),
        'official_papers_with_recoverable_quartile': sum(
            r['OfficialPaperCount'] for r in rows if r['YearsWithQuartile']
        ),
    }
    summary_path = os.path.join(output_dir, 'summary.json')
    with open(summary_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'journals.csv: {len(rows)} rows -> {journals_path}')
    print(f'summary.json: {json.dumps(summary, indent=2, ensure_ascii=False, default=str)}')
    return summary


# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--local', action='store_true',
                         help='Confirm running against local Postgres (DATABASE_URL empty).')
    args = parser.parse_args()

    require_explicit_local(args.local)

    conn = db()
    conn.set_session(readonly=True)
    try:
        journals = fetch_journals_missing_sjr_rankings(conn)
        paper_counts = fetch_official_paper_counts(conn, [j['JournalID'] for j in journals])
    finally:
        conn.close()
    print(f'DB connection closed. Journals with an ISSN but zero SCImago rankings: {len(journals)}')

    rows = run_audit(journals, paper_counts)

    output_dir = os.path.join('reports', f'missing_sjr_rankings_audit_{date.today().isoformat()}')
    write_outputs(rows, output_dir)


if __name__ == '__main__':
    main()
