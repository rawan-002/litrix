"""Compare "PubYear" of the official papers with the year of the issue (read-only).

College rule since 2026-12-27: "PubYear" is the year of the journal issue or
proceedings volume. crossref_dates.issue_year_of() decides it: the print date, then
the issue's print date, then the issue's online date. This tool never writes to the
database. Official: "AffiliationVerified" is TRUE and the paper is not excluded.

Files, in reports/:
  issue_year_audit_<UTC>.csv   papers that need a look. Result is one of
      year_differs     PubYear is not the issue year (an empty PubYear too)
      check            the same, but the Crossref date is not trusted: it is more than
                       2 years away, or earlier and only the online date of the issue
                       says so (crossref_dates.doubtful()). Not in the SQL file
      no_issue_date    Crossref has no print or issue date for the DOI
      no_doi           nothing to look up
      not_answered     Crossref did not answer; run again
  issue_year_audit_<UTC>.sql   the year_differs papers as one UPDATE, for a person
      to review and run. A paper whose year changed since the audit is skipped.
      Written only when there is something to change, without the check papers.

Left out: papers corrected on 2026-12-27 (VerificationDetails key year_fix_20261227)
and PaperID 4639 (Web of Science says 2014 for a 2018 conference).

Usage (run from backend/):
    python tools/issue_year_audit.py --tenant-slug <slug> [--since-paper-id N]
        [--refresh] [--local]
--since-paper-id N: only papers with a PaperID above N. --refresh asks Crossref
again instead of using the cache. --local is required whenever DATABASE_URL is empty.
A non-local DATABASE_URL is refused unless LITRIX_ALLOW_PROD=1 is set
(litrix_db.guard_host()); this script never sets that.
"""
import argparse
import csv
import os
import sys
from collections import Counter
from datetime import datetime, timezone

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from crossref_dates import IssueDates, doubtful  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from kpi_report import fetch_tenant_id  # noqa: E402
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402

setup_utf8_stdout()

SKIPPED_KEY, SKIPPED_PAPERS = 'year_fix_20261227', [4639]
RESULTS = ('year_differs', 'check', 'no_issue_date', 'no_doi', 'not_answered')
FIELDS = ['Result', 'PaperID', 'Title', 'DOI', 'PubYear', 'IssueYear', 'Difference']


def fetch_papers(cur, tenant_id, since_paper_id):
    cur.execute('''
        SELECT "PaperID", "Title", "DOI", "PubYear" FROM "ResearchPaper"
        WHERE "TenantID" = %s AND "AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL
          AND "PaperID" > %s AND "PaperID" <> ALL(%s)
          AND NOT jsonb_exists(COALESCE("VerificationDetails", '{}'::jsonb), %s)
        ORDER BY "PaperID"
    ''', (tenant_id, since_paper_id, SKIPPED_PAPERS, SKIPPED_KEY))
    return cur.fetchall()


def compare(papers, dates):
    """(rows for the CSV, how many papers already have the issue year)."""
    rows, agree = [], 0
    for paper_id, title, raw_doi, year in papers:
        doi, issue_year = normalize_doi(raw_doi), None
        if not doi:
            result = 'no_doi'
        else:
            answered, issue_year = dates.year(doi)
            result = ('not_answered' if not answered else 'no_issue_date' if not issue_year
                      else None if issue_year == year
                      else 'check' if doubtful(dates.found[doi], year) else 'year_differs')
        if not result:
            agree += 1
            continue
        rows.append({'Result': result, 'PaperID': paper_id, 'Title': title, 'DOI': raw_doi, 'PubYear': year,
                     'IssueYear': issue_year,
                     'Difference': issue_year - year if issue_year and year else None})
    return sorted(rows, key=lambda r: (RESULTS.index(r['Result']), r['PaperID'])), agree


def fix_sql(rows, tenant_id, today):
    """The year_differs rows as SQL, or None."""
    rows = [r for r in rows if r['Result'] == 'year_differs']
    if not rows:
        return None
    lines = []
    for i, r in enumerate(rows):
        old = 'NULL' if r['PubYear'] is None else int(r['PubYear'])
        lines.append(f"  ({r['PaperID']}, {old}, {r['IssueYear']}, 'crossref issue date'){';' if i == len(rows) - 1 else ','}")
    values = '\n'.join(lines)
    return f'''-- {today:%Y-%m-%d}: publication year = year of the issue (or proceedings volume), not the online year.
-- Made by tools/issue_year_audit.py. Nothing was changed yet: review the list, then run this file.
-- Source: the Crossref print or issue date. A paper whose year was changed since the audit is skipped.
BEGIN;
CREATE TEMP TABLE fix_year (pid int PRIMARY KEY, old_year int, new_year int, src text) ON COMMIT DROP;
INSERT INTO fix_year VALUES
{values}
UPDATE "ResearchPaper" p SET "PubYear" = f.new_year,
       "VerificationDetails" = COALESCE(p."VerificationDetails", '{{}}'::jsonb)
         || jsonb_build_object('year_fix_{today:%Y%m%d}', jsonb_build_object('old', f.old_year, 'new', f.new_year, 'source', f.src, 'rule', 'issue year'))
FROM fix_year f
WHERE p."PaperID" = f.pid AND p."TenantID" = {int(tenant_id)} AND p."PubYear" IS NOT DISTINCT FROM f.old_year;
COMMIT;
'''


def main(argv=None, dates=None, output_dir='reports'):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--tenant-slug', required=True)
    ap.add_argument('--since-paper-id', type=int, default=0, metavar='N')
    ap.add_argument('--refresh', action='store_true')
    ap.add_argument('--local', action='store_true')
    args = ap.parse_args(argv)
    require_explicit_local(args.local)

    conn = db()
    try:
        conn.set_session(readonly=True)
        tenant_id = fetch_tenant_id(conn, args.tenant_slug)
        with conn.cursor() as cur:
            papers = fetch_papers(cur, tenant_id, args.since_paper_id)
    finally:
        conn.close()                    # nothing stays open during the lookups

    dates = dates or IssueDates(refresh=args.refresh)
    dates.load(sorted({d for d in (normalize_doi(p[2]) for p in papers) if d}))
    rows, agree = compare(papers, dates)

    now = datetime.now(timezone.utc)
    base = os.path.join(output_dir, f'issue_year_audit_{now:%Y-%m-%dT%H%M%S%fZ}')
    os.makedirs(output_dir, exist_ok=True)
    with open(base + '.csv', 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, FIELDS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)
    sql = fix_sql(rows, tenant_id, now)
    if sql:
        with open(base + '.sql', 'w', encoding='utf-8', newline='\n') as f:
            f.write(sql)

    counts = Counter(r['Result'] for r in rows)
    print(f'Official papers checked: {len(papers)}\n  same year: {agree}')
    for result in RESULTS:
        print(f'  {result}: {counts[result]}')
    print(f'CSV: {base}.csv\nSQL: {base + ".sql" if sql else "not written, nothing to change"}')
    return rows


if __name__ == '__main__':
    main()
