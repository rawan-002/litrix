# 2026-12-13 -- real-DB tests for apply_paper_relink.py's apply_fix()/
# revert_fix(), exercised against actual "Journals"/"JournalRankings"/
# "ResearchPaper"/"PaperRelinkAudit" rows. No real network calls -- SJR
# files are supplied via a temp directory passed as sjr_files, never the
# repo root's real scimagojr*.csv files.
#
# How to run this file:
#   cd backend
#   python test_apply_paper_relink.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Requires
# migrations/20261213_paper_relink_audit.sql already applied to that DB.
import csv
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_paper_relink import apply_fix, build_sjr_years_for_issn, revert_fix  # noqa: E402
from classification.scimago_import import normalize_issn  # noqa: E402

TABLES = ["Journals", "JournalRankings", "ResearchPaper", "PaperRelinkAudit"]
MARKER_PREFIX = "[TEST-PAPERRELINK]"

CSV_FIELDS = ['PaperID', 'DOI', 'Title', 'CurrentJournalID', 'CurrentJournalName', 'Verdict',
              'TargetJournalID', 'TargetJournalName', 'TargetIssnL', 'Evidence',
              'AffiliationVerified', 'QuartileNow', 'QuartileAfter']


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


def relink_row(paper_id, current_jid, target, target_name='', target_issn_l='', doi=''):
    return {'PaperID': paper_id, 'DOI': doi, 'Title': '', 'CurrentJournalID': current_jid or '',
            'CurrentJournalName': '', 'Verdict': 'TRUE_MISLINK', 'TargetJournalID': target,
            'TargetJournalName': target_name, 'TargetIssnL': target_issn_l, 'Evidence': '',
            'AffiliationVerified': 'True', 'QuartileNow': 'unranked', 'QuartileAfter': 'unranked'}


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


# Fake Crossref responses for the 2026-12-13 name-collision regression --
# no real network calls. Mirrors the two real production DOIs that
# triggered the bug (CRC book chapter, Springer book), both of which
# venue_classifiers' DOI-prefix rules deliberately do NOT cover (10.1201
# isn't registered at all; 10.1007 is explicitly excluded because Springer
# also mints journal/conference DOIs under that prefix) -- so these two
# cases only get caught via the Crossref 'type' fallback.
FAKE_CROSSREF_RESPONSES = {
    '10.1201/9781003219620-6': ('book-chapter', 'CRC Press', []),
    '10.1201/9781003219620-7': ('book-chapter', 'CRC Press', []),  # another chapter, same book
    '10.1007/978-1-4471-4051-1_1': ('book-chapter', 'Springer', []),
}


def fake_crossref_metadata_fn(doi):
    return FAKE_CROSSREF_RESPONSES.get(doi, (None, None, []))


def write_sjr_csv(tmp_dir, year, issn, quartile):
    path = os.path.join(tmp_dir, f'scimagojr{year}.csv')
    with open(path, 'w', newline='', encoding='utf-8') as f:
        f.write('Title,Issn,SJR Best Quartile,SJR,Categories\n')
        f.write(f'Some Journal,{issn},{quartile},1.0,Computer Science\n')
    return path


class PureFunctionTests(unittest.TestCase):
    def test_build_sjr_years_for_issn_matches_and_clamps_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_sjr_csv(tmp, 2020, '1111-2222', 'Q1')
            sjr_files = {2020: os.path.join(tmp, 'scimagojr2020.csv')}
            self.assertEqual(build_sjr_years_for_issn(sjr_files, '11112222'), {2020: 'Q1'})

    def test_blank_issn_is_empty(self):
        self.assertEqual(build_sjr_years_for_issn({}, None), {})
        self.assertEqual(build_sjr_years_for_issn({}, ''), {})

    def test_hyphenated_issn_does_not_match_unnormalized(self):
        # Documents the exact 2026-12-15 root cause: build_sjr_years_for_issn()
        # compares against load_sjr_rows()'s NORMALIZED (no hyphen) ISSNs --
        # a caller must normalize first (see normalize_issn() below), which
        # resolve_target_journal() now does.
        with tempfile.TemporaryDirectory() as tmp:
            write_sjr_csv(tmp, 2020, '1111-2222', 'Q1')
            sjr_files = {2020: os.path.join(tmp, 'scimagojr2020.csv')}
            self.assertEqual(build_sjr_years_for_issn(sjr_files, '1111-2222'), {})
            self.assertEqual(
                build_sjr_years_for_issn(sjr_files, normalize_issn('1111-2222')), {2020: 'Q1'})


def main_integration():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_journal_ids, created_paper_ids = [], []
    csv_paths = []

    def create_journal(name, issn_print=None):
        cur.execute('INSERT INTO "Journals" ("JournalName", "ISSN_Print") VALUES (%s, %s) '
                    'RETURNING "JournalID"', (f'{MARKER_PREFIX} {name}', issn_print))
        jid = cur.fetchone()[0]
        created_journal_ids.append(jid)
        conn.commit()
        return jid

    def add_paper(jid, doi_suffix):
        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "AffiliationVerified") '
            'VALUES (%s, %s, %s, %s) RETURNING "PaperID"',
            (f'{MARKER_PREFIX} paper {doi_suffix}', f'10.9999/paperrelink-test-{doi_suffix}', jid, True))
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        conn.commit()
        return pid

    def paper_journal(pid):
        cur.execute('SELECT "JournalID" FROM "ResearchPaper" WHERE "PaperID" = %s', (pid,))
        return cur.fetchone()[0]

    def audit_for(paper_id):
        cur.execute(
            'SELECT "RelinkAuditID", "PaperID", "OldJournalID", "NewJournalID", '
            '"CreatedNewJournal", "RevertedAt" FROM "PaperRelinkAudit" WHERE "PaperID" = %s', (paper_id,))
        return cur.fetchall()

    def journal_by_name(name):
        cur.execute('SELECT "JournalID", "IssnL" FROM "Journals" WHERE "JournalName" = %s', (name,))
        return cur.fetchone()

    def rankings_for(jid):
        cur.execute('SELECT "RankingYear", "Source", "Quartile", "Issn" FROM "JournalRankings" '
                    'WHERE "JournalID" = %s ORDER BY "RankingYear"', (jid,))
        return cur.fetchall()

    results = {}
    sjr_tmp = tempfile.mkdtemp()
    write_sjr_csv(sjr_tmp, 2020, '9999-8888', 'Q2')
    write_sjr_csv(sjr_tmp, 2021, '9999-8888', 'Q2')
    sjr_files = {2020: os.path.join(sjr_tmp, 'scimagojr2020.csv'),
                 2021: os.path.join(sjr_tmp, 'scimagojr2021.csv')}

    # --- T1: dry run -- no DB change ---
    existing_target = create_journal('Existing Target')
    wrong_current = create_journal('Wrong Current')
    paper1 = add_paper(wrong_current, 't1')
    csv1 = write_csv([relink_row(paper1, wrong_current, existing_target)])
    csv_paths.append(csv1)
    with devnull_log() as log:
        counts1, run1 = apply_fix(conn, csv1, False, log, sjr_files=sjr_files)
    results['t1_dry_run_no_change'] = (
        counts1.get('would_relink') == 1 and paper_journal(paper1) == wrong_current
    )

    # --- T2: happy path apply to an EXISTING target ---
    with devnull_log() as log:
        counts2, run2 = apply_fix(conn, csv1, True, log, sjr_files=sjr_files)
    audit2 = audit_for(paper1)
    results['t2_applied_existing_target'] = (
        counts2.get('relinked') == 1 and paper_journal(paper1) == existing_target
        and len(audit2) == 1 and audit2[0][2] == wrong_current and audit2[0][3] == existing_target
        and audit2[0][4] is False and audit2[0][5] is None
    )

    # --- T3: NEW target creates a Journals row + SCImago rankings from
    # the (fake, temp-dir) SJR files, Issn left NULL ---
    paper3 = add_paper(None, 't3')
    new_name = f'{MARKER_PREFIX} Brand New Venue'
    csv3 = write_csv([relink_row(paper3, None, 'NEW', new_name, '99998888')])
    csv_paths.append(csv3)
    with devnull_log() as log:
        counts3, run3 = apply_fix(conn, csv3, True, log, sjr_files=sjr_files)
    new_jid_row = journal_by_name(new_name)
    new_rankings = rankings_for(new_jid_row[0]) if new_jid_row else []
    results['t3_new_target_created'] = (
        counts3.get('relinked') == 1 and new_jid_row is not None
        and new_jid_row[1] == '99998888'
        and paper_journal(paper3) == new_jid_row[0]
        and sorted(r[0] for r in new_rankings) == [2020, 2021]
        and all(r[1] == 'SCImago' and r[2] == 'Q2' and r[3] is None for r in new_rankings)
    )
    new_jid = new_jid_row[0] if new_jid_row else None
    if new_jid:
        created_journal_ids.append(new_jid)

    # --- T4: a SECOND paper proposing the SAME new venue reuses the
    # already-created row instead of creating a duplicate ---
    paper4 = add_paper(None, 't4')
    csv4 = write_csv([relink_row(paper4, None, 'NEW', new_name, '99998888')])
    csv_paths.append(csv4)
    with devnull_log() as log:
        counts4, run4 = apply_fix(conn, csv4, True, log, sjr_files=sjr_files)
    results['t4_second_new_row_reuses_existing'] = (
        counts4.get('relinked') == 1 and paper_journal(paper4) == new_jid
    )
    audit4 = audit_for(paper4)
    results['t4_createdNewJournal_is_false_on_reuse'] = (
        len(audit4) == 1 and audit4[0][4] is False
    )

    # --- T5: already-at-target is a no-op ---
    with devnull_log() as log:
        counts5, run5 = apply_fix(conn, csv1, True, log, sjr_files=sjr_files)
    results['t5_already_at_target_skipped'] = (
        counts5.get('skipped_already_at_target') == 1 and counts5.get('relinked', 0) == 0
    )

    # --- T6: revert restores the paper's ORIGINAL JournalID (including
    # NULL for paper3, which started with no journal at all) ---
    with devnull_log() as log:
        counts6 = revert_fix(conn, True, run2, [paper1], log)
    results['t6_revert_restores_prior_journal'] = (
        counts6.get('reverted') == 1 and paper_journal(paper1) == wrong_current
    )
    with devnull_log() as log:
        counts6b = revert_fix(conn, True, run3, [paper3], log)
    results['t6b_revert_restores_null_journal'] = (
        counts6b.get('reverted') == 1 and paper_journal(paper3) is None
    )

    # --- T7: revert dry run makes no change ---
    with devnull_log() as log:
        counts7a, run7 = apply_fix(conn, csv1, True, log, sjr_files=sjr_files)  # re-apply for this test
    with devnull_log() as log:
        counts7 = revert_fix(conn, False, run7, [paper1], log)
    results['t7_revert_dry_run_no_change'] = (
        counts7a.get('relinked') == 1 and counts7.get('would_revert') == 1
        and paper_journal(paper1) == existing_target
    )

    # --- T8: revert is scoped to the marker -- skipped when the paper's
    # JournalID has since been changed by something else ---
    cur.execute('UPDATE "ResearchPaper" SET "JournalID" = %s WHERE "PaperID" = %s',
                (wrong_current, paper1))
    conn.commit()
    with devnull_log() as log:
        counts8 = revert_fix(conn, True, run7, [paper1], log)
    results['t8_revert_scoped_to_marker'] = (
        counts8.get('skipped_marker_changed') == 1 and counts8.get('reverted', 0) == 0
        and paper_journal(paper1) == wrong_current
    )

    # --- T9: NEW-target name-collision regression -- the exact
    # 2026-12-13 production shapes. PaperID 7981 (a CRC book chapter)
    # was linked to the real Elsevier journal "Internet of Things" (Q1);
    # PaperID 4842 (a Springer book) was linked to the journal
    # "Computational Social Networks". Both must get a DISTINCT new row,
    # never reuse the existing journal. create_journal() always prepends
    # MARKER_PREFIX, so the CSV's TargetJournalName must match that exact
    # prefixed string to actually exercise the name-collision path.
    iot_name = f'{MARKER_PREFIX} Internet of Things'
    csn_name = f'{MARKER_PREFIX} Computational Social Networks'
    plain_name = f'{MARKER_PREFIX} Plain Reused Journal'
    ambiguous_name = f'{MARKER_PREFIX} Ambiguous Name Journal'

    iot_journal = create_journal('Internet of Things', issn_print='2542-6605')
    cur.execute('INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile") '
                'VALUES (%s, %s, %s, %s)', (iot_journal, 2022, 'SCImago', 'Q1'))
    conn.commit()
    csn_journal = create_journal('Computational Social Networks')  # no ISSN -- still unsafe (book type)

    paper9a = add_paper(None, 't9a')
    csv9a = write_csv([relink_row(paper9a, None, 'NEW', iot_name, '',
                                   doi='10.1201/9781003219620-6')])
    csv_paths.append(csv9a)
    with devnull_log() as log:
        counts9a, run9a = apply_fix(conn, csv9a, True, log, sjr_files=sjr_files,
                                     crossref_metadata_fn=fake_crossref_metadata_fn)
    distinct9a = journal_by_name(f'{iot_name} (CRC Press)')
    results['t9a_book_chapter_gets_distinct_row_not_real_journal'] = (
        counts9a.get('relinked') == 1
        and distinct9a is not None
        and paper_journal(paper9a) == distinct9a[0]
        and distinct9a[0] != iot_journal
    )
    if distinct9a:
        created_journal_ids.append(distinct9a[0])

    paper9b = add_paper(None, 't9b')
    csv9b = write_csv([relink_row(paper9b, None, 'NEW', csn_name, '',
                                   doi='10.1007/978-1-4471-4051-1_1')])
    csv_paths.append(csv9b)
    with devnull_log() as log:
        counts9b, run9b = apply_fix(conn, csv9b, True, log, sjr_files=sjr_files,
                                     crossref_metadata_fn=fake_crossref_metadata_fn)
    distinct9b = journal_by_name(f'{csn_name} (Springer)')
    results['t9b_springer_book_gets_distinct_row_not_real_journal'] = (
        counts9b.get('relinked') == 1
        and distinct9b is not None
        and paper_journal(paper9b) == distinct9b[0]
        and distinct9b[0] != csn_journal
    )
    if distinct9b:
        created_journal_ids.append(distinct9b[0])

    # --- T9c: a SECOND chapter of the SAME book reuses the distinct row
    # (not the real journal, and not a THIRD new row) ---
    paper9c = add_paper(None, 't9c')
    csv9c = write_csv([relink_row(paper9c, None, 'NEW', iot_name, '',
                                   doi='10.1201/9781003219620-7')])
    csv_paths.append(csv9c)
    with devnull_log() as log:
        counts9c, run9c = apply_fix(conn, csv9c, True, log, sjr_files=sjr_files,
                                     crossref_metadata_fn=fake_crossref_metadata_fn)
    results['t9c_second_chapter_of_same_book_reuses_distinct_row'] = (
        counts9c.get('relinked') == 1 and distinct9a is not None
        and paper_journal(paper9c) == distinct9a[0]
    )

    # --- T9d: negative control -- an ordinary journal-article DOI whose
    # target name matches an existing row with NO ISSN/rankings still
    # reuses it (the fix must not over-block the common case) ---
    plain_journal = create_journal('Plain Reused Journal')
    paper9d = add_paper(None, 't9d')
    csv9d = write_csv([relink_row(paper9d, None, 'NEW', plain_name, '',
                                   doi='10.1109/plain-article-doi')])
    csv_paths.append(csv9d)
    with devnull_log() as log:
        counts9d, run9d = apply_fix(conn, csv9d, True, log, sjr_files=sjr_files,
                                     crossref_metadata_fn=fake_crossref_metadata_fn)
    results['t9d_normal_reuse_still_works'] = (
        counts9d.get('relinked') == 1 and paper_journal(paper9d) == plain_journal
    )

    # --- T9e: ISSN-only condition, independent of book/chapter -- a NEW
    # target with no ISSN of its own must not silently absorb an
    # EXISTING, already-ISSN'd journal of the same name even for an
    # ordinary journal-article DOI. ---
    issnd_journal = create_journal('Ambiguous Name Journal', issn_print='1234-5678')
    paper9e = add_paper(None, 't9e')
    csv9e = write_csv([relink_row(paper9e, None, 'NEW', ambiguous_name, '',
                                   doi='10.1109/plain-article-doi-2')])
    csv_paths.append(csv9e)
    with devnull_log() as log:
        counts9e, run9e = apply_fix(conn, csv9e, True, log, sjr_files=sjr_files,
                                     crossref_metadata_fn=fake_crossref_metadata_fn)
    distinct9e = journal_by_name(f'{ambiguous_name} (Unknown Publisher)')
    results['t9e_issn_mismatch_blocked_even_for_plain_article'] = (
        counts9e.get('relinked') == 1
        and distinct9e is not None
        and paper_journal(paper9e) == distinct9e[0]
        and distinct9e[0] != issnd_journal
    )
    if distinct9e:
        created_journal_ids.append(distinct9e[0])

    # --- T10a: 2026-12-15 fix -- a HYPHENATED TargetIssnL (the real
    # production shape; T3 above already covered the normalized-no-hyphen
    # form, which never exercised the bug) still gets its SCImago
    # rankings. Before the fix, build_sjr_years_for_issn() compared the
    # raw hyphenated string against load_sjr_rows()'s normalized ISSNs
    # and never matched anything. ---
    hyphen_name = f'{MARKER_PREFIX} Hyphenated IssnL Venue'
    paper10a = add_paper(None, 't10a')
    csv10a = write_csv([relink_row(paper10a, None, 'NEW', hyphen_name, '9999-8888')])
    csv_paths.append(csv10a)
    with devnull_log() as log:
        counts10a, run10a = apply_fix(conn, csv10a, True, log, sjr_files=sjr_files,
                                       crossref_metadata_fn=fake_crossref_metadata_fn)
    hyphen_jid_row = journal_by_name(hyphen_name)
    hyphen_rankings = rankings_for(hyphen_jid_row[0]) if hyphen_jid_row else []
    results['t10a_hyphenated_issn_l_gets_rankings'] = (
        counts10a.get('relinked') == 1 and hyphen_jid_row is not None
        and hyphen_jid_row[1] == '9999-8888'  # IssnL stored exactly as given
        and sorted(r[0] for r in hyphen_rankings) == [2020, 2021]
        and all(r[1] == 'SCImago' and r[2] == 'Q2' and r[3] is None for r in hyphen_rankings)
    )
    if hyphen_jid_row:
        created_journal_ids.append(hyphen_jid_row[0])

    # --- T10b: IssnL miss, Crossref-ISSN hit -- TargetIssnL (1351-0622,
    # the real production JournalID-2546 shape) matches nothing in the
    # SJR files, but the DOI's own Crossref ISSN list does (also returned
    # hyphenated, proving the fallback normalizes too). ---
    FAKE_CROSSREF_RESPONSES['10.1234/crossref-issn-fallback'] = (None, None, ['9999-8888'])
    fallback_name = f'{MARKER_PREFIX} Crossref ISSN Fallback Venue'
    paper10b = add_paper(None, 't10b')
    csv10b = write_csv([relink_row(paper10b, None, 'NEW', fallback_name, '1351-0622',
                                    doi='10.1234/crossref-issn-fallback')])
    csv_paths.append(csv10b)
    with devnull_log() as log:
        counts10b, run10b = apply_fix(conn, csv10b, True, log, sjr_files=sjr_files,
                                       crossref_metadata_fn=fake_crossref_metadata_fn)
    fallback_jid_row = journal_by_name(fallback_name)
    fallback_rankings = rankings_for(fallback_jid_row[0]) if fallback_jid_row else []
    results['t10b_issn_l_miss_falls_back_to_crossref_issn'] = (
        counts10b.get('relinked') == 1 and fallback_jid_row is not None
        and fallback_jid_row[1] == '1351-0622'  # IssnL stored exactly as given, even on fallback
        and sorted(r[0] for r in fallback_rankings) == [2020, 2021]
        and all(r[1] == 'SCImago' and r[2] == 'Q2' and r[3] is None for r in fallback_rankings)
    )
    if fallback_jid_row:
        created_journal_ids.append(fallback_jid_row[0])

    # --- T10c: neither TargetIssnL nor the DOI's Crossref ISSNs match
    # anything -- zero "JournalRankings" rows, same as before the fix. ---
    nomatch_name = f'{MARKER_PREFIX} No SJR Match Venue'
    paper10c = add_paper(None, 't10c')
    csv10c = write_csv([relink_row(paper10c, None, 'NEW', nomatch_name, '0000-0000',
                                    doi='10.1234/no-crossref-fake-entry')])
    csv_paths.append(csv10c)
    with devnull_log() as log:
        counts10c, run10c = apply_fix(conn, csv10c, True, log, sjr_files=sjr_files,
                                       crossref_metadata_fn=fake_crossref_metadata_fn)
    nomatch_jid_row = journal_by_name(nomatch_name)
    nomatch_rankings = rankings_for(nomatch_jid_row[0]) if nomatch_jid_row else []
    results['t10c_no_match_anywhere_gets_zero_rankings'] = (
        counts10c.get('relinked') == 1 and nomatch_jid_row is not None
        and nomatch_rankings == []
    )
    if nomatch_jid_row:
        created_journal_ids.append(nomatch_jid_row[0])

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only.
    cur.execute('DELETE FROM "PaperRelinkAudit" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = ANY(%s)', (created_journal_ids,))
    cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', (created_journal_ids,))
    conn.commit()
    for path in csv_paths:
        try:
            os.remove(path)
        except OSError:
            pass
    for f in (sjr_files.values() if isinstance(sjr_files, dict) else []):
        try:
            os.remove(f)
        except OSError:
            pass
    try:
        os.rmdir(sjr_tmp)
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
    print(f"\nVERDICT: {'APPLY_PAPER_RELINK TESTS PASSED' if verdict else 'FAILED'}")
    return verdict


if __name__ == '__main__':
    pure_suite = unittest.TestLoader().loadTestsFromTestCase(PureFunctionTests)
    pure_result = unittest.TextTestRunner(verbosity=2).run(pure_suite)
    integration_ok = main_integration()
    sys.exit(0 if (pure_result.wasSuccessful() and integration_ok) else 1)
