"""Apply reports/book_verify_from_chapters_2026-12-11.csv (book_split_
audit.py's propose_book_verification_from_chapters() proposals) --
2026-12-12.

Sets "AffiliationVerified" = TRUE, "VerificationSource" =
'derived-chapters' on the BOOK row ONLY (never touches the basis
chapters themselves). The CSV is a point-in-time snapshot; nothing in it
is trusted blindly at apply time:

  1. The book row's CURRENT state is re-checked under FOR UPDATE: it
     must still have "ExcludedReason" IS NULL and "AffiliationVerified"
     IS NOT TRUE (already verified by any means -- skipped as a no-op,
     never re-stamped).
  2. EVERY one of the CSV's BasisChapterPaperIDs is re-checked RIGHT NOW
     -- "AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL. If any
     ONE basis chapter has drifted since the CSV was generated (its own
     verification was revoked, or it got excluded), the WHOLE row is
     skipped -- the proposal's evidence is no longer intact, not just
     partially.

"AffiliationVerified"/"VerificationSource" are the ONLY columns this
script ever writes on "ResearchPaper". It never touches ExcludedReason,
VerifiedAt, or anything else.

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together
    (CLAUDE.md's "destructive scripts require --confirm" rule).
  - One transaction PER ROW: a failure on one PaperID never aborts the
    rest of the batch.
  - Every row's outcome (applied / would_apply / skipped + reason /
    error) is appended to a JSONL log under reports/, whether or not
    --apply was passed.
  - "BookVerifyFromChaptersAudit" (migrations/
    20261212_book_verify_from_chapters_audit.sql) stores the book's PRIOR
    "AffiliationVerified"/"VerificationSource" so --revert can restore
    them exactly, independent of the JSONL run log. --revert is scoped
    to rows whose book CURRENTLY still carries "VerificationSource" =
    'derived-chapters' (the marker THIS script set) -- skipped if
    something else has since reassigned a different VerificationSource
    (e.g. a real human re-verification), same convention
    apply_preprint_doi_replacement.py uses for its own DoiResolvedBy
    marker.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_book_verify_from_chapters.py reports/book_verify_from_chapters_2026-12-11.csv
    python apply_book_verify_from_chapters.py reports/book_verify_from_chapters_2026-12-11.csv --apply --confirm
    python apply_book_verify_from_chapters.py --revert --apply --confirm
    python apply_book_verify_from_chapters.py --revert --apply --confirm --paper-id 5593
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

VERIFICATION_SOURCE = 'derived-chapters'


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
    return _unique_path(os.path.join('reports', f'apply_book_verify_from_chapters_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def parse_paper_id_list(text):
    """"5599; 5602; 5603" -> [5599, 5602, 5603]. [] for blank/None."""
    return [int(x.strip()) for x in (text or '').split(';') if x.strip()]


def fetch_book_state(cur, paper_id):
    cur.execute(
        'SELECT "AffiliationVerified", "VerificationSource", "ExcludedReason" '
        'FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE',
        (paper_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {'AffiliationVerified': row[0], 'VerificationSource': row[1], 'ExcludedReason': row[2]}


def fetch_chapter_states(cur, paper_ids):
    if not paper_ids:
        return {}
    cur.execute(
        'SELECT "PaperID", "AffiliationVerified", "ExcludedReason" '
        'FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)',
        (list(paper_ids),),
    )
    return {r[0]: {'AffiliationVerified': r[1], 'ExcludedReason': r[2]} for r in cur.fetchall()}


def stale_basis_chapters(basis_ids, chapter_states):
    """PaperIDs among `basis_ids` that are no longer eligible RIGHT NOW --
    missing entirely, excluded, or not AffiliationVerified=TRUE. [] means
    every basis chapter still fully supports the proposal."""
    return [
        cid for cid in basis_ids
        if cid not in chapter_states
        or chapter_states[cid]['ExcludedReason'] is not None
        or chapter_states[cid]['AffiliationVerified'] is not True
    ]


def apply_fix(conn, csv_path, do_write, log_fh):
    counts = {
        'considered': 0, 'applied': 0, 'would_apply': 0,
        'skipped_no_basis_chapters': 0, 'skipped_not_found': 0,
        'skipped_book_excluded': 0, 'skipped_already_verified': 0,
        'skipped_basis_chapter_stale': 0, 'errors': 0,
    }
    with open(csv_path, encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            paper_id = int(row['BookPaperID'])
            basis_ids = parse_paper_id_list(row.get('BasisChapterPaperIDs'))
            counts['considered'] += 1

            cur = conn.cursor()
            try:
                if not basis_ids:
                    _write_log(log_fh, paperId=paper_id, action='skipped', reason='no_basis_chapters')
                    counts['skipped_no_basis_chapters'] += 1
                    conn.rollback()
                    continue

                book = fetch_book_state(cur, paper_id)
                if book is None:
                    _write_log(log_fh, paperId=paper_id, action='skipped', reason='paper_not_found')
                    counts['skipped_not_found'] += 1
                    conn.rollback()
                    continue

                if book['ExcludedReason'] is not None:
                    _write_log(log_fh, paperId=paper_id, action='skipped', reason='book_excluded',
                               excludedReason=book['ExcludedReason'])
                    counts['skipped_book_excluded'] += 1
                    conn.rollback()
                    continue

                if book['AffiliationVerified'] is True:
                    _write_log(log_fh, paperId=paper_id, action='skipped', reason='already_verified')
                    counts['skipped_already_verified'] += 1
                    conn.rollback()
                    continue

                chapter_states = fetch_chapter_states(cur, basis_ids)
                stale = stale_basis_chapters(basis_ids, chapter_states)
                if stale:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='basis_chapter_no_longer_eligible', staleChapterPaperIds=stale)
                    counts['skipped_basis_chapter_stale'] += 1
                    conn.rollback()
                    continue

                if not do_write:
                    _write_log(log_fh, paperId=paper_id, action='would_apply',
                               basisChapterPaperIds=basis_ids,
                               previousAffiliationVerified=book['AffiliationVerified'],
                               previousVerificationSource=book['VerificationSource'])
                    counts['would_apply'] += 1
                    conn.rollback()
                    continue

                cur.execute(
                    'INSERT INTO "BookVerifyFromChaptersAudit" '
                    '("PaperID", "BasisChapterPaperIDs", "SharedAuthorUserIDs", "AuditRunFile", '
                    ' "PreviousAffiliationVerified", "PreviousVerificationSource") '
                    'VALUES (%s, %s, %s, %s, %s, %s)',
                    (paper_id, row.get('BasisChapterPaperIDs') or '', row.get('SharedAuthorUserIDs') or '',
                     csv_path, book['AffiliationVerified'], book['VerificationSource']),
                )
                cur.execute(
                    'UPDATE "ResearchPaper" SET "AffiliationVerified" = TRUE, '
                    '"VerificationSource" = %s WHERE "PaperID" = %s',
                    (VERIFICATION_SOURCE, paper_id),
                )
                conn.commit()
                _write_log(log_fh, paperId=paper_id, action='applied', basisChapterPaperIds=basis_ids)
                counts['applied'] += 1
            except Exception as e:
                conn.rollback()
                _write_log(log_fh, paperId=paper_id, action='error', error=str(e))
                counts['errors'] += 1
            finally:
                cur.close()
    return counts


def revert_fix(conn, do_write, paper_ids, log_fh):
    """SCOPED to rows whose book row currently still carries
    "VerificationSource" = 'derived-chapters' -- never touches a
    book whose verification has since been changed by something else."""
    counts = {'considered': 0, 'reverted': 0, 'would_revert': 0,
              'skipped_marker_changed': 0, 'skipped_not_found': 0, 'errors': 0}
    sel = conn.cursor()
    sql = ('SELECT "BookVerifyAuditID", "PaperID", "PreviousAffiliationVerified", '
           '"PreviousVerificationSource" FROM "BookVerifyFromChaptersAudit" '
           'WHERE "RevertedAt" IS NULL')
    params = []
    if paper_ids:
        sql += ' AND "PaperID" = ANY(%s)'
        params.append(paper_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    for audit_id, paper_id, prev_verified, prev_source in targets:
        counts['considered'] += 1
        cur = conn.cursor()
        try:
            cur.execute(
                'SELECT "AffiliationVerified", "VerificationSource" FROM "ResearchPaper" '
                'WHERE "PaperID" = %s FOR UPDATE',
                (paper_id,),
            )
            r = cur.fetchone()
            if r is None:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                           reason='paper_not_found')
                counts['skipped_not_found'] += 1
                conn.rollback()
                continue

            if r[1] != VERIFICATION_SOURCE:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                           reason='verification_source_changed_since_apply',
                           currentVerificationSource=r[1])
                counts['skipped_marker_changed'] += 1
                conn.rollback()
                continue

            if not do_write:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='would_revert',
                           restoredAffiliationVerified=prev_verified,
                           restoredVerificationSource=prev_source)
                counts['would_revert'] += 1
                conn.rollback()
                continue

            cur.execute(
                'UPDATE "ResearchPaper" SET "AffiliationVerified" = %s, "VerificationSource" = %s '
                'WHERE "PaperID" = %s',
                (prev_verified, prev_source, paper_id),
            )
            cur.execute(
                'UPDATE "BookVerifyFromChaptersAudit" SET "RevertedAt" = now() '
                'WHERE "BookVerifyAuditID" = %s',
                (audit_id,),
            )
            conn.commit()
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='reverted',
                       restoredAffiliationVerified=prev_verified,
                       restoredVerificationSource=prev_source)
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
                     help='book_verify_from_chapters_2026-12-11.csv (required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', action='store_true',
                     help='Revert previously-applied rows instead of reading a CSV.')
    ap.add_argument('--paper-id', dest='paper_id', type=int, action='append', default=None,
                     help='Restrict --revert to these book PaperIDs (repeatable). Ignored otherwise.')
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
