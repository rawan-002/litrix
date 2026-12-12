"""Apply the human-approved non-paper-record exclusion (2026-12-09).

Reads a CSV of (PaperID, ExcludedReason) -- the exact output of a human
review of reports/non_paper_scholar_records_audit_2026-12-09.sql's
candidates (see reports/non_paper_scholar_records_review_decisions_
2026-12-09.md for the review notes and
reports/non_paper_scholar_records_approved_exclusions_2026-12-09.csv for
the approved list itself) -- and sets "ResearchPaper"."ExcludedReason"/
"ExcludedAt" for exactly those rows. Rows are NEVER deleted.

"ExcludedReason" is a free-text VARCHAR(60) column -- there is no
allowlist, in this script or at the DB level, restricting which reason
strings are valid. 'erratum' (non-paper) and 'preprint' (2026-12-09,
reports/preprint_records_audit_2026-12-09.sql's human-reviewed CSV) are
both just ordinary values this script writes verbatim from the CSV, same
as every other reason already in use ('committee_or_editorial',
'garbled_record', 'proceedings_volume', ...).

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together
    (CLAUDE.md's "destructive scripts require --confirm" rule).
  - Idempotent: a row already excluded (ExcludedReason IS NOT NULL) is
    skipped, not re-stamped -- safe to re-run the same CSV.
  - Deliberately does NOT skip "AffiliationVerified = TRUE" rows (unlike
    apply_wrong_doi_fix.py's manual-review protection) -- the approved
    CSV IS the human review that protection would otherwise defer to;
    5 of the 34 rows in the 2026-12-09 CSV are AffiliationVerified=TRUE
    on purpose (see the review-decisions note).
  - One transaction PER ROW: a failure on one PaperID never aborts the
    rest of the batch.
  - Every row's outcome (excluded / would_exclude / skipped + reason /
    error) is appended to a JSONL log under reports/, whether or not
    --apply was passed.

--revert clears ExcludedReason/ExcludedAt for every currently-excluded
row (optionally restricted to --paper-id), with no snapshot to restore
beyond NULL -- both columns are set, never anything else, so there is
nothing else to remember per row.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_non_paper_exclusion_fix.py reports/non_paper_scholar_records_approved_exclusions_2026-12-09.csv
    python apply_non_paper_exclusion_fix.py reports/non_paper_scholar_records_approved_exclusions_2026-12-09.csv --apply --confirm
    python apply_non_paper_exclusion_fix.py --revert --apply --confirm
    python apply_non_paper_exclusion_fix.py --revert --apply --confirm --paper-id 101 --paper-id 102
"""
import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402

setup_utf8_stdout()


def _unique_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f'{base}_{n}{ext}'):
        n += 1
    return f'{base}_{n}{ext}'


def _log_path(mode):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    return _unique_path(os.path.join('reports', f'apply_non_paper_exclusion_fix_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def apply_fix(conn, csv_path, do_write, log_fh):
    counts = {'considered': 0, 'excluded': 0, 'would_exclude': 0,
              'skipped_already_excluded': 0, 'skipped_not_found': 0, 'errors': 0}
    with open(csv_path, encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            counts['considered'] += 1
            paper_id = int(row['PaperID'])
            reason = row['ExcludedReason'].strip()

            cur = conn.cursor()
            try:
                cur.execute(
                    'SELECT "Title", "ExcludedReason" FROM "ResearchPaper" '
                    'WHERE "PaperID" = %s FOR UPDATE',
                    (paper_id,),
                )
                row_now = cur.fetchone()
                if row_now is None:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='paper_not_found')
                    counts['skipped_not_found'] += 1
                    conn.rollback()
                    continue
                title, current_reason = row_now

                if current_reason is not None:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='already_excluded', currentExcludedReason=current_reason)
                    counts['skipped_already_excluded'] += 1
                    conn.rollback()
                    continue

                if not do_write:
                    _write_log(log_fh, paperId=paper_id, action='would_exclude',
                               title=title, excludedReason=reason)
                    counts['would_exclude'] += 1
                    conn.rollback()
                    continue

                cur.execute(
                    'UPDATE "ResearchPaper" SET "ExcludedReason" = %s, "ExcludedAt" = now() '
                    'WHERE "PaperID" = %s',
                    (reason, paper_id),
                )
                conn.commit()
                _write_log(log_fh, paperId=paper_id, action='excluded',
                           title=title, excludedReason=reason)
                counts['excluded'] += 1
            except Exception as e:
                conn.rollback()
                _write_log(log_fh, paperId=paper_id, action='error', error=str(e))
                counts['errors'] += 1
            finally:
                cur.close()
    return counts


def revert_fix(conn, do_write, paper_ids, log_fh):
    counts = {'considered': 0, 'reverted': 0, 'would_revert': 0, 'errors': 0}
    sel = conn.cursor()
    sql = 'SELECT "PaperID", "ExcludedReason" FROM "ResearchPaper" WHERE "ExcludedReason" IS NOT NULL'
    params = []
    if paper_ids:
        sql += ' AND "PaperID" = ANY(%s)'
        params.append(paper_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    for paper_id, prior_reason in targets:
        counts['considered'] += 1
        cur = conn.cursor()
        try:
            if not do_write:
                _write_log(log_fh, paperId=paper_id, action='would_revert',
                            priorExcludedReason=prior_reason)
                counts['would_revert'] += 1
                continue

            cur.execute(
                'UPDATE "ResearchPaper" SET "ExcludedReason" = NULL, "ExcludedAt" = NULL '
                'WHERE "PaperID" = %s',
                (paper_id,),
            )
            conn.commit()
            _write_log(log_fh, paperId=paper_id, action='reverted',
                       priorExcludedReason=prior_reason)
            counts['reverted'] += 1
        except Exception as e:
            conn.rollback()
            _write_log(log_fh, paperId=paper_id, action='error', error=str(e))
            counts['errors'] += 1
        finally:
            cur.close()
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='(PaperID, ExcludedReason) CSV (required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', action='store_true',
                     help='Clear ExcludedReason/ExcludedAt instead of reading a CSV.')
    ap.add_argument('--paper-id', dest='paper_id', type=int, action='append', default=None,
                     help='Restrict --revert to these PaperIDs (repeatable). Ignored otherwise.')
    ap.add_argument('--local', action='store_true',
                     help='Allow running against local DB_* Postgres when DATABASE_URL is empty')
    args = ap.parse_args()

    require_explicit_local(args.local)

    if not args.revert and not args.csv_file:
        print('ERROR: a CSV file is required unless --revert is given.')
        sys.exit(1)
    if args.apply and not args.confirm:
        print('ERROR: --apply requires --confirm too (destructive-operation guard).')
        sys.exit(1)
    do_write = args.apply and args.confirm

    print(f"Mode: {'REVERT' if args.revert else 'APPLY'} -- {'WRITE' if do_write else 'DRY RUN'}")

    conn = db()
    mode_name = ('revert' if args.revert else 'apply') + ('_write' if do_write else '_dryrun')
    log_path = _log_path(mode_name)
    try:
        with open(log_path, 'w', encoding='utf-8') as log_fh:
            if args.revert:
                counts = revert_fix(conn, do_write, args.paper_id, log_fh)
            else:
                counts = apply_fix(conn, args.csv_file, do_write, log_fh)
    finally:
        conn.close()

    print(f'\nLog written: {log_path}')
    print('\n=== SUMMARY ===')
    for k, v in counts.items():
        print(f'  {k}: {v}')


if __name__ == '__main__':
    main()
