"""Apply reports/venue_relink_2026-12-13/merge_candidates.csv's merge
groups -- 2026-12-13 (venue-relink).

For each (SurvivorJournalID, MemberJournalID) pair in the CSV (one row
per non-survivor member -- see audit_venue_relink.py's plan_merge()):
  1. Re-points every "ResearchPaper"."JournalID" currently on the member
     to the survivor.
  2. Moves every "JournalRankings" row on the member whose RankingYear
     the survivor does NOT already have to the survivor (same JournalID
     update) -- "unique_journal_year" allows only one row per
     (JournalID, RankingYear), so a year the survivor already holds can
     never simply be repointed.
  3. ARCHIVES (captures full column values into "JournalMergeAudit"."Archived
     Rankings", then DELETEs from "JournalRankings") every ranking row
     on the member whose RankingYear the survivor already has.
  4. Stamps the member row's "Journals"."MergedIntoJournalID" = survivor.
     NEVER deletes a "Journals" row -- every paper/ranking/rename that
     still names the member JournalID elsewhere stays resolvable.

2026-12-13 fix: production has an "ISSN_Mapping" table (ISSN -> RankingID,
used by scrapers/scholar.py as a journal-resolution-by-ISSN fallback) whose
FK ("ISSN_Mapping_RankingID_fkey") blocks step 3's DELETE whenever an
ISSN_Mapping row still points at the ranking row being archived (hit 4
times in the 2026-12-13T173613Z production run: RankingID 24230, 12876,
21920, 20728 -- each failure individually rolled back by the existing
per-row transaction, so no partial damage). Before archiving/deleting an
overlapping ranking row, every "ISSN_Mapping" row pointing at it is now
repointed to the survivor's ranking row for the same RankingYear (the
reason it's "overlapping" in the first place is that the survivor already
has a row for that year), in the SAME transaction, and recorded in
"JournalMergeAudit"."RepointedIssnMappings" (migrations/20261213_journal_
merge_audit_add_issn_mapping.sql) so --revert repoints them back to the
member's original RankingID after its archived row is reinserted.

The movable/overlapping split is NOT trusted from the CSV -- both are
RECOMPUTED fresh from the live "JournalRankings" state under the same
transaction that does the move/archive, since the CSV is a point-in-time
planner snapshot and something else may have changed either journal's
rankings since it was generated.

Re-checks under FOR UPDATE at apply time, never trusts the CSV blindly:
  - Refuses (skips, logged) if the member is ALREADY merged
    ("MergedIntoJournalID" IS NOT NULL) -- idempotent re-run.
  - Refuses (skips, logged) if the proposed SURVIVOR is itself already
    merged into something else -- the CSV is stale; re-run the planner.

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together.
  - One transaction PER ROW: a failure on one member never aborts the
    rest of the batch.
  - Every row's outcome is appended to a JSONL log under reports/,
    whether or not --apply was passed.
  - --local / require_explicit_local(): refuses to run against an empty
    DATABASE_URL (which would silently target local DB_* Postgres)
    unless --local is passed -- same convention as apply_journal_rename_
    in_place.py/apply_wrong_doi_fix.py. guard_host() inside db()
    separately refuses any non-local host unless LITRIX_ALLOW_PROD=1.
  - --revert RUN_ID (optionally scoped to --member-journal-id): restores
    repointed papers/moved rankings back to the member (only when their
    CURRENT state still matches what this run set -- same marker-
    scoping convention as apply_journal_rename_in_place.py's --revert),
    re-inserts archived rankings with their ORIGINAL RankingID, and
    clears "MergedIntoJournalID". Marks the audit row RevertedAt (never
    deleted -- it stays as a record of what happened).

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_journal_merge.py reports/venue_relink_2026-12-13/merge_candidates.csv
    python apply_journal_merge.py reports/venue_relink_2026-12-13/merge_candidates.csv --apply --confirm
    python apply_journal_merge.py --revert RUN_ID --apply --confirm
    python apply_journal_merge.py --revert RUN_ID --apply --confirm --member-journal-id 677
"""
import argparse
import csv
import json
import os
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402

setup_utf8_stdout()

RANKING_COLUMNS = [
    'RankingID', 'JournalID', 'RankingYear', 'Source', 'Quartile',
    'ImpactFactor', 'Issn', 'Category', 'NormalizedName',
]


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
    return _unique_path(os.path.join('reports', f'apply_journal_merge_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def load_merge_csv(path):
    with open(path, encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        row['SurvivorJournalID'] = int(row['SurvivorJournalID'])
        row['MemberJournalID'] = int(row['MemberJournalID'])
    return rows


def fetch_journal_merge_state(cur, journal_id):
    cur.execute(
        'SELECT "JournalName", "MergedIntoJournalID" FROM "Journals" WHERE "JournalID" = %s FOR UPDATE',
        (journal_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {'JournalName': row[0], 'MergedIntoJournalID': row[1]}


def fetch_ranking_years(cur, journal_id):
    cur.execute('SELECT "RankingYear" FROM "JournalRankings" WHERE "JournalID" = %s', (journal_id,))
    return {r[0] for r in cur.fetchall()}


def fetch_ranking_ids_by_year(cur, journal_id):
    cur.execute('SELECT "RankingYear", "RankingID" FROM "JournalRankings" WHERE "JournalID" = %s',
                (journal_id,))
    return {r[0]: r[1] for r in cur.fetchall()}


def repoint_issn_mappings(cur, old_ranking_id, new_ranking_id):
    """Re-points every "ISSN_Mapping" row currently pointing at
    `old_ranking_id` to `new_ranking_id`, so a later DELETE of
    `old_ranking_id` from "JournalRankings" never hits
    "ISSN_Mapping_RankingID_fkey". Returns the list of
    {ISSN, OldRankingID, NewRankingID} dicts repointed, for the caller to
    persist into "JournalMergeAudit" (so --revert can undo it)."""
    cur.execute(
        'UPDATE "ISSN_Mapping" SET "RankingID" = %s WHERE "RankingID" = %s RETURNING "ISSN"',
        (new_ranking_id, old_ranking_id),
    )
    return [{'ISSN': issn, 'OldRankingID': old_ranking_id, 'NewRankingID': new_ranking_id}
            for (issn,) in cur.fetchall()]


def split_movable_overlapping(member_years, survivor_years):
    movable = sorted(y for y in member_years if y not in survivor_years)
    overlapping = sorted(y for y in member_years if y in survivor_years)
    return movable, overlapping


def apply_merge_row(conn, row, do_write, log_fh, run_id):
    member_id, survivor_id = row['MemberJournalID'], row['SurvivorJournalID']
    cur = conn.cursor()
    try:
        if member_id == survivor_id:
            _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                       action='skipped', reason='member_equals_survivor')
            conn.rollback()
            return 'skipped_member_equals_survivor'

        member = fetch_journal_merge_state(cur, member_id)
        survivor = fetch_journal_merge_state(cur, survivor_id)
        if member is None or survivor is None:
            _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                       action='skipped', reason='journal_not_found')
            conn.rollback()
            return 'skipped_not_found'

        if member['MergedIntoJournalID'] is not None:
            _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                       action='skipped', reason='already_merged',
                       currentMergedInto=member['MergedIntoJournalID'])
            conn.rollback()
            return 'skipped_already_merged'

        if survivor['MergedIntoJournalID'] is not None:
            _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                       action='skipped', reason='survivor_itself_merged',
                       survivorMergedInto=survivor['MergedIntoJournalID'])
            conn.rollback()
            return 'skipped_survivor_itself_merged'

        member_years = fetch_ranking_years(cur, member_id)
        survivor_ranking_ids = fetch_ranking_ids_by_year(cur, survivor_id)
        survivor_years = set(survivor_ranking_ids)
        movable, overlapping = split_movable_overlapping(member_years, survivor_years)

        cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "JournalID" = %s', (member_id,))
        paper_ids = [r[0] for r in cur.fetchall()]

        if not do_write:
            _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                       action='would_merge', paperCount=len(paper_ids),
                       movableRankingYears=movable, overlappingRankingYears=overlapping)
            conn.rollback()
            return 'would_merge'

        if paper_ids:
            cur.execute('UPDATE "ResearchPaper" SET "JournalID" = %s WHERE "JournalID" = %s',
                        (survivor_id, member_id))

        moved_ranking_ids = []
        if movable:
            cur.execute(
                'UPDATE "JournalRankings" SET "JournalID" = %s '
                'WHERE "JournalID" = %s AND "RankingYear" = ANY(%s) RETURNING "RankingID"',
                (survivor_id, member_id, movable),
            )
            moved_ranking_ids = [r[0] for r in cur.fetchall()]

        archived_rankings = []
        repointed_issn_mappings = []
        if overlapping:
            cols = ', '.join(f'"{c}"' for c in RANKING_COLUMNS)
            cur.execute(
                f'SELECT {cols} FROM "JournalRankings" WHERE "JournalID" = %s AND "RankingYear" = ANY(%s)',
                (member_id, overlapping),
            )
            archived_rankings = [dict(zip(RANKING_COLUMNS, r)) for r in cur.fetchall()]

            for ranking in archived_rankings:
                repointed_issn_mappings.extend(repoint_issn_mappings(
                    cur, ranking['RankingID'], survivor_ranking_ids[ranking['RankingYear']]))

            cur.execute(
                'DELETE FROM "JournalRankings" WHERE "JournalID" = %s AND "RankingYear" = ANY(%s)',
                (member_id, overlapping),
            )

        cur.execute('UPDATE "Journals" SET "MergedIntoJournalID" = %s WHERE "JournalID" = %s',
                    (survivor_id, member_id))

        cur.execute(
            'INSERT INTO "JournalMergeAudit" '
            '("RunID", "MemberJournalID", "SurvivorJournalID", "RepointedPaperIds", '
            '"MovedRankingIds", "ArchivedRankings", "RepointedIssnMappings") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s)',
            (run_id, member_id, survivor_id, paper_ids, moved_ranking_ids,
             json.dumps(archived_rankings, default=str), json.dumps(repointed_issn_mappings, default=str)),
        )
        conn.commit()
        _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                   action='merged', paperCount=len(paper_ids),
                   movedRankingIds=moved_ranking_ids, archivedRankingCount=len(archived_rankings),
                   repointedIssnMappingCount=len(repointed_issn_mappings))
        return 'merged'
    except Exception as e:
        conn.rollback()
        _write_log(log_fh, memberJournalId=member_id, survivorJournalId=survivor_id,
                   action='error', error=str(e))
        return 'error'
    finally:
        cur.close()


def apply_fix(conn, csv_path, do_write, log_fh, run_id=None):
    run_id = run_id or f'[JOURNALMERGE]-{uuid.uuid4().hex[:12]}'
    rows = load_merge_csv(csv_path)
    counts = {}
    for row in rows:
        outcome = apply_merge_row(conn, row, do_write, log_fh, run_id)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts, run_id


def revert_merge_row(conn, audit_row, do_write, log_fh):
    (audit_id, run_id, member_id, survivor_id, repointed_paper_ids,
     moved_ranking_ids, archived_rankings, repointed_issn_mappings) = audit_row
    cur = conn.cursor()
    try:
        member = fetch_journal_merge_state(cur, member_id)
        if member is None or member['MergedIntoJournalID'] != survivor_id:
            _write_log(log_fh, memberJournalId=member_id, auditId=audit_id, action='skipped',
                       reason='marker_changed',
                       currentMergedInto=member['MergedIntoJournalID'] if member else None)
            conn.rollback()
            return 'skipped_marker_changed'

        if not do_write:
            _write_log(log_fh, memberJournalId=member_id, auditId=audit_id, action='would_revert',
                       paperCount=len(repointed_paper_ids), movedRankingCount=len(moved_ranking_ids),
                       archivedRankingCount=len(archived_rankings),
                       repointedIssnMappingCount=len(repointed_issn_mappings))
            conn.rollback()
            return 'would_revert'

        reverted_papers = 0
        if repointed_paper_ids:
            cur.execute(
                'UPDATE "ResearchPaper" SET "JournalID" = %s '
                'WHERE "PaperID" = ANY(%s) AND "JournalID" = %s',
                (member_id, repointed_paper_ids, survivor_id),
            )
            reverted_papers = cur.rowcount

        reverted_rankings = 0
        if moved_ranking_ids:
            cur.execute(
                'UPDATE "JournalRankings" SET "JournalID" = %s '
                'WHERE "RankingID" = ANY(%s) AND "JournalID" = %s',
                (member_id, moved_ranking_ids, survivor_id),
            )
            reverted_rankings = cur.rowcount

        restored_archives = 0
        for r in archived_rankings:
            cur.execute('SELECT 1 FROM "JournalRankings" WHERE "RankingID" = %s', (r['RankingID'],))
            if cur.fetchone() is not None:
                continue  # defensive -- should never happen in normal use.
            cols = ', '.join(f'"{c}"' for c in RANKING_COLUMNS)
            placeholders = ', '.join(['%s'] * len(RANKING_COLUMNS))
            cur.execute(
                f'INSERT INTO "JournalRankings" ({cols}) VALUES ({placeholders})',
                [r[c] for c in RANKING_COLUMNS],
            )
            restored_archives += 1

        restored_issn_mappings = 0
        for m in repointed_issn_mappings:
            cur.execute(
                'UPDATE "ISSN_Mapping" SET "RankingID" = %s WHERE "ISSN" = %s AND "RankingID" = %s',
                (m['OldRankingID'], m['ISSN'], m['NewRankingID']),
            )
            restored_issn_mappings += cur.rowcount

        cur.execute('UPDATE "Journals" SET "MergedIntoJournalID" = NULL WHERE "JournalID" = %s',
                    (member_id,))
        cur.execute('UPDATE "JournalMergeAudit" SET "RevertedAt" = now() WHERE "MergeAuditID" = %s',
                    (audit_id,))
        conn.commit()
        _write_log(log_fh, memberJournalId=member_id, auditId=audit_id, action='reverted',
                   revertedPapers=reverted_papers, revertedRankings=reverted_rankings,
                   restoredArchives=restored_archives, restoredIssnMappings=restored_issn_mappings)
        return 'reverted'
    except Exception as e:
        conn.rollback()
        _write_log(log_fh, memberJournalId=member_id, auditId=audit_id, action='error', error=str(e))
        return 'error'
    finally:
        cur.close()


def revert_fix(conn, do_write, run_id, journal_ids, log_fh):
    sel = conn.cursor()
    sql = (
        'SELECT "MergeAuditID", "RunID", "MemberJournalID", "SurvivorJournalID", '
        '"RepointedPaperIds", "MovedRankingIds", "ArchivedRankings", "RepointedIssnMappings" '
        'FROM "JournalMergeAudit" WHERE "RunID" = %s AND "RevertedAt" IS NULL'
    )
    params = [run_id]
    if journal_ids:
        sql += ' AND "MemberJournalID" = ANY(%s)'
        params.append(journal_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    counts = {}
    for audit_row in targets:
        audit_row = list(audit_row)
        audit_row[6] = json.loads(audit_row[6]) if isinstance(audit_row[6], str) else audit_row[6]
        audit_row[7] = json.loads(audit_row[7]) if isinstance(audit_row[7], str) else audit_row[7]
        outcome = revert_merge_row(conn, audit_row, do_write, log_fh)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='merge_candidates.csv (required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', metavar='RUN_ID', default=None,
                     help='Revert a previously-applied RUN_ID instead of reading a CSV.')
    ap.add_argument('--member-journal-id', dest='journal_id', type=int, action='append', default=None,
                     help='Restrict --revert to these MemberJournalIDs (repeatable). Ignored otherwise.')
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
                counts = revert_fix(conn, do_write, args.revert, args.journal_id, log_fh)
            else:
                counts, run_id = apply_fix(conn, args.csv_file, do_write, log_fh)
                print(f'RunID: {run_id}')
    finally:
        conn.close()

    print(f'\nLog written: {log_path}')
    print('\n=== SUMMARY ===')
    for k, v in counts.items():
        print(f'  {k}: {v}')


if __name__ == '__main__':
    main()
