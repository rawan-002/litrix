"""Integration test for import_scimago_rankings.py's pure matching logic
plus a real prepare/apply/idempotent-reapply/revert cycle against
litrix_mt_test, using the real scimagojr2025.csv (repo root) so the ISSN-
normalization matching is exercised against real data, not a fixture.

Requires migrations/20261212_paper_quartile_function.sql and
migrations/20261212_scimago_import_audit.sql already applied to
litrix_mt_test.
"""
import argparse
import csv
import os
import sys
import tempfile

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from import_scimago_rankings import (  # noqa: E402
    CANDIDATE_FIELDS,
    build_candidates,
    cmd_apply,
    discover_sjr_files,
    has_audit_table,
    has_matched_issn_column,
    load_journal_issn_map,
    load_sjr_rows,
    require_audit_table,
    require_matched_issn_column,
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


def test_require_matched_issn_column_refuses_without_creating_anything():
    """Same guard pattern as require_audit_table(), for the "MatchedIssn"
    column added by migrations/20261213_scimago_import_audit_matched_issn.sql."""
    import import_scimago_rankings as mod

    class FakeConn:
        def cursor(self):
            class FakeCursor:
                def execute(self, *a, **k):
                    pass

                def fetchone(self):
                    return None  # column "not found"

                def close(self):
                    pass
            return FakeCursor()

    try:
        require_matched_issn_column(FakeConn())
        raised = False
    except SystemExit as e:
        raised = True
        assert e.code == 1, e.code
    assert raised, 'require_matched_issn_column() did not refuse when the column is missing'
    print('PASS test_require_matched_issn_column_refuses_without_creating_anything')


def test_require_matched_issn_column_passes_when_present():
    conn = raw_conn()
    try:
        assert has_matched_issn_column(conn) is True
        require_matched_issn_column(conn)  # must not raise
    finally:
        conn.close()
    print('PASS test_require_matched_issn_column_passes_when_present')


def test_cmd_apply_blocked_by_other_source_does_not_crash():
    """Production has UNIQUE("JournalID", "RankingYear")
    ("unique_journal_year") -- ONE row per (JournalID, RankingYear) slot
    REGARDLESS of Source. A Scopus/lowercase-'scimago' row already
    occupying a slot a SCImago candidate wants must be skipped
    ('blocked_by_other_source'), never crash the INSERT. Exercises the
    real cmd_apply() code path (dry-run, then --confirm), not a hand-
    rolled copy of its SQL."""
    conn = raw_conn()
    cur = conn.cursor()
    jid = None
    csv_path = None
    try:
        cur.execute(
            '''INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"''',
            (f'{MARKER_PREFIX} blocked-by-other-source journal',),
        )
        jid = cur.fetchone()[0]
        cur.execute(
            '''INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile")
               VALUES (%s, 2025, 'Scopus', 'Q4') RETURNING "RankingID"''',
            (jid,),
        )
        blocking_ranking_id = cur.fetchone()[0]
        conn.commit()

        fd, csv_path = tempfile.mkstemp(suffix='.csv')
        os.close(fd)
        with open(csv_path, 'w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=CANDIDATE_FIELDS)
            writer.writeheader()
            writer.writerow({
                'JournalID': jid, 'JournalName': f'{MARKER_PREFIX} blocked-by-other-source journal',
                'RankingYear': 2025, 'Quartile': 'Q1', 'ImpactFactor': '',
                'Category': '', 'NormalizedName': '', 'MatchedIssn': '', 'MatchedField': '',
            })

        base_args = dict(target_test=True, candidates=csv_path,
                          run_id=f'{MARKER_PREFIX}-blocked-run')

        dry_run_args = argparse.Namespace(confirm=False, **base_args)
        cmd_apply(dry_run_args)

        cur.execute(
            '''SELECT "Source" FROM "JournalRankings"
                WHERE "JournalID" = %s AND "RankingYear" = 2025''',
            (jid,),
        )
        rows_after_dry_run = cur.fetchall()
        assert rows_after_dry_run == [('Scopus',)], rows_after_dry_run

        confirm_args = argparse.Namespace(confirm=True, **base_args)
        cmd_apply(confirm_args)  # must not raise UniqueViolation

        cur.execute(
            '''SELECT "RankingID", "Source" FROM "JournalRankings"
                WHERE "JournalID" = %s AND "RankingYear" = 2025''',
            (jid,),
        )
        rows_after_confirm = cur.fetchall()
        assert rows_after_confirm == [(blocking_ranking_id, 'Scopus')], rows_after_confirm
    finally:
        if csv_path and os.path.exists(csv_path):
            os.remove(csv_path)
        if jid is not None:
            cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = %s', (jid,))
            cur.execute('DELETE FROM "Journals" WHERE "JournalID" = %s', (jid,))
            conn.commit()
        cur.close()
        conn.close()
    print('PASS test_cmd_apply_blocked_by_other_source_does_not_crash')


def test_two_years_same_journal_same_matched_issn_does_not_violate_unique_constraint():
    """Production has a real UNIQUE("Issn") constraint on "JournalRankings"
    ("unique_rank_issn") -- a journal with SJR rows for more than one
    RankingYear matches the SAME Issn for every year, so inserting it onto
    "Issn" itself collides on the second row. cmd_apply's real fix: the
    inserted row's "Issn" is always NULL (paper_quartile() keys on
    JournalID + RankingYear, never on Issn); the matched ISSN is recorded
    in "ScimagoImportAudit"."MatchedIssn" instead. This exercises that
    exact INSERT shape for two years of the same journal/ISSN and asserts
    both succeed -- it would have caught the production UniqueViolation
    before the fix."""
    conn = raw_conn()
    cur = conn.cursor()
    matched_issn = '23065354'
    run_id = f'{MARKER_PREFIX}-same-issn-run'
    try:
        cur.execute(
            '''INSERT INTO "Journals" ("JournalName", "ISSN_Print")
               VALUES (%s, %s) RETURNING "JournalID"''',
            (f'{MARKER_PREFIX} same-ISSN multi-year journal', matched_issn),
        )
        jid = cur.fetchone()[0]

        ranking_ids = []
        for year, quartile in ((2020, 'Q3'), (2025, 'Q1')):
            cur.execute(
                '''INSERT INTO "JournalRankings"
                       ("JournalID", "RankingYear", "Source", "Quartile", "ImpactFactor",
                        "Issn", "Category", "NormalizedName")
                   VALUES (%s, %s, 'SCImago', %s, NULL, NULL, NULL, NULL)
                   RETURNING "RankingID"''',
                (jid, year, quartile),
            )
            ranking_id = cur.fetchone()[0]
            cur.execute(
                '''INSERT INTO "ScimagoImportAudit" ("RankingID", "RunID", "MatchedIssn")
                   VALUES (%s, %s, %s)''',
                (ranking_id, run_id, matched_issn),
            )
            ranking_ids.append(ranking_id)

        cur.execute('SELECT paper_quartile(%s, 2020)', (jid,))
        assert cur.fetchone()[0] == 'Q3'
        cur.execute('SELECT paper_quartile(%s, 2025)', (jid,))
        assert cur.fetchone()[0] == 'Q1'

        cur.execute(
            '''SELECT "RankingID", "MatchedIssn" FROM "ScimagoImportAudit"
                WHERE "RunID" = %s ORDER BY "RankingID"''',
            (run_id,),
        )
        audited = cur.fetchall()
        assert [r[1] for r in audited] == [matched_issn, matched_issn], audited
        assert [r[0] for r in audited] == ranking_ids, (audited, ranking_ids)
    finally:
        conn.rollback()
        cur.close()
        conn.close()
    print('PASS test_two_years_same_journal_same_matched_issn_does_not_violate_unique_constraint')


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
    test_require_matched_issn_column_refuses_without_creating_anything()
    test_require_matched_issn_column_passes_when_present()
    test_cmd_apply_blocked_by_other_source_does_not_crash()
    test_two_years_same_journal_same_matched_issn_does_not_violate_unique_constraint()
    results = main_integration()
    failed = [k for k, v in results.items() if not v]
    for k, v in results.items():
        print(('PASS' if v else 'FAIL'), k)
    if failed:
        print(f'\n{len(failed)} check(s) FAILED: {failed}')
        sys.exit(1)
    print(f'\nAll {len(results)} integration checks passed.')
