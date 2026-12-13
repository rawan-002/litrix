# 2026-12-12 -- real-DB tests for apply_journal_rename_in_place.py's
# apply_fix()/revert_fix(), exercised against actual "Journals"/
# "JournalRenameAudit" rows. No network calls at all.
#
# How to run this file:
#   cd backend
#   python test_apply_journal_rename_in_place.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env (same
# convention as test_apply_preprint_doi_replacement.py/test_apply_book_
# verify_from_chapters.py -- NEVER read os.environ['DATABASE_URL'] for
# the connection itself). Requires migrations/
# 20261212_journal_rename_in_place.sql already applied to that DB.
import csv
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_journal_rename_in_place import apply_fix, revert_fix  # noqa: E402

TABLES = ["Journals", "JournalRenameAudit"]
MARKER_PREFIX = "[TEST-JOURNALRENAME]"

CSV_FIELDS = ['JournalID', 'CurrentName', 'ProposedName', 'ProposedIssnL', 'LinkedPaperCount']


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
    f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                     encoding='utf-8', newline='')
    writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    f.close()
    return f.name


def csv_row(journal_id, current_name, proposed_name, proposed_issn_l=''):
    return {'JournalID': journal_id, 'CurrentName': current_name, 'ProposedName': proposed_name,
            'ProposedIssnL': proposed_issn_l, 'LinkedPaperCount': 1}


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


class PureFunctionTests(unittest.TestCase):
    def test_placeholder_no_pure_functions(self):
        # apply_fix/revert_fix are both DB-only here (no pure helpers worth
        # unit-testing in isolation, unlike the apply_book_verify_from_
        # chapters.py sibling) -- kept for structural symmetry with that
        # file's PureFunctionTests class.
        self.assertTrue(True)


def main_integration():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_journal_ids = []

    def create_journal(name, issn_l=None):
        cur.execute(
            'INSERT INTO "Journals" ("JournalName", "IssnL") VALUES (%s, %s) RETURNING "JournalID"',
            (f'{MARKER_PREFIX} {name}', issn_l),
        )
        jid = cur.fetchone()[0]
        created_journal_ids.append(jid)
        conn.commit()
        return jid

    def journal_state(journal_id):
        cur.execute(
            'SELECT "JournalName", "IssnL" FROM "Journals" WHERE "JournalID" = %s',
            (journal_id,),
        )
        return cur.fetchone()

    def audit_for(journal_id):
        cur.execute(
            'SELECT "RenameAuditID", "OldName", "NewName", "OldIssnL", "NewIssnL", "RevertedAt" '
            'FROM "JournalRenameAudit" WHERE "JournalID" = %s',
            (journal_id,),
        )
        return cur.fetchall()

    results = {}
    csv_paths = []

    # --- T1: dry run -- no DB change, would_apply counted ---
    j1 = create_journal('Cureus 16 (9), 2024')
    clean1 = f'{MARKER_PREFIX} Cureus'
    csv1 = write_csv([csv_row(j1, f'{MARKER_PREFIX} Cureus 16 (9), 2024', clean1, '2168-8184')])
    csv_paths.append(csv1)
    with devnull_log() as log:
        counts1 = apply_fix(conn, csv1, False, log)
    state1 = journal_state(j1)
    results['t1_dry_run_no_change'] = (
        counts1['would_apply'] == 1 and counts1['applied'] == 0
        and state1[0] != clean1 and state1[1] is None
    )

    # --- T2: happy path apply -- renamed, ISSN-L stored, audit logged ---
    with devnull_log() as log:
        counts2 = apply_fix(conn, csv1, True, log)
    state2 = journal_state(j1)
    audit2 = audit_for(j1)
    results['t2_applied'] = (
        counts2['applied'] == 1
        and state2[0] == clean1 and state2[1] == '2168-8184'
        and len(audit2) == 1 and audit2[0][5] is None
    )

    # --- T3: re-applying the same CSV is a no-op (already renamed) ---
    with devnull_log() as log:
        counts3 = apply_fix(conn, csv1, True, log)
    results['t3_reapply_skipped_already_renamed'] = (
        counts3['skipped_already_renamed'] == 1 and counts3['applied'] == 0
    )

    # --- T4: a blank ProposedIssnL never blanks an existing IssnL ---
    j4 = create_journal('Bioengineering 9 (8), 368, 2022', issn_l='2306-5354')
    clean4 = f'{MARKER_PREFIX} Bioengineering'
    csv4 = write_csv([csv_row(j4, f'{MARKER_PREFIX} Bioengineering 9 (8), 368, 2022', clean4, '')])
    csv_paths.append(csv4)
    with devnull_log() as log:
        apply_fix(conn, csv4, True, log)
    state4 = journal_state(j4)
    results['t4_blank_issnl_proposal_keeps_existing'] = (
        state4[0] == clean4 and state4[1] == '2306-5354'
    )

    # --- T5: refuses the rename when the target name already exists on
    # a DIFFERENT Journals row -- reported as merge_candidate, row
    # untouched ---
    other_name = f'{MARKER_PREFIX} Lecture notes in computer science'
    j5a = create_journal('LNCS vol 1')
    j5b = create_journal('LNCS vol 2')
    cur.execute('UPDATE "Journals" SET "JournalName" = %s WHERE "JournalID" = %s', (other_name, j5a))
    conn.commit()
    csv5 = write_csv([csv_row(j5b, 'LNCS vol 2', other_name)])
    csv_paths.append(csv5)
    with devnull_log() as log:
        counts5 = apply_fix(conn, csv5, True, log)
    state5b = journal_state(j5b)
    results['t5_merge_candidate_refused'] = (
        counts5['merge_candidate'] == 1 and counts5['applied'] == 0
        and state5b[0] != other_name
    )

    # --- T6: revert restores the exact prior name/IssnL and marks the
    # audit row RevertedAt ---
    with devnull_log() as log:
        counts6 = revert_fix(conn, True, [j1], log)
    state6 = journal_state(j1)
    audit6 = audit_for(j1)
    results['t6_revert_restores_prior_state'] = (
        counts6['reverted'] == 1
        and state6[0] == f'{MARKER_PREFIX} Cureus 16 (9), 2024' and state6[1] is None
        and len(audit6) == 1 and audit6[0][5] is not None
    )

    # --- T7: revert dry run makes no change ---
    with devnull_log() as log:
        counts7a = apply_fix(conn, csv1, True, log)  # re-apply for this test
    with devnull_log() as log:
        counts7 = revert_fix(conn, False, [j1], log)
    state7 = journal_state(j1)
    results['t7_revert_dry_run_no_change'] = (
        counts7a['applied'] == 1 and counts7['would_revert'] == 1
        and state7[0] == clean1
    )

    # --- T8: revert is scoped to the marker -- skipped when the name
    # has since been changed by something else ---
    cur.execute('UPDATE "Journals" SET "JournalName" = %s WHERE "JournalID" = %s',
                (f'{MARKER_PREFIX} Renamed By Someone Else', j1))
    conn.commit()
    with devnull_log() as log:
        counts8 = revert_fix(conn, True, [j1], log)
    state8 = journal_state(j1)
    results['t8_revert_scoped_to_marker'] = (
        counts8['skipped_marker_changed'] == 1 and counts8['reverted'] == 0
        and state8[0] == f'{MARKER_PREFIX} Renamed By Someone Else'
    )

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only.
    cur.execute('DELETE FROM "JournalRenameAudit" WHERE "JournalID" = ANY(%s)', (created_journal_ids,))
    cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', (created_journal_ids,))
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
    print(f"\nVERDICT: {'APPLY_JOURNAL_RENAME_IN_PLACE TESTS PASSED' if verdict else 'FAILED'}")
    return verdict


if __name__ == '__main__':
    pure_suite = unittest.TestLoader().loadTestsFromTestCase(PureFunctionTests)
    pure_result = unittest.TextTestRunner(verbosity=2).run(pure_suite)
    integration_ok = main_integration()
    sys.exit(0 if (pure_result.wasSuccessful() and integration_ok) else 1)
