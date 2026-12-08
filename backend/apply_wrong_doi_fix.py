"""Apply the DOI-identity data fix for confirmed-wrong DOIs (2026-12-08).

Reads a CSV produced by audit_doi_identity_network.py (e.g.
reports/doi_identity_audit_2026-12-08_v2/doi_identity_audit.csv) and, for
every row with Verdict == 'BOTH' (year mismatched AND zero whole-author-list
overlap against OpenAlex's real record for that DOI -- the only verdict
strict enough to act on without human review; YEAR_MISMATCH and
NO_AUTHOR_OVERLAP alone are NOT acted on here -- see
analytics/affiliation_review's reviewer-queue proposal for those), removes
the wrong DOI from ResearchPaper so it can be re-verified from scratch by
title/Scholar evidence (affiliation_verifier.py's P1, resolve_doi_by_title)
instead of riding on a bad DOI forever.

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together
    (CLAUDE.md's "destructive scripts require --confirm" rule) -- this
    clears DOI/AffiliationVerified/VerificationSource/DoiResolvedBy/
    DoiResolvedAt on a real ResearchPaper row.
  - Skips (never touches) any row whose CURRENT "DOI" (normalized) no
    longer matches the CSV's DOI -- the audit is a point-in-time snapshot;
    something else may have already changed this paper's DOI since the
    CSV was generated.
  - Skips (never touches) any row whose CURRENT "VerificationSource" is
    'manual-review' -- a human reviewer's decision always wins, the same
    protection fetch_pending_papers() gives it in affiliation_verifier.py.
  - One transaction PER ROW: a failure on one PaperID never aborts the
    rest of the batch, and the WrongDoiAudit insert + the ResearchPaper
    update share the same transaction, so they can never go out of sync.
  - Every row's outcome (applied / would_apply / skipped + reason / error)
    is appended to a JSONL log under reports/, whether or not --apply was
    passed -- a dry run documents exactly what WOULD happen.

--revert restores every unreverted WrongDoiAudit row back onto
ResearchPaper (DOI, AffiliationVerified, VerificationSource), EXCEPT a row
whose "DOI" is no longer NULL right now -- something (most likely a
verifier re-run) already assigned this paper a NEW DOI since the fix, and
reverting would silently clobber that with the OLD wrong one instead.
KNOWN LIMITATION: WrongDoiAudit does not snapshot DoiResolvedBy/
DoiResolvedAt (not part of the requested schema), so --revert cannot
restore those two columns -- they are left as whatever the row currently
has (NULL, unless something re-resolved a DOI since the fix, in which case
the DOI-not-NULL guard above already skips that row).

Usage (run from backend/, with DATABASE_URL set to the target DB):
    # Dry run against a v2 audit CSV -- writes nothing but the JSONL log.
    python apply_wrong_doi_fix.py reports/doi_identity_audit_2026-12-08_v2/doi_identity_audit.csv

    # Actually apply.
    python apply_wrong_doi_fix.py reports/doi_identity_audit_2026-12-08_v2/doi_identity_audit.csv --apply --confirm

    # Revert every unreverted fix.
    python apply_wrong_doi_fix.py --revert --apply --confirm

    # Revert specific papers only.
    python apply_wrong_doi_fix.py --revert --apply --confirm --paper-id 101 --paper-id 102
"""
import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import db, setup_utf8_stdout  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402

setup_utf8_stdout()

ACTED_ON_VERDICT = 'BOTH'


def _unique_path(path):
    """Append _2, _3, ... before the extension if `path` already exists --
    never overwrite a prior run's log."""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f'{base}_{n}{ext}'):
        n += 1
    return f'{base}_{n}{ext}'


def _log_path(mode):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    return _unique_path(os.path.join('reports', f'apply_wrong_doi_fix_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def apply_fix(conn, csv_path, do_write, log_fh):
    counts = {
        'considered': 0, 'applied': 0, 'would_apply': 0,
        'skipped_not_both': 0, 'skipped_not_found': 0,
        'skipped_doi_changed': 0, 'skipped_manual_review': 0, 'errors': 0,
    }
    with open(csv_path, encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get('Verdict') != ACTED_ON_VERDICT:
                counts['skipped_not_both'] += 1
                continue
            counts['considered'] += 1
            paper_id = int(row['PaperID'])
            csv_doi = normalize_doi(row.get('DOI'))

            cur = conn.cursor()
            try:
                cur.execute(
                    'SELECT "DOI", "AffiliationVerified", "VerificationSource" '
                    'FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE',
                    (paper_id,),
                )
                row_now = cur.fetchone()
                if row_now is None:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='paper_not_found')
                    counts['skipped_not_found'] += 1
                    conn.rollback()
                    continue
                current_doi, current_verified, current_source = row_now

                if normalize_doi(current_doi) != csv_doi:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='doi_changed_since_audit',
                               csvDoi=row.get('DOI'), currentDoi=current_doi)
                    counts['skipped_doi_changed'] += 1
                    conn.rollback()
                    continue

                if (current_source or '') == 'manual-review':
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='manual_review_protected')
                    counts['skipped_manual_review'] += 1
                    conn.rollback()
                    continue

                if not do_write:
                    _write_log(log_fh, paperId=paper_id, action='would_apply',
                               wrongDoi=current_doi, verdict=row['Verdict'],
                               previousAffiliationVerified=current_verified,
                               previousVerificationSource=current_source)
                    counts['would_apply'] += 1
                    conn.rollback()
                    continue

                cur.execute(
                    'INSERT INTO "WrongDoiAudit" '
                    '("PaperID", "WrongDoi", "Verdict", "AuditRunFile", '
                    ' "PreviousAffiliationVerified", "PreviousVerificationSource") '
                    'VALUES (%s, %s, %s, %s, %s, %s)',
                    (paper_id, current_doi, row['Verdict'], csv_path,
                     current_verified, current_source),
                )
                cur.execute(
                    'UPDATE "ResearchPaper" SET "DOI" = NULL, "AffiliationVerified" = NULL, '
                    '"VerificationSource" = NULL, "DoiResolvedBy" = NULL, "DoiResolvedAt" = NULL '
                    'WHERE "PaperID" = %s',
                    (paper_id,),
                )
                conn.commit()
                _write_log(log_fh, paperId=paper_id, action='applied',
                           wrongDoi=current_doi, verdict=row['Verdict'],
                           previousAffiliationVerified=current_verified,
                           previousVerificationSource=current_source)
                counts['applied'] += 1
            except Exception as e:
                conn.rollback()
                _write_log(log_fh, paperId=paper_id, action='error', error=str(e))
                counts['errors'] += 1
            finally:
                cur.close()
    return counts


def revert_fix(conn, do_write, paper_ids, log_fh):
    counts = {'considered': 0, 'reverted': 0, 'would_revert': 0,
              'skipped_doi_reassigned': 0, 'skipped_not_found': 0, 'errors': 0}
    sel = conn.cursor()
    sql = ('SELECT "WrongDoiAuditID", "PaperID", "WrongDoi", '
           '"PreviousAffiliationVerified", "PreviousVerificationSource" '
           'FROM "WrongDoiAudit" WHERE "RevertedAt" IS NULL')
    params = []
    if paper_ids:
        sql += ' AND "PaperID" = ANY(%s)'
        params.append(paper_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    for audit_id, paper_id, wrong_doi, prev_verified, prev_source in targets:
        counts['considered'] += 1
        cur = conn.cursor()
        try:
            cur.execute('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE',
                        (paper_id,))
            r = cur.fetchone()
            if r is None:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                           reason='paper_not_found')
                counts['skipped_not_found'] += 1
                conn.rollback()
                continue
            if r[0] is not None:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                           reason='doi_already_reassigned_since_fix', currentDoi=r[0])
                counts['skipped_doi_reassigned'] += 1
                conn.rollback()
                continue

            if not do_write:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='would_revert',
                           restoredDoi=wrong_doi)
                counts['would_revert'] += 1
                conn.rollback()
                continue

            cur.execute(
                'UPDATE "ResearchPaper" SET "DOI" = %s, "AffiliationVerified" = %s, '
                '"VerificationSource" = %s WHERE "PaperID" = %s',
                (wrong_doi, prev_verified, prev_source, paper_id),
            )
            cur.execute(
                'UPDATE "WrongDoiAudit" SET "RevertedAt" = now() WHERE "WrongDoiAuditID" = %s',
                (audit_id,),
            )
            conn.commit()
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='reverted',
                       restoredDoi=wrong_doi)
            counts['reverted'] += 1
        except Exception as e:
            conn.rollback()
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='error', error=str(e))
            counts['errors'] += 1
        finally:
            cur.close()
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='doi_identity_audit.csv from audit_doi_identity_network.py '
                          '(required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write -- this is a '
                          'destructive operation on ResearchPaper.')
    ap.add_argument('--revert', action='store_true',
                     help='Revert previously-applied fixes from WrongDoiAudit instead of '
                          'reading a CSV.')
    ap.add_argument('--paper-id', dest='paper_id', type=int, action='append', default=None,
                     help='Restrict --revert to these PaperIDs (repeatable). Ignored otherwise.')
    args = ap.parse_args()

    if not args.revert and not args.csv_file:
        print('ERROR: a CSV file is required unless --revert is given.')
        sys.exit(1)
    if args.apply and not args.confirm:
        print('ERROR: --apply requires --confirm too (destructive-operation guard).')
        sys.exit(1)
    do_write = args.apply and args.confirm

    database_url = os.environ.get('DATABASE_URL')
    target = database_url.split('@')[-1].split('/')[0] if database_url else 'local Postgres (DB_* vars)'
    print(f'Target: {target}')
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
