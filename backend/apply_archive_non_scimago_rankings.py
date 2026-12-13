"""Archive (reversibly) every "JournalRankings" row with Source <>
'SCImago' into "JournalRankingsArchive" -- Source='Scopus'
(scopus_attribution_fix.py, which no longer writes JournalRankings at
all -- see that script's own history) and the mislabeled-RankingYear
lowercase Source='scimago' (enrich_quartiles.py). paper_quartile()
already ignores every Source but 'SCImago'
(migrations/20261212_paper_quartile_function.sql); this removes the rows
so nothing ELSE still reading "JournalRankings" directly (item 3's
grep/replace work) can be confused by them either, while keeping them
fully recoverable via --revert.

Dry-run by default. --apply --confirm: copies the matching rows into
"JournalRankingsArchive" (tagged with this run's ArchiveRunID) and
deletes them from "JournalRankings", in ONE transaction (so a crash
mid-way can never leave a row duplicated in both tables, or deleted from
neither). JSONL log under reports/.

--revert RUN_ID: restores every archived row for that run back into
"JournalRankings" with its original RankingID, then marks the archive
rows RevertedAt (not deleted -- the archive stays as a record of what
happened). Refuses to restore a row if a DIFFERENT row with the same
RankingID already exists in "JournalRankings" (defensive -- should never
happen in normal use, since RankingID is the same serial sequence either
table came from).

2026-12-13 release order: this MUST run before import_scimago_rankings.py
--apply -- production has UNIQUE("JournalID", "RankingYear")
("unique_journal_year"), one row per slot REGARDLESS of Source, so a
SCImago import can never add its own row for a slot a Scopus/lowercase-
'scimago' row still occupies until this frees it (see
reports/quartile_policy_release_plan.md).

Every archive/revert dry-run also prints how many official-set papers
("AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL) would lose
their CURRENT quartile (go from a quartile to none, under the dashboard's
existing LATERAL rule, still live until the views migration is applied)
the moment this archive runs -- see count_official_set_papers_losing_quartile().

db_connect() already supports production the same way every other
apply_*.py in this repo does -- DATABASE_URL set to the production URL
plus LITRIX_ALLOW_PROD=1 in the environment (guard_host() refuses any
non-local host otherwise); --target-test is for litrix_mt_test only, not
a requirement for reaching production. Usage (run from backend/):
    python apply_archive_non_scimago_rankings.py --target-test archive
    DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \\
        python apply_archive_non_scimago_rankings.py archive
    DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \\
        python apply_archive_non_scimago_rankings.py archive --apply --confirm
"""
import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import RealDictCursor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))  # noqa: E402

from litrix_db import guard_host, resolve_host, setup_utf8_stdout  # noqa: E402

setup_utf8_stdout()

RANKING_COLUMNS = [
    'RankingID', 'JournalID', 'RankingYear', 'Source', 'Quartile',
    'ImpactFactor', 'Issn', 'Category', 'NormalizedName',
]


def db_connect(args):
    if args.target_test:
        return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('DATABASE_URL not set and --target-test not passed. Refusing to connect.')
        sys.exit(1)
    guard_host(resolve_host(database_url))
    return psycopg2.connect(dsn=database_url, connect_timeout=15)


def _unique_path(base_dir, prefix, ext):
    os.makedirs(base_dir, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    return os.path.join(base_dir, f'{prefix}_{ts}.{ext}')


def count_official_set_papers_losing_quartile(conn):
    """Read-only. The official set ("AffiliationVerified" = TRUE AND
    "ExcludedReason" IS NULL) today, under the dashboard's existing
    LATERAL "latest JournalRankings row wins" rule (still live in
    production until the views migration --
    migrations/20261212_quartile_policy_views.sql -- is applied). Counts
    papers whose winning row TODAY is a non-SCImago row this tool is
    about to archive, and which have no OTHER row left -- i.e. they go
    from showing a quartile to showing none, from the moment this
    archive runs until views switch over AND a SCImago row gets imported
    for that slot. A paper whose winning row is already 'SCImago', or
    that has a second (older) SCImago row to fall back to, is not
    counted."""
    cur = conn.cursor()
    cur.execute('''
        SELECT count(*) FROM (
            SELECT rp."PaperID"
              FROM "ResearchPaper" rp
              LEFT JOIN LATERAL (
                  SELECT "Quartile" FROM "JournalRankings"
                   WHERE "JournalID" = rp."JournalID"
                   ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1
              ) jr_before ON TRUE
              LEFT JOIN LATERAL (
                  SELECT "Quartile" FROM "JournalRankings"
                   WHERE "JournalID" = rp."JournalID" AND "Source" = 'SCImago'
                   ORDER BY "RankingYear" DESC NULLS LAST LIMIT 1
              ) jr_after ON TRUE
             WHERE rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
               AND jr_before."Quartile" IS NOT NULL
               AND jr_after."Quartile" IS NULL
        ) x
    ''')
    n = cur.fetchone()[0]
    cur.close()
    return n


def cmd_archive(args):
    conn = db_connect(args)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'archive_non_scimago_rankings')
    log_path = _unique_path(out_dir, f'archive_{"write" if args.confirm else "dryrun"}', 'jsonl')
    log_entries = []

    try:
        cur.execute('''SELECT * FROM "JournalRankings" WHERE "Source" IS DISTINCT FROM 'SCImago' ''')
        rows = cur.fetchall()
        print(f'{len(rows)} non-SCImago row(s) found' + (' (SOURCE breakdown below)' if rows else ''))
        by_source = {}
        for r in rows:
            by_source[r['Source']] = by_source.get(r['Source'], 0) + 1
        for source, n in sorted(by_source.items(), key=lambda kv: (kv[0] is None, kv[0])):
            print(f'  Source={source!r}: {n}')

        n_quartile_loss = count_official_set_papers_losing_quartile(conn)
        print(f'{n_quartile_loss} official-set paper(s) would lose their current quartile '
              f'(go from a quartile to none) once this archive runs, until the quartile-policy '
              f'views switch over AND a SCImago row is imported for that slot.')

        if not args.confirm:
            for r in rows:
                log_entries.append({'action': 'would_archive', 'RankingID': r['RankingID'],
                                     'Source': r['Source']})
            print(f'\n{log_path}')
            print(f'[DRY RUN] would_archive={len(rows)}')
            print('Pass --apply --confirm to write.')
            return

        run_id = args.run_id or f'archive-non-scimago-{uuid.uuid4().hex[:12]}'
        for r in rows:
            cur.execute(
                f'''INSERT INTO "JournalRankingsArchive"
                        ({', '.join(f'"{c}"' for c in RANKING_COLUMNS)}, "ArchiveRunID")
                    VALUES ({', '.join(['%s'] * len(RANKING_COLUMNS))}, %s)''',
                [r[c] for c in RANKING_COLUMNS] + [run_id],
            )
        cur.execute('''DELETE FROM "JournalRankings" WHERE "Source" IS DISTINCT FROM 'SCImago' ''')
        n_deleted = cur.rowcount
        conn.commit()

        for r in rows:
            log_entries.append({'action': 'archived', 'RankingID': r['RankingID'],
                                 'Source': r['Source'], 'RunID': run_id})
        print(f'\n{log_path}')
        print(f'RunID: {run_id}')
        print(f'archived={len(rows)}, deleted_from_journal_rankings={n_deleted}')
    finally:
        with open(log_path, 'w', encoding='utf-8') as f:
            for entry in log_entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        cur.close()
        conn.close()


def cmd_revert(args):
    conn = db_connect(args)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'archive_non_scimago_rankings')
    log_path = _unique_path(out_dir, f'revert_{args.run_id}', 'jsonl')
    log_entries = []
    n_restored = n_skipped_conflict = 0

    try:
        cur.execute(
            '''SELECT * FROM "JournalRankingsArchive"
                WHERE "ArchiveRunID" = %s AND "RevertedAt" IS NULL''',
            (args.run_id,),
        )
        archived_rows = cur.fetchall()
        print(f'{len(archived_rows)} archived row(s) for RunID {args.run_id}')

        for a in archived_rows:
            cur.execute('SELECT 1 FROM "JournalRankings" WHERE "RankingID" = %s', (a['RankingID'],))
            if cur.fetchone():
                n_skipped_conflict += 1
                log_entries.append({'action': 'skip_rankingid_conflict', 'RankingID': a['RankingID']})
                continue

            if args.confirm:
                cur.execute(
                    f'''INSERT INTO "JournalRankings" ({', '.join(f'"{c}"' for c in RANKING_COLUMNS)})
                        VALUES ({', '.join(['%s'] * len(RANKING_COLUMNS))})''',
                    [a[c] for c in RANKING_COLUMNS],
                )
                cur.execute(
                    '''UPDATE "JournalRankingsArchive" SET "RevertedAt" = now() WHERE "ArchiveID" = %s''',
                    (a['ArchiveID'],),
                )
                conn.commit()
            n_restored += 1
            log_entries.append({'action': 'restored' if args.confirm else 'would_restore',
                                 'RankingID': a['RankingID']})
    finally:
        with open(log_path, 'w', encoding='utf-8') as f:
            for entry in log_entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        cur.close()
        conn.close()

    print(f'\n{log_path}')
    if args.confirm:
        print(f'restored={n_restored}, skipped_rankingid_conflict={n_skipped_conflict}')
    else:
        print(f'[DRY RUN] would_restore={n_restored}, would_skip_rankingid_conflict={n_skipped_conflict}')
        print('Pass --confirm to write.')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target-test', action='store_true',
                     help='Force ::1:5433/litrix_mt_test regardless of DATABASE_URL/.env')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_archive = sub.add_parser('archive')
    p_archive.add_argument('--apply', dest='do_apply', action='store_true')
    p_archive.add_argument('--confirm', action='store_true')
    p_archive.add_argument('--run-id')
    p_archive.set_defaults(func=cmd_archive)

    p_revert = sub.add_parser('revert')
    p_revert.add_argument('run_id')
    p_revert.add_argument('--confirm', action='store_true')
    p_revert.set_defaults(func=cmd_revert)

    args = ap.parse_args()
    if args.target_test:
        print('Target DB host: ::1 (--target-test)')
    else:
        print(f'Target DB host: {resolve_host(os.environ.get("DATABASE_URL"))}')
    if args.cmd == 'archive' and args.confirm and not args.do_apply:
        print('--confirm requires --apply.')
        sys.exit(1)
    args.func(args)


if __name__ == '__main__':
    main()
