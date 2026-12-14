# 2026-12-14 -- real-DB tests for apply_duplicate_exclusion.py's
# apply_fix()/revert_fix(), exercised against actual "ResearchPaper"/
# "Authors"/"ExternalAuthors"/"DuplicateExclusionAudit" rows. No network
# calls at all.
#
# How to run this file:
#   cd backend
#   python test_apply_duplicate_exclusion.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Requires
# migrations/20261214_duplicate_exclusion_audit.sql already applied to
# that DB.
import csv
import json
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_duplicate_exclusion import apply_fix, current_citations, normalize_name, revert_fix  # noqa: E402

TABLES = ["ResearchPaper", "Authors", "ExternalAuthors", "DuplicateExclusionAudit"]

CSV_FIELDS = ['ProposedSurvivorPaperID', 'ProposedLoserPaperID']

# Reserved PaperID block for this file's fixtures -- never used by any
# other test/fixture in this repo (same convention as audit_duplicate_
# papers.py's own test reproductions using 9456xx).
BASE_ID = 945800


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


def pair_row(survivor_id, loser_id):
    return {'ProposedSurvivorPaperID': survivor_id, 'ProposedLoserPaperID': loser_id}


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


class PureFunctionTests(unittest.TestCase):
    def test_normalize_name_case_and_whitespace_insensitive(self):
        self.assertEqual(normalize_name('  A.  Shared   Author '), 'a. shared author')
        self.assertEqual(normalize_name('A. SHARED AUTHOR'), normalize_name('a. shared author'))

    def test_normalize_name_none_and_empty_safe(self):
        self.assertEqual(normalize_name(None), '')
        self.assertEqual(normalize_name(''), '')

    def test_current_citations_prefers_cited_by_value(self):
        self.assertEqual(current_citations({'cited_by': {'value': 7}, 'cited_by_count': 99}), 7)

    def test_current_citations_falls_back_to_cited_by_count(self):
        self.assertEqual(current_citations({'cited_by_count': 3}), 3)

    def test_current_citations_defaults_to_zero(self):
        self.assertEqual(current_citations({}), 0)
        self.assertEqual(current_citations({'cited_by': {}}), 0)


def main_integration():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_paper_ids = []
    csv_paths = []

    def add_paper(paper_id, title, citations, excluded_reason=None, affiliation_verified=None):
        cur.execute(
            'INSERT INTO "ResearchPaper" ("PaperID", "Title", "PubYear", "AffiliationVerified", '
            '"TenantID", "RawData_Log", "ExcludedReason") VALUES (%s, %s, 2021, %s, 1, %s, %s)',
            (paper_id, title, affiliation_verified, json.dumps({'cited_by': {'value': citations}}),
             excluded_reason),
        )
        created_paper_ids.append(paper_id)
        conn.commit()

    def add_author(paper_id, order, name, user_id=None):
        cur.execute(
            'INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "AuthorNameRaw") '
            'VALUES (%s, %s, %s, %s)', (user_id, paper_id, order, name))
        conn.commit()

    def add_external(paper_id, name):
        cur.execute(
            'INSERT INTO "ExternalAuthors" ("FullName", "Affiliation", "PaperID") VALUES (%s, %s, %s)',
            (name, 'Some Univ', paper_id))
        conn.commit()

    results = {}

    # --- Scenario 1: basic pair, author/external union with dedup, citations bump. ---
    surv, loser = BASE_ID, BASE_ID + 1
    add_paper(surv, 'Fixture Survivor 1', citations=5)
    add_paper(loser, 'Fixture Loser 1', citations=12)
    add_author(surv, 1, 'A. Shared Author')
    add_author(loser, 1, 'A. Shared Author')   # should be deduped (same normalized name)
    add_author(loser, 2, 'B. New Coauthor')     # should be added
    add_external(surv, 'C. External Shared')
    add_external(loser, 'C. External Shared')  # deduped
    add_external(loser, 'D. New External')     # added

    csv_path = write_csv([pair_row(surv, loser)])
    csv_paths.append(csv_path)

    with devnull_log() as log_fh:
        dry_counts, _ = apply_fix(conn, csv_path, do_write=False, log_fh=log_fh)
    results['scenario1_dry_run_is_noop'] = dry_counts.get('would_apply') == 1

    cur.execute('SELECT COUNT(*) FROM "Authors" WHERE "PaperID" = %s', (surv,))
    results['scenario1_dry_run_no_author_inserted'] = cur.fetchone()[0] == 1

    with devnull_log() as log_fh:
        write_counts, run_id1 = apply_fix(conn, csv_path, do_write=True, log_fh=log_fh)
    results['scenario1_applied'] = write_counts.get('excluded') == 1

    cur.execute('SELECT "AuthorNameRaw" FROM "Authors" WHERE "PaperID" = %s ORDER BY "AuthorOrder"', (surv,))
    survivor_author_names = [r[0] for r in cur.fetchall()]
    results['scenario1_authors_union_dedup'] = survivor_author_names == ['A. Shared Author', 'B. New Coauthor']

    cur.execute('SELECT "FullName" FROM "ExternalAuthors" WHERE "PaperID" = %s', (surv,))
    survivor_external_names = sorted(r[0] for r in cur.fetchall())
    results['scenario1_externals_union_dedup'] = survivor_external_names == ['C. External Shared', 'D. New External']

    cur.execute('SELECT "ExcludedReason", "DuplicateOfPaperID", "RawData_Log" FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))
    loser_reason, loser_dup_of, _ = cur.fetchone()
    results['scenario1_loser_excluded_correctly'] = (loser_reason == 'duplicate' and loser_dup_of == surv)

    cur.execute('SELECT "RawData_Log" FROM "ResearchPaper" WHERE "PaperID" = %s', (surv,))
    survivor_raw_log = cur.fetchone()[0]
    results['scenario1_citations_bumped_to_max'] = current_citations(survivor_raw_log) == 12

    # --- Scenario 2: idempotent re-run (same CSV, already applied). ---
    with devnull_log() as log_fh:
        rerun_counts, _ = apply_fix(conn, csv_path, do_write=True, log_fh=log_fh, run_id=run_id1)
    results['scenario2_idempotent_rerun_skips'] = rerun_counts.get('skipped_already_applied') == 1

    cur.execute('SELECT COUNT(*) FROM "Authors" WHERE "PaperID" = %s', (surv,))
    results['scenario2_no_duplicate_author_rows'] = cur.fetchone()[0] == 2

    # --- Scenario 3: revert restores everything exactly. ---
    with devnull_log() as log_fh:
        revert_counts = revert_fix(conn, do_write=True, run_id=run_id1, loser_paper_ids=None, log_fh=log_fh)
    results['scenario3_reverted'] = revert_counts.get('reverted') == 1

    cur.execute('SELECT "ExcludedReason", "DuplicateOfPaperID" FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))
    loser_reason_after, loser_dup_after = cur.fetchone()
    results['scenario3_loser_cleared'] = (loser_reason_after is None and loser_dup_after is None)

    cur.execute('SELECT "RawData_Log" FROM "ResearchPaper" WHERE "PaperID" = %s', (surv,))
    results['scenario3_citations_restored'] = current_citations(cur.fetchone()[0]) == 5

    cur.execute('SELECT "AuthorNameRaw" FROM "Authors" WHERE "PaperID" = %s', (surv,))
    results['scenario3_author_removed'] = [r[0] for r in cur.fetchall()] == ['A. Shared Author']

    cur.execute('SELECT "FullName" FROM "ExternalAuthors" WHERE "PaperID" = %s', (surv,))
    results['scenario3_external_removed'] = [r[0] for r in cur.fetchall()] == ['C. External Shared']

    # --- Scenario 4: transitivity -- A beats B beats C, pairs processed in any order. ---
    a, b, c = BASE_ID + 2, BASE_ID + 3, BASE_ID + 4
    add_paper(a, 'Fixture A (strongest)', citations=20)
    add_paper(b, 'Fixture B (middle)', citations=10)
    add_paper(c, 'Fixture C (weakest)', citations=1)
    csv_path2 = write_csv([pair_row(a, b), pair_row(a, c), pair_row(b, c)])
    csv_paths.append(csv_path2)

    with devnull_log() as log_fh:
        trans_counts, _ = apply_fix(conn, csv_path2, do_write=True, log_fh=log_fh)
    results['scenario4_two_real_exclusions'] = trans_counts.get('excluded') == 2
    # The (b, c) row is safely skipped either way: by the time it's
    # processed, c is already excluded (pointing at a, from the (a, c)
    # row) -- the loser-already-excluded check fires before the
    # survivor-itself-excluded check would. Either skip reason is the
    # correct, safe outcome; what matters is that it's NOT 'excluded'.
    chained_skip_reasons = {'skipped_survivor_itself_excluded', 'skipped_loser_already_excluded'}
    results['scenario4_chained_row_skipped'] = sum(
        trans_counts.get(r, 0) for r in chained_skip_reasons) == 1

    cur.execute('SELECT "ExcludedReason", "DuplicateOfPaperID" FROM "ResearchPaper" WHERE "PaperID" = %s', (b,))
    results['scenario4_b_points_at_a'] = cur.fetchone() == ('duplicate', a)
    cur.execute('SELECT "ExcludedReason", "DuplicateOfPaperID" FROM "ResearchPaper" WHERE "PaperID" = %s', (c,))
    results['scenario4_c_points_at_a_not_b'] = cur.fetchone() == ('duplicate', a)

    # --- Scenario 5: negative cases -- self-pair, not-found. ---
    csv_path3 = write_csv([pair_row(a, a), pair_row(999999999, 999999998)])
    csv_paths.append(csv_path3)
    with devnull_log() as log_fh:
        neg_counts, _ = apply_fix(conn, csv_path3, do_write=True, log_fh=log_fh)
    results['scenario5_self_pair_skipped'] = neg_counts.get('skipped_survivor_equals_loser') == 1
    results['scenario5_not_found_skipped'] = neg_counts.get('skipped_not_found') == 1

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only (everything this run created/touched).
    all_paper_ids = created_paper_ids
    cur.execute('DELETE FROM "DuplicateExclusionAudit" WHERE "SurvivorPaperID" = ANY(%s) OR "LoserPaperID" = ANY(%s)',
                (all_paper_ids, all_paper_ids))
    cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (all_paper_ids,))
    cur.execute('DELETE FROM "ExternalAuthors" WHERE "PaperID" = ANY(%s)', (all_paper_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (all_paper_ids,))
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
    print(f"\nVERDICT: {'APPLY_DUPLICATE_EXCLUSION TESTS PASSED' if verdict else 'FAILED'}")
    return verdict


if __name__ == '__main__':
    pure_suite = unittest.TestLoader().loadTestsFromTestCase(PureFunctionTests)
    pure_result = unittest.TextTestRunner(verbosity=2).run(pure_suite)
    integration_ok = main_integration()
    sys.exit(0 if (pure_result.wasSuccessful() and integration_ok) else 1)
