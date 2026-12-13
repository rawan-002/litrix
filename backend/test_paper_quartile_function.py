"""Integration test for paper_quartile(p_journal_id, p_pub_year), the
single choke-point SQL function from
migrations/20261212_paper_quartile_function.sql.

Requires that migration already applied to litrix_mt_test:
    python tools/run_migration.py migrations/20261212_paper_quartile_function.sql --target-test

Everything below runs inside one transaction that is rolled back at the
end, so it never leaves scratch data in litrix_mt_test.
"""
import os
import sys

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MARKER_PREFIX = '[TEST-PAPERQUARTILE]'


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def main():
    conn = raw_conn()
    cur = conn.cursor()
    results = {}

    try:
        cur.execute(
            '''INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"''',
            (f'{MARKER_PREFIX} Journal',),
        )
        jid = cur.fetchone()[0]

        # Production has UNIQUE("JournalID", "RankingYear") (unique_journal_year)
        # -- one "JournalRankings" row per year REGARDLESS of Source -- so the
        # Scopus/lowercase-scimago rows below each get their OWN year, never
        # the same year as a SCImago row for this journal.
        cur.execute(
            '''INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile")
               VALUES (%s, 2006, 'SCImago', 'Q3'),
                      (%s, 2007, 'Scopus',  'Q4'),
                      (%s, 2015, 'SCImago', 'Q2'),
                      (%s, 2016, 'scimago', 'Q1'),
                      (%s, 2025, 'SCImago', 'Q1')''',
            (jid, jid, jid, jid, jid),
        )

        cur.execute('SELECT paper_quartile(NULL, 2020)')
        results['t1_null_journal_is_null'] = (cur.fetchone()[0] is None)

        cur.execute('SELECT paper_quartile(%s, NULL)', (jid,))
        results['t2_null_year_is_null'] = (cur.fetchone()[0] is None)

        cur.execute('SELECT paper_quartile(%s, 1990)', (jid,))
        results['t3_before_2006_clamps_to_2006'] = (cur.fetchone()[0] == 'Q3')

        cur.execute('SELECT paper_quartile(%s, 2006)', (jid,))
        results['t4_exact_2006'] = (cur.fetchone()[0] == 'Q3')

        cur.execute('SELECT paper_quartile(%s, 2015)', (jid,))
        results['t5_exact_middle_year'] = (cur.fetchone()[0] == 'Q2')

        cur.execute('SELECT paper_quartile(%s, 2007)', (jid,))
        results['t6a_scopus_only_row_is_null_not_borrowed'] = (cur.fetchone()[0] is None)

        cur.execute('SELECT paper_quartile(%s, 2016)', (jid,))
        results['t6b_lowercase_scimago_only_row_is_null_not_borrowed'] = (cur.fetchone()[0] is None)

        cur.execute('SELECT paper_quartile(%s, 2025)', (jid,))
        results['t6c_exact_2025_scimago_row'] = (cur.fetchone()[0] == 'Q1')

        cur.execute('SELECT paper_quartile(%s, 2030)', (jid,))
        results['t7_after_2025_clamps_to_2025'] = (cur.fetchone()[0] == 'Q1')

        cur.execute(
            '''DELETE FROM "JournalRankings" WHERE "JournalID" = %s AND "Source" = 'SCImago' ''',
            (jid,),
        )
        cur.execute('SELECT paper_quartile(%s, 2020)', (jid,))
        row = cur.fetchone()
        results['t8_no_scimago_row_is_null_not_borrowed'] = (row[0] is None)

    finally:
        conn.rollback()
        cur.close()
        conn.close()

    failed = [k for k, v in results.items() if not v]
    for k, v in results.items():
        print(('PASS' if v else 'FAIL'), k)
    if failed:
        print(f'\n{len(failed)} check(s) FAILED: {failed}')
        sys.exit(1)
    print(f'\nAll {len(results)} checks passed.')


if __name__ == '__main__':
    main()
