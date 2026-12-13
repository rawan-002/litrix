"""Apply reports/paper_venue_audit_2026-12-11_v2/rename_proposals.csv's
RENAME_IN_PLACE proposals -- 2026-12-12.

Renames a "Journals" row in place to its clean venue name and stores its
ISSN-L. NEVER touches "ResearchPaper"."JournalID" or "JournalRankings"
-- every paper stays linked to the exact same JournalID, and every
ranking row stays attached to it too; only that row's own "JournalName"/
"IssnL" change. This is NOT a merge -- two Journals rows that both
clean up to the same name are a merge candidate, refused here on
purpose (see below), left for a separate tool.

The CSV is a point-in-time snapshot; nothing in it is trusted blindly
at apply time:
  1. The Journals row's CURRENT state is re-checked under FOR UPDATE.
  2. If its name has already BEEN renamed to the proposed name (by an
     earlier run of this same script, or anything else), it's a no-op --
     skipped, not re-applied.
  3. Refuses the rename -- does not touch the row -- if the proposed
     name already exists on a DIFFERENT Journals row right now (checked
     fresh against the DB, not just within this CSV). Logged as its own
     outcome ('merge_candidate') naming the other JournalID(s): this is
     the expected, common case for near-duplicate conference-proceedings
     rows (e.g. several "Lecture notes in computer science" JournalIDs
     all proposing the same clean name) and is reported for a future
     merge tool, not treated as an error.

"JournalName"/"IssnL" are the ONLY columns this script ever writes on
"Journals". ProposedIssnL is often blank (conference proceedings mostly)
-- a blank proposal never blanks out an existing IssnL value.

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together
    (CLAUDE.md's "destructive scripts require --confirm" rule).
  - 2026-12-13 (venue-relink): require_explicit_local() refuses to run
    against an empty DATABASE_URL (which would silently target local
    DB_* Postgres) unless --local is passed -- same convention as
    apply_wrong_doi_fix.py/apply_preprint_doi_replacement.py. guard_host()
    inside db() separately refuses any non-local host unless
    LITRIX_ALLOW_PROD=1 is set.
  - One transaction PER ROW: a failure on one JournalID never aborts the
    rest of the batch.
  - Every row's outcome (applied / would_apply / skipped + reason /
    merge_candidate / error) is appended to a JSONL log under reports/,
    whether or not --apply was passed.
  - "JournalRenameAudit" (migrations/20261212_journal_rename_in_place.sql)
    stores the row's PRIOR "JournalName"/"IssnL" so --revert can restore
    them exactly, independent of the JSONL run log. --revert is scoped
    to rows whose Journals row CURRENTLY still carries the exact
    "JournalName" THIS script set -- skipped if something else has since
    renamed it again, same marker-scoping convention as
    apply_book_verify_from_chapters.py's VerificationSource check.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_journal_rename_in_place.py reports/paper_venue_audit_2026-12-11_v2/rename_proposals.csv
    python apply_journal_rename_in_place.py reports/paper_venue_audit_2026-12-11_v2/rename_proposals.csv --apply --confirm
    python apply_journal_rename_in_place.py --revert --apply --confirm
    python apply_journal_rename_in_place.py --revert --apply --confirm --journal-id 677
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
    return _unique_path(os.path.join('reports', f'apply_journal_rename_in_place_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def fetch_journal_state(cur, journal_id):
    cur.execute(
        'SELECT "JournalName", "IssnL" FROM "Journals" WHERE "JournalID" = %s FOR UPDATE',
        (journal_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {'JournalName': row[0], 'IssnL': row[1]}


def find_name_collision(cur, proposed_name, exclude_journal_id):
    """JournalIDs (other than exclude_journal_id) that currently carry
    exactly `proposed_name` right now -- checked fresh against the DB,
    never assumed from the CSV alone."""
    cur.execute(
        'SELECT "JournalID" FROM "Journals" WHERE "JournalName" = %s AND "JournalID" != %s',
        (proposed_name, exclude_journal_id),
    )
    return [r[0] for r in cur.fetchall()]


def apply_fix(conn, csv_path, do_write, log_fh):
    counts = {
        'considered': 0, 'applied': 0, 'would_apply': 0,
        'skipped_not_found': 0, 'skipped_already_renamed': 0,
        'merge_candidate': 0, 'errors': 0,
    }
    with open(csv_path, encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            journal_id = int(row['JournalID'])
            proposed_name = (row.get('ProposedName') or '').strip()
            proposed_issn_l = (row.get('ProposedIssnL') or '').strip() or None
            counts['considered'] += 1

            cur = conn.cursor()
            try:
                if not proposed_name:
                    _write_log(log_fh, journalId=journal_id, action='skipped', reason='no_proposed_name')
                    counts['skipped_not_found'] += 1
                    conn.rollback()
                    continue

                journal = fetch_journal_state(cur, journal_id)
                if journal is None:
                    _write_log(log_fh, journalId=journal_id, action='skipped', reason='journal_not_found')
                    counts['skipped_not_found'] += 1
                    conn.rollback()
                    continue

                if journal['JournalName'] == proposed_name:
                    _write_log(log_fh, journalId=journal_id, action='skipped', reason='already_renamed')
                    counts['skipped_already_renamed'] += 1
                    conn.rollback()
                    continue

                collisions = find_name_collision(cur, proposed_name, journal_id)
                if collisions:
                    _write_log(log_fh, journalId=journal_id, action='merge_candidate',
                               proposedName=proposed_name, collidingJournalIds=collisions)
                    counts['merge_candidate'] += 1
                    conn.rollback()
                    continue

                if not do_write:
                    _write_log(log_fh, journalId=journal_id, action='would_apply',
                               previousName=journal['JournalName'], newName=proposed_name,
                               previousIssnL=journal['IssnL'], newIssnL=proposed_issn_l)
                    counts['would_apply'] += 1
                    conn.rollback()
                    continue

                cur.execute(
                    'INSERT INTO "JournalRenameAudit" '
                    '("JournalID", "OldName", "NewName", "OldIssnL", "NewIssnL", "AuditRunFile") '
                    'VALUES (%s, %s, %s, %s, %s, %s)',
                    (journal_id, journal['JournalName'], proposed_name,
                     journal['IssnL'], proposed_issn_l, csv_path),
                )
                cur.execute(
                    'UPDATE "Journals" SET "JournalName" = %s, "IssnL" = COALESCE(%s, "IssnL") '
                    'WHERE "JournalID" = %s',
                    (proposed_name, proposed_issn_l, journal_id),
                )
                conn.commit()
                _write_log(log_fh, journalId=journal_id, action='applied',
                           previousName=journal['JournalName'], newName=proposed_name)
                counts['applied'] += 1
            except Exception as e:
                conn.rollback()
                _write_log(log_fh, journalId=journal_id, action='error', error=str(e))
                counts['errors'] += 1
            finally:
                cur.close()
    return counts


def revert_fix(conn, do_write, journal_ids, log_fh):
    """SCOPED to rows whose Journals row currently still carries the
    exact "JournalName" THIS script set -- never touches a row whose
    name has since changed by something else."""
    counts = {'considered': 0, 'reverted': 0, 'would_revert': 0,
              'skipped_marker_changed': 0, 'skipped_not_found': 0, 'errors': 0}
    sel = conn.cursor()
    sql = ('SELECT "RenameAuditID", "JournalID", "OldName", "NewName", "OldIssnL" '
           'FROM "JournalRenameAudit" WHERE "RevertedAt" IS NULL')
    params = []
    if journal_ids:
        sql += ' AND "JournalID" = ANY(%s)'
        params.append(journal_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    for audit_id, journal_id, old_name, new_name, old_issn_l in targets:
        counts['considered'] += 1
        cur = conn.cursor()
        try:
            cur.execute(
                'SELECT "JournalName" FROM "Journals" WHERE "JournalID" = %s FOR UPDATE',
                (journal_id,),
            )
            r = cur.fetchone()
            if r is None:
                _write_log(log_fh, journalId=journal_id, auditId=audit_id, action='skipped',
                           reason='journal_not_found')
                counts['skipped_not_found'] += 1
                conn.rollback()
                continue

            if r[0] != new_name:
                _write_log(log_fh, journalId=journal_id, auditId=audit_id, action='skipped',
                           reason='name_changed_since_apply', currentName=r[0])
                counts['skipped_marker_changed'] += 1
                conn.rollback()
                continue

            if not do_write:
                _write_log(log_fh, journalId=journal_id, auditId=audit_id, action='would_revert',
                           restoredName=old_name, restoredIssnL=old_issn_l)
                counts['would_revert'] += 1
                conn.rollback()
                continue

            cur.execute(
                'UPDATE "Journals" SET "JournalName" = %s, "IssnL" = %s WHERE "JournalID" = %s',
                (old_name, old_issn_l, journal_id),
            )
            cur.execute(
                'UPDATE "JournalRenameAudit" SET "RevertedAt" = now() WHERE "RenameAuditID" = %s',
                (audit_id,),
            )
            conn.commit()
            _write_log(log_fh, journalId=journal_id, auditId=audit_id, action='reverted',
                       restoredName=old_name, restoredIssnL=old_issn_l)
            counts['reverted'] += 1
        except Exception as e:
            conn.rollback()
            _write_log(log_fh, journalId=journal_id, auditId=audit_id, action='error', error=str(e))
            counts['errors'] += 1
        finally:
            cur.close()
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='rename_proposals.csv (required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', action='store_true',
                     help='Revert previously-applied rows instead of reading a CSV.')
    ap.add_argument('--journal-id', dest='journal_id', type=int, action='append', default=None,
                     help='Restrict --revert to these JournalIDs (repeatable). Ignored otherwise.')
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
                counts = revert_fix(conn, do_write, args.journal_id, log_fh)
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
