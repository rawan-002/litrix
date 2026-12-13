# 2026-12-12 -- real-DB tests for apply_book_verify_from_chapters.py's
# apply_fix()/revert_fix(), exercised against actual "ResearchPaper"/
# "BookVerifyFromChaptersAudit" rows. No network calls at all (this
# script never touches Crossref -- see its own module docstring).
#
# How to run this file:
#   cd backend
#   python test_apply_book_verify_from_chapters.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env (same
# convention as test_apply_preprint_doi_replacement.py/test_apply_wrong_
# doi_fix.py -- NEVER read os.environ['DATABASE_URL'] for the connection
# itself, since importing apply_book_verify_from_chapters.py triggers
# litrix_db's module-level load_dotenv(), which can silently populate
# that var from the repo-root .env). Requires migrations/
# 20261212_book_verify_from_chapters_audit.sql already applied to that DB.
import csv
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_book_verify_from_chapters import (  # noqa: E402
    apply_fix,
    parse_paper_id_list,
    revert_fix,
    stale_basis_chapters,
    VERIFICATION_SOURCE,
)

TABLES = ["ResearchPaper", "BookVerifyFromChaptersAudit"]
MARKER_DOI_PREFIX = "10.9999/test-bookverify-"
MARKER_TITLE = "[TEST-BOOKVERIFY]"

CSV_FIELDS = ['BookPaperID', 'BookDOI', 'ProposedAffiliationVerified',
              'BasisChapterPaperIDs', 'SharedAuthorUserIDs', 'Reason']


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


def csv_row(book_paper_id, book_doi, basis_chapter_paper_ids, shared_author_user_ids='7'):
    return {
        'BookPaperID': book_paper_id, 'BookDOI': book_doi, 'ProposedAffiliationVerified': True,
        'BasisChapterPaperIDs': '; '.join(str(x) for x in basis_chapter_paper_ids),
        'SharedAuthorUserIDs': shared_author_user_ids, 'Reason': 'verified_via_identical_chapter_authors',
    }


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


class PureFunctionTests(unittest.TestCase):
    def test_parse_paper_id_list(self):
        self.assertEqual(parse_paper_id_list('5599; 5602; 5603'), [5599, 5602, 5603])
        self.assertEqual(parse_paper_id_list(''), [])
        self.assertEqual(parse_paper_id_list(None), [])

    def test_stale_basis_chapters(self):
        states = {1: {'AffiliationVerified': True, 'ExcludedReason': None}}
        self.assertEqual(stale_basis_chapters([1, 2], states), [2])  # 2 missing
        self.assertEqual(stale_basis_chapters([1], states), [])
        states[1]['ExcludedReason'] = 'editor_not_author'
        self.assertEqual(stale_basis_chapters([1], states), [1])


def main_integration():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_paper_ids = []

    def create_paper(doi, title, affiliation_verified, excluded_reason=None):
        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "AffiliationVerified", "ExcludedReason") '
            'VALUES (%s, %s, %s, %s) RETURNING "PaperID"',
            (f'{MARKER_TITLE} {title}', doi, affiliation_verified, excluded_reason),
        )
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        conn.commit()
        return pid

    def book_state(paper_id):
        cur.execute(
            'SELECT "AffiliationVerified", "VerificationSource", "ExcludedReason" '
            'FROM "ResearchPaper" WHERE "PaperID" = %s',
            (paper_id,),
        )
        return cur.fetchone()

    def audit_for(paper_id):
        cur.execute(
            'SELECT "BookVerifyAuditID", "PreviousAffiliationVerified", "PreviousVerificationSource", '
            '"RevertedAt" FROM "BookVerifyFromChaptersAudit" WHERE "PaperID" = %s',
            (paper_id,),
        )
        return cur.fetchall()

    results = {}
    csv_paths = []

    # --- T1: dry run -- no DB change, would_apply counted ---
    doi1 = MARKER_DOI_PREFIX + 't1-book'
    book1 = create_paper(doi1, 't1 book', None)
    ch1a = create_paper(MARKER_DOI_PREFIX + 't1-ch1', 't1 chapter 1', True)
    ch1b = create_paper(MARKER_DOI_PREFIX + 't1-ch2', 't1 chapter 2', True)
    csv1 = write_csv([csv_row(book1, doi1, [ch1a, ch1b])])
    csv_paths.append(csv1)
    with devnull_log() as log:
        counts1 = apply_fix(conn, csv1, False, log)
    state1 = book_state(book1)
    results['t1_dry_run_no_change'] = (
        counts1['would_apply'] == 1 and counts1['applied'] == 0
        and state1[0] is None and state1[1] is None
    )

    # --- T2: happy path apply -- book verified, audit row logged with
    # correct prior (NULL) state ---
    with devnull_log() as log:
        counts2 = apply_fix(conn, csv1, True, log)
    state2 = book_state(book1)
    audit2 = audit_for(book1)
    results['t2_applied'] = (
        counts2['applied'] == 1
        and state2[0] is True and state2[1] == VERIFICATION_SOURCE and state2[2] is None
        and len(audit2) == 1 and audit2[0][1] is None and audit2[0][2] is None and audit2[0][3] is None
    )

    # --- T3: re-applying the same CSV is a no-op (already verified) ---
    with devnull_log() as log:
        counts3 = apply_fix(conn, csv1, True, log)
    results['t3_reapply_skipped_already_verified'] = (
        counts3['skipped_already_verified'] == 1 and counts3['applied'] == 0
    )

    # --- T4: stale basis chapter (reverted to pending) blocks apply ---
    doi4 = MARKER_DOI_PREFIX + 't4-book'
    book4 = create_paper(doi4, 't4 book', None)
    ch4a = create_paper(MARKER_DOI_PREFIX + 't4-ch1', 't4 chapter 1', True)
    ch4b = create_paper(MARKER_DOI_PREFIX + 't4-ch2', 't4 chapter 2', None)  # stale: not verified
    csv4 = write_csv([csv_row(book4, doi4, [ch4a, ch4b])])
    csv_paths.append(csv4)
    with devnull_log() as log:
        counts4 = apply_fix(conn, csv4, True, log)
    state4 = book_state(book4)
    results['t4_stale_basis_chapter_blocks_apply'] = (
        counts4['skipped_basis_chapter_stale'] == 1 and counts4['applied'] == 0
        and state4[0] is None
    )

    # --- T5: excluded basis chapter blocks apply ---
    doi5 = MARKER_DOI_PREFIX + 't5-book'
    book5 = create_paper(doi5, 't5 book', None)
    ch5a = create_paper(MARKER_DOI_PREFIX + 't5-ch1', 't5 chapter 1', True,
                         excluded_reason='editor_not_author')
    csv5 = write_csv([csv_row(book5, doi5, [ch5a])])
    csv_paths.append(csv5)
    with devnull_log() as log:
        counts5 = apply_fix(conn, csv5, True, log)
    results['t5_excluded_basis_chapter_blocks_apply'] = (
        counts5['skipped_basis_chapter_stale'] == 1 and counts5['applied'] == 0
    )

    # --- T6: excluded book itself blocks apply ---
    doi6 = MARKER_DOI_PREFIX + 't6-book'
    book6 = create_paper(doi6, 't6 book', None, excluded_reason='editor_not_author')
    ch6a = create_paper(MARKER_DOI_PREFIX + 't6-ch1', 't6 chapter 1', True)
    csv6 = write_csv([csv_row(book6, doi6, [ch6a])])
    csv_paths.append(csv6)
    with devnull_log() as log:
        counts6 = apply_fix(conn, csv6, True, log)
    results['t6_excluded_book_blocks_apply'] = (
        counts6['skipped_book_excluded'] == 1 and counts6['applied'] == 0
    )

    # --- T7: blank BasisChapterPaperIDs is skipped, never applied ---
    doi7 = MARKER_DOI_PREFIX + 't7-book'
    book7 = create_paper(doi7, 't7 book', None)
    csv7 = write_csv([{**csv_row(book7, doi7, []), 'BasisChapterPaperIDs': ''}])
    csv_paths.append(csv7)
    with devnull_log() as log:
        counts7 = apply_fix(conn, csv7, True, log)
    results['t7_no_basis_chapters_skipped'] = (
        counts7['skipped_no_basis_chapters'] == 1 and counts7['applied'] == 0
    )

    # --- T8: revert restores the exact prior (NULL) state and marks
    # the audit row RevertedAt ---
    with devnull_log() as log:
        counts8 = revert_fix(conn, True, [book1], log)
    state8 = book_state(book1)
    audit8 = audit_for(book1)
    results['t8_revert_restores_prior_state'] = (
        counts8['reverted'] == 1
        and state8[0] is None and state8[1] is None
        and len(audit8) == 1 and audit8[0][3] is not None
    )

    # --- T9: revert dry run makes no change ---
    with devnull_log() as log:
        counts9a = apply_fix(conn, csv1, True, log)  # re-apply for this test
    with devnull_log() as log:
        counts9 = revert_fix(conn, False, [book1], log)
    state9 = book_state(book1)
    results['t9_revert_dry_run_no_change'] = (
        counts9a['applied'] == 1 and counts9['would_revert'] == 1
        and state9[0] is True and state9[1] == VERIFICATION_SOURCE
    )

    # --- T10: revert is scoped to the marker -- skipped when
    # VerificationSource has since been changed by something else ---
    cur.execute('UPDATE "ResearchPaper" SET "VerificationSource" = %s WHERE "PaperID" = %s',
                ('human-review', book1))
    conn.commit()
    with devnull_log() as log:
        counts10 = revert_fix(conn, True, [book1], log)
    state10 = book_state(book1)
    results['t10_revert_scoped_to_marker'] = (
        counts10['skipped_marker_changed'] == 1 and counts10['reverted'] == 0
        and state10[1] == 'human-review'
    )

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only.
    cur.execute('DELETE FROM "BookVerifyFromChaptersAudit" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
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
    print(f"\nVERDICT: {'APPLY_BOOK_VERIFY_FROM_CHAPTERS TESTS PASSED' if verdict else 'FAILED'}")
    return verdict


if __name__ == '__main__':
    pure_suite = unittest.TestLoader().loadTestsFromTestCase(PureFunctionTests)
    pure_result = unittest.TextTestRunner(verbosity=2).run(pure_suite)
    integration_ok = main_integration()
    sys.exit(0 if (pure_result.wasSuccessful() and integration_ok) else 1)
