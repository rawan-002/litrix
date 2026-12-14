# 2026-12-13 -- real-DB tests for apply_journal_merge.py's apply_fix()/
# revert_fix(), exercised against actual "Journals"/"JournalRankings"/
# "ResearchPaper"/"JournalMergeAudit" rows. No network calls at all.
#
# How to run this file:
#   cd backend
#   python test_apply_journal_merge.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Requires
# migrations/20261213_journal_merge_audit.sql already applied to that DB.
import csv
import json
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_journal_merge import apply_fix, revert_fix  # noqa: E402

TABLES = ["Journals", "JournalRankings", "ResearchPaper", "JournalMergeAudit", "ISSN_Mapping"]
MARKER_PREFIX = "[TEST-JOURNALMERGE]"

CSV_FIELDS = ['GroupID', 'GroupSource', 'SurvivorJournalID', 'SurvivorJournalName',
              'MemberJournalID', 'MemberJournalName', 'MemberPaperCount',
              'MemberRankingYears', 'MovableRankingYears', 'OverlappingRankingYears']


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def snapshot_counts(conn):
    cur = conn.cursor()
    out = {}
    for t in TABLES:
        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = cur.fetchone()[0]
    cur.close()
    return out


def write_csv(rows):
    f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False, encoding='utf-8', newline='')
    writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    f.close()
    return f.name


def merge_row(survivor_id, member_id):
    return {'GroupID': 1, 'GroupSource': 'issn', 'SurvivorJournalID': survivor_id,
            'SurvivorJournalName': '', 'MemberJournalID': member_id, 'MemberJournalName': '',
            'MemberPaperCount': 0, 'MemberRankingYears': '', 'MovableRankingYears': '',
            'OverlappingRankingYears': ''}


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


class PureFunctionTests(unittest.TestCase):
    def test_placeholder_no_pure_functions(self):
        self.assertTrue(True)


def main_integration():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_journal_ids, created_paper_ids = [], []
    csv_paths = []

    def create_journal(name):
        cur.execute('INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"',
                    (f'{MARKER_PREFIX} {name}',))
        jid = cur.fetchone()[0]
        created_journal_ids.append(jid)
        conn.commit()
        return jid

    def add_ranking(jid, year, source='SCImago', quartile='Q1'):
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile") '
            'VALUES (%s, %s, %s, %s)', (jid, year, source, quartile))
        conn.commit()

    def add_paper(jid, doi_suffix):
        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "AffiliationVerified") '
            'VALUES (%s, %s, %s, %s) RETURNING "PaperID"',
            (f'{MARKER_PREFIX} paper {doi_suffix}', f'10.9999/journalmerge-test-{doi_suffix}', jid, True))
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        conn.commit()
        return pid

    def journal_state(jid):
        cur.execute('SELECT "MergedIntoJournalID" FROM "Journals" WHERE "JournalID" = %s', (jid,))
        return cur.fetchone()[0]

    def ranking_years(jid):
        cur.execute('SELECT "RankingYear" FROM "JournalRankings" WHERE "JournalID" = %s', (jid,))
        return {r[0] for r in cur.fetchall()}

    def paper_journal(pid):
        cur.execute('SELECT "JournalID" FROM "ResearchPaper" WHERE "PaperID" = %s', (pid,))
        return cur.fetchone()[0]

    def ranking_id(jid, year):
        cur.execute('SELECT "RankingID" FROM "JournalRankings" WHERE "JournalID" = %s AND "RankingYear" = %s',
                    (jid, year))
        r = cur.fetchone()
        return r[0] if r else None

    def issn_mapping_ranking_id(issn):
        cur.execute('SELECT "RankingID" FROM "ISSN_Mapping" WHERE "ISSN" = %s', (issn,))
        r = cur.fetchone()
        return r[0] if r else None

    def audit_for(member_id):
        cur.execute(
            'SELECT "MergeAuditID", "RunID", "MemberJournalID", "SurvivorJournalID", '
            '"RepointedPaperIds", "MovedRankingIds", "ArchivedRankings", "RevertedAt", '
            '"RepointedIssnMappings" '
            'FROM "JournalMergeAudit" WHERE "MemberJournalID" = %s', (member_id,))
        return cur.fetchall()

    results = {}

    # --- T1: dry run -- no DB change, would_merge counted ---
    survivor1 = create_journal('Survivor 1')
    member1 = create_journal('Member 1')
    add_ranking(survivor1, 2020, 'SCImago', 'Q2')
    add_ranking(member1, 2020, 'Scopus', 'Q4')   # overlaps survivor's 2020 -> must archive
    add_ranking(member1, 2021, 'SCImago', 'Q3')  # does not overlap -> movable
    paper1 = add_paper(member1, 't1')

    csv1 = write_csv([merge_row(survivor1, member1)])
    csv_paths.append(csv1)
    with devnull_log() as log:
        counts1, run1 = apply_fix(conn, csv1, False, log)
    results['t1_dry_run_no_change'] = (
        counts1.get('would_merge') == 1
        and journal_state(member1) is None
        and paper_journal(paper1) == member1
        and ranking_years(member1) == {2020, 2021}
    )

    # --- T2: happy path apply -- papers repointed, movable ranking moved,
    # overlapping ranking archived, member stamped ---
    with devnull_log() as log:
        counts2, run2 = apply_fix(conn, csv1, True, log)
    audit2 = audit_for(member1)
    results['t2_applied'] = (
        counts2.get('merged') == 1
        and journal_state(member1) == survivor1
        and paper_journal(paper1) == survivor1
        and ranking_years(member1) == set()          # both years left the member
        and ranking_years(survivor1) == {2020, 2021}  # 2021 moved in; 2020 was already there
        and len(audit2) == 1 and audit2[0][7] is None
        and audit2[0][4] == [paper1]
    )
    raw_archived = audit2[0][6] if audit2 else []
    archived_list = json.loads(raw_archived) if isinstance(raw_archived, str) else raw_archived
    results['t2_archived_ranking_captured'] = (
        len(archived_list) == 1 and archived_list[0]['RankingYear'] == 2020
        and archived_list[0]['Source'] == 'Scopus'
    )

    # --- T3: re-applying the same CSV is a no-op (already merged) ---
    with devnull_log() as log:
        counts3, run3 = apply_fix(conn, csv1, True, log)
    results['t3_reapply_skipped_already_merged'] = (
        counts3.get('skipped_already_merged') == 1 and counts3.get('merged', 0) == 0
    )

    # --- T4: refuses when the proposed survivor is itself already merged
    # into something else (stale CSV) ---
    other_survivor = create_journal('Other Survivor')
    cur.execute('UPDATE "Journals" SET "MergedIntoJournalID" = %s WHERE "JournalID" = %s',
                (other_survivor, survivor1))
    conn.commit()
    member4 = create_journal('Member 4')
    csv4 = write_csv([merge_row(survivor1, member4)])
    csv_paths.append(csv4)
    with devnull_log() as log:
        counts4, run4 = apply_fix(conn, csv4, True, log)
    results['t4_survivor_itself_merged_refused'] = (
        counts4.get('skipped_survivor_itself_merged') == 1 and journal_state(member4) is None
    )
    cur.execute('UPDATE "Journals" SET "MergedIntoJournalID" = NULL WHERE "JournalID" = %s', (survivor1,))
    conn.commit()

    # --- T5: revert restores papers/rankings and clears the stamp ---
    with devnull_log() as log:
        counts5 = revert_fix(conn, True, run2, [member1], log)
    audit5 = audit_for(member1)
    results['t5_revert_restores_prior_state'] = (
        counts5.get('reverted') == 1
        and journal_state(member1) is None
        and paper_journal(paper1) == member1
        and ranking_years(member1) == {2020, 2021}
        and ranking_years(survivor1) == {2020}
        and len(audit5) == 1 and audit5[0][7] is not None
    )

    # --- T6: revert dry run makes no change ---
    with devnull_log() as log:
        counts6a, run6 = apply_fix(conn, csv1, True, log)  # re-apply for this test
    with devnull_log() as log:
        counts6 = revert_fix(conn, False, run6, [member1], log)
    results['t6_revert_dry_run_no_change'] = (
        counts6a.get('merged') == 1 and counts6.get('would_revert') == 1
        and journal_state(member1) == survivor1
    )

    # --- T7: revert is scoped to the marker -- skipped when the member's
    # MergedIntoJournalID has since been changed by something else ---
    elsewhere = create_journal('Elsewhere')
    cur.execute('UPDATE "Journals" SET "MergedIntoJournalID" = %s WHERE "JournalID" = %s',
                (elsewhere, member1))
    conn.commit()
    with devnull_log() as log:
        counts7 = revert_fix(conn, True, run6, [member1], log)
    results['t7_revert_scoped_to_marker'] = (
        counts7.get('skipped_marker_changed') == 1 and counts7.get('reverted', 0) == 0
        and journal_state(member1) == elsewhere
    )
    cur.execute('UPDATE "Journals" SET "MergedIntoJournalID" = NULL WHERE "JournalID" = %s', (member1,))
    conn.commit()

    # --- T8: ISSN_Mapping FK regression -- the exact shape that broke the
    # 2026-12-13 production run (RankingID 24230/12876/21920/20728 each hit
    # "ISSN_Mapping_RankingID_fkey" on this exact DELETE). An ISSN_Mapping
    # row points at the member's OVERLAPPING ranking row -- merge must
    # repoint it to the survivor's same-year row instead of crashing on the
    # DELETE, record the repoint in JournalMergeAudit, and repoint it back
    # on revert. ---
    survivor8 = create_journal('Survivor 8')
    member8 = create_journal('Member 8')
    add_ranking(survivor8, 2019, 'SCImago', 'Q1')
    add_ranking(member8, 2019, 'Scopus', 'Q3')  # same year as survivor's -> overlap/archive
    member8_old_ranking_id = ranking_id(member8, 2019)
    test_issn = f'{MARKER_PREFIX}-ISSN-8'
    cur.execute('INSERT INTO "ISSN_Mapping" ("ISSN", "RankingID") VALUES (%s, %s)',
                (test_issn, member8_old_ranking_id))
    conn.commit()

    csv8 = write_csv([merge_row(survivor8, member8)])
    csv_paths.append(csv8)
    with devnull_log() as log:
        counts8, run8 = apply_fix(conn, csv8, True, log)
    survivor8_ranking_id = ranking_id(survivor8, 2019)
    audit8 = audit_for(member8)
    repointed8_raw = audit8[0][8] if audit8 else []
    repointed8 = json.loads(repointed8_raw) if isinstance(repointed8_raw, str) else repointed8_raw
    results['t8_merge_repoints_issn_mapping_instead_of_crashing'] = (
        counts8.get('merged') == 1
        and counts8.get('error', 0) == 0
        and issn_mapping_ranking_id(test_issn) == survivor8_ranking_id
        and len(repointed8) == 1
        and repointed8[0]['ISSN'] == test_issn
        and repointed8[0]['OldRankingID'] == member8_old_ranking_id
        and repointed8[0]['NewRankingID'] == survivor8_ranking_id
    )

    with devnull_log() as log:
        counts8r = revert_fix(conn, True, run8, [member8], log)
    results['t8_revert_repoints_issn_mapping_back'] = (
        counts8r.get('reverted') == 1
        and issn_mapping_ranking_id(test_issn) == member8_old_ranking_id
        and ranking_id(member8, 2019) == member8_old_ranking_id
    )

    cur.execute('DELETE FROM "ISSN_Mapping" WHERE "ISSN" = %s', (test_issn,))
    conn.commit()

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only.
    all_journal_ids = created_journal_ids + [other_survivor, elsewhere]
    cur.execute('DELETE FROM "JournalMergeAudit" WHERE "MemberJournalID" = ANY(%s)', (all_journal_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = ANY(%s)', (all_journal_ids,))
    cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', (all_journal_ids,))
    conn.commit()
    for path in csv_paths:
        try:
            os.remove(path)
        except OSError:
            pass

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER (should equal BEFORE) ===")
    counts_match = True
    for t in TABLES:
        ok = after[t] == before[t]
        counts_match = counts_match and ok
        print(f"  {t}: {after[t]} ({'OK' if ok else 'MISMATCH vs ' + str(before[t])})")

    cur.close()
    conn.close()

    verdict = all_pass and counts_match
    print(f"\nVERDICT: {'APPLY_JOURNAL_MERGE TESTS PASSED' if verdict else 'FAILED'}")
    return verdict


if __name__ == '__main__':
    pure_suite = unittest.TestLoader().loadTestsFromTestCase(PureFunctionTests)
    pure_result = unittest.TextTestRunner(verbosity=2).run(pure_suite)
    integration_ok = main_integration()
    sys.exit(0 if (pure_result.wasSuccessful() and integration_ok) else 1)
