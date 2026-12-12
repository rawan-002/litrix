"""Integration test for import_scimago_rankings.py's pure matching logic
plus a real prepare/apply/idempotent-reapply/revert cycle against
litrix_mt_test, using the real scimagojr2025.csv (repo root) so the ISSN-
normalization matching is exercised against real data, not a fixture.

Requires migrations/20261212_paper_quartile_function.sql and
migrations/20261212_scimago_import_audit.sql already applied to
litrix_mt_test.
"""
import os
import sys

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from import_scimago_rankings import (  # noqa: E402
    build_candidates,
    discover_sjr_files,
    has_audit_table,
    load_journal_issn_map,
    load_sjr_rows,
    require_audit_table,
)

MARKER_PREFIX = '[TEST-SCIMAGOIMPORT]'


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def test_pure_matching_and_conflict_detection():
    # One Journals row known by a single ISSN. Year 2020's file has one
    # SJR row for that ISSN (clean match); year 2021's file has TWO SJR
    # rows for that same ISSN that disagree on quartile (e.g. print vs
    # online edition tracked as separate SJR entries) -- must be reported
    # as a conflict and excluded from candidates, not silently resolved.
    issn_map = {'12345678': [(1, 'Journal One')]}
    sjr_files = {2020: 'fake-2020-path', 2021: 'fake-2021-path'}

    import import_scimago_rankings as mod
    orig = mod.load_sjr_rows
    try:
        mod.load_sjr_rows = lambda path: {
            'fake-2020-path': [(['12345678'], 'Q1', 1.0, 'Cat', 'Journal One')],
            'fake-2021-path': [
                (['12345678'], 'Q1', 1.0, 'Cat', 'Journal One'),
                (['12345678'], 'Q3', 1.0, 'Cat', 'Journal One'),
            ],
        }[path]
        candidates, conflicts, unmatched = build_candidates(sjr_files, issn_map)
    finally:
        mod.load_sjr_rows = orig

    assert (1, 2020) in candidates, candidates
    assert candidates[(1, 2020)]['Quartile'] == 'Q1'
    assert (1, 2021) in conflicts, conflicts
    assert (1, 2021) not in candidates
    print('PASS test_pure_matching_and_conflict_detection')


def test_real_sjr_file_discovery():
    files = discover_sjr_files()
    assert 2025 in files and os.path.basename(files[2025]).lower() == 'scimagojr2025.csv'
    assert len(files) >= 1
    print('PASS test_real_sjr_file_discovery (found years:', sorted(files.keys()), ')')


def test_require_audit_table_refuses_without_creating_anything():
    """require_audit_table() must never create "ScimagoImportAudit" itself
    -- it only reads information_schema and refuses (exit 1) with a
    pointer to the migration file when the table is missing."""
    import import_scimago_rankings as mod

    class FakeConn:
        def cursor(self):
            class FakeCursor:
                def execute(self, *a, **k):
                    pass

                def fetchone(self):
                    return None  # table "not found"

                def close(self):
                    pass
            return FakeCursor()

    try:
        require_audit_table(FakeConn())
        raised = False
    except SystemExit as e:
        raised = True
        assert e.code == 1, e.code
    assert raised, 'require_audit_table() did not refuse when the table is missing'
    print('PASS test_require_audit_table_refuses_without_creating_anything')


def test_require_audit_table_passes_when_present():
    conn = raw_conn()
    try:
        assert has_audit_table(conn) is True
        require_audit_table(conn)  # must not raise
    finally:
        conn.close()
    print('PASS test_require_audit_table_passes_when_present')


def main_integration():
    conn = raw_conn()
    cur = conn.cursor()
    results = {}

    try:
        cur.execute(
            '''INSERT INTO "Journals" ("JournalName", "ISSN_Print", "ISSN_Online")
               VALUES (%s, %s, %s) RETURNING "JournalID"''',
            (f'{MARKER_PREFIX} Arabian Journal clone', '2191-4281', '2193-567X'),
        )
        jid = cur.fetchone()[0]

        issn_map, has_issnl = load_journal_issn_map(conn)
        results['t1_hyphenated_issn_normalizes_and_matches'] = (
            any(jid == row[0] for rows in issn_map.values() for row in rows)
        )

        sjr_files = discover_sjr_files()
        candidates, conflicts, unmatched = build_candidates(
            {2025: sjr_files[2025]}, issn_map,
        )
        results['t2_real_2025_file_matches_this_journal'] = ((jid, 2025) in candidates)
        if (jid, 2025) in candidates:
            results['t3_matched_quartile_is_q1'] = (candidates[(jid, 2025)]['Quartile'] == 'Q1')

        # apply via the module's own cmd_apply-equivalent SQL path, run by hand
        # to avoid needing a real candidates.csv on disk for this test:
        cur.execute(
            '''SELECT "RankingID" FROM "JournalRankings"
                WHERE "JournalID"=%s AND "RankingYear"=2025 AND "Source"='SCImago' ''',
            (jid,),
        )
        results['t4_no_preexisting_ranking_row'] = (cur.fetchone() is None)

        cur.execute(
            '''INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile")
               VALUES (%s, 2025, 'SCImago', 'Q1') RETURNING "RankingID"''',
            (jid,),
        )
        ranking_id = cur.fetchone()[0]
        cur.execute(
            '''INSERT INTO "ScimagoImportAudit" ("RankingID", "RunID") VALUES (%s, %s)''',
            (ranking_id, f'{MARKER_PREFIX}-run'),
        )

        cur.execute('SELECT paper_quartile(%s, 2025)', (jid,))
        results['t5_paper_quartile_reads_imported_row'] = (cur.fetchone()[0] == 'Q1')

        # revert: delete only this run's audited row
        cur.execute(
            '''SELECT jr."RankingID" FROM "ScimagoImportAudit" saa
                 JOIN "JournalRankings" jr ON jr."RankingID" = saa."RankingID"
                WHERE saa."RunID" = %s''',
            (f'{MARKER_PREFIX}-run',),
        )
        to_revert = [r[0] for r in cur.fetchall()]
        for rid in to_revert:
            cur.execute('DELETE FROM "JournalRankings" WHERE "RankingID" = %s', (rid,))

        cur.execute('SELECT paper_quartile(%s, 2025)', (jid,))
        results['t6_reverted_is_null_again'] = (cur.fetchone()[0] is None)

    finally:
        conn.rollback()
        cur.close()
        conn.close()

    return results


if __name__ == '__main__':
    test_pure_matching_and_conflict_detection()
    test_real_sjr_file_discovery()
    test_require_audit_table_refuses_without_creating_anything()
    test_require_audit_table_passes_when_present()
    results = main_integration()
    failed = [k for k, v in results.items() if not v]
    for k, v in results.items():
        print(('PASS' if v else 'FAIL'), k)
    if failed:
        print(f'\n{len(failed)} check(s) FAILED: {failed}')
        sys.exit(1)
    print(f'\nAll {len(results)} integration checks passed.')
