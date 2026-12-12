"""Integration test for apply_archive_non_scimago_rankings.py against
litrix_mt_test. Everything runs inside one transaction rolled back at the
end, so it never leaves scratch data behind.

Requires migrations/20261212_journal_rankings_archive.sql and
migrations/20261212_paper_quartile_function.sql already applied to
litrix_mt_test.
"""
import os
import sys

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MARKER_PREFIX = '[TEST-ARCHIVE]'
RANKING_COLUMNS = [
    'RankingID', 'JournalID', 'RankingYear', 'Source', 'Quartile',
    'ImpactFactor', 'Issn', 'Category', 'NormalizedName',
]


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def main():
    conn = raw_conn()
    cur = conn.cursor()
    results = {}
    run_id = f'{MARKER_PREFIX}-run'

    try:
        cur.execute(
            '''INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"''',
            (f'{MARKER_PREFIX} Journal',),
        )
        jid = cur.fetchone()[0]

        cur.execute(
            '''INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile")
               VALUES (%s, 2025, 'SCImago', 'Q1'),
                      (%s, 2025, 'Scopus', 'Q4'),
                      (%s, 2026, 'scimago', 'Q2')
               RETURNING "RankingID", "Source"''',
            (jid, jid, jid),
        )
        inserted = {source: rid for rid, source in cur.fetchall()}

        # Archive step (inlined -- same SQL the tool's cmd_archive runs --
        # so this test doesn't need to shell out or re-parse argparse).
        cur.execute('''SELECT * FROM "JournalRankings" WHERE "JournalID" = %s
                          AND "Source" IS DISTINCT FROM 'SCImago' ''', (jid,))
        import psycopg2.extras
        cur2 = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur2.execute('''SELECT * FROM "JournalRankings" WHERE "JournalID" = %s
                           AND "Source" IS DISTINCT FROM 'SCImago' ''', (jid,))
        to_archive = cur2.fetchall()
        results['t1_found_exactly_scopus_and_lowercase_scimago'] = (
            {r['Source'] for r in to_archive} == {'Scopus', 'scimago'}
        )

        for r in to_archive:
            cur.execute(
                f'''INSERT INTO "JournalRankingsArchive"
                        ({', '.join(f'"{c}"' for c in RANKING_COLUMNS)}, "ArchiveRunID")
                    VALUES ({', '.join(['%s'] * len(RANKING_COLUMNS))}, %s)''',
                [r[c] for c in RANKING_COLUMNS] + [run_id],
            )
        cur.execute('''DELETE FROM "JournalRankings" WHERE "JournalID" = %s
                          AND "Source" IS DISTINCT FROM 'SCImago' ''', (jid,))

        cur.execute('SELECT "Source" FROM "JournalRankings" WHERE "JournalID" = %s', (jid,))
        remaining = [row[0] for row in cur.fetchall()]
        results['t2_only_scimago_remains_live'] = (remaining == ['SCImago'])

        cur.execute('SELECT paper_quartile(%s, 2025)', (jid,))
        results['t3_paper_quartile_unaffected'] = (cur.fetchone()[0] == 'Q1')

        cur.execute(
            '''SELECT count(*) FROM "JournalRankingsArchive"
                WHERE "JournalID" = %s AND "ArchiveRunID" = %s''',
            (jid, run_id),
        )
        results['t4_both_archived'] = (cur.fetchone()[0] == 2)

        # Revert step.
        cur2.execute(
            '''SELECT * FROM "JournalRankingsArchive"
                WHERE "ArchiveRunID" = %s AND "RevertedAt" IS NULL''',
            (run_id,),
        )
        archived_rows = cur2.fetchall()
        for a in archived_rows:
            cur.execute(
                f'''INSERT INTO "JournalRankings" ({', '.join(f'"{c}"' for c in RANKING_COLUMNS)})
                    VALUES ({', '.join(['%s'] * len(RANKING_COLUMNS))})''',
                [a[c] for c in RANKING_COLUMNS],
            )
            cur.execute(
                '''UPDATE "JournalRankingsArchive" SET "RevertedAt" = now() WHERE "ArchiveID" = %s''',
                (a['ArchiveID'],),
            )

        cur.execute(
            '''SELECT "RankingID" FROM "JournalRankings" WHERE "JournalID" = %s ORDER BY "RankingID"''',
            (jid,),
        )
        restored_ids = {row[0] for row in cur.fetchall()}
        results['t5_revert_restores_original_rankingids'] = (
            restored_ids == set(inserted.values())
        )

    finally:
        conn.rollback()
        cur.close()
        conn.close()

    return results


if __name__ == '__main__':
    results = main()
    failed = [k for k, v in results.items() if not v]
    for k, v in results.items():
        print(('PASS' if v else 'FAIL'), k)
    if failed:
        print(f'\n{len(failed)} check(s) FAILED: {failed}')
        sys.exit(1)
    print(f'\nAll {len(results)} checks passed.')
