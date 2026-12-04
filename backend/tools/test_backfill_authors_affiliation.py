# Department Attribution -- Slice 2, Phase 1: real-DB tests for
# tools/backfill_authors_affiliation.py, run against ::1:5433/litrix_mt_test
# ONLY. OpenAlexClient.lookup_by_doi is ALWAYS mocked -- no real network
# call is ever made in this file.
#
# How to run this file:
#   cd backend
#   python tools/test_backfill_authors_affiliation.py
#
# Hard requirement: connects ONLY to ::1:5433/litrix_mt_test -- never
# production, never Neon, never anything read from .env. This file sets
# DATABASE_URL/CONTACT_EMAIL to that fixed target BEFORE importing the
# script under test (the script's own module-level fail-fast checks run
# at import time), exactly the same way the script would be invoked for
# real against a target DATABASE_URL.
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

os.environ["DATABASE_URL"] = "postgresql://postgres@[::1]:5433/litrix_mt_test"
os.environ["CONTACT_EMAIL"] = "litrix-test@example.com"

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402

import backfill_authors_affiliation as script  # noqa: E402

MARKER = "[TEST-BACKFILL-AFFIL]"
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))

# Bug (2026-12-04): this suite used to call script.main() with no --log-dir,
# so it wrote (and overwrote) the REAL backend/reports/backfill_authors_
# affiliation_<today>_{apply,dryrun}.jsonl files -- once clobbering an
# actual production run log. Every test now gets its own
# tempfile.TemporaryDirectory() (see setUp/_run below), and this
# setUpModule/tearDownModule pair is a second, independent safety net:
# it snapshots every file's (mtime, size) under the REAL backend/reports/
# directory before this module's tests run and asserts byte-for-byte
# nothing changed afterward, so a future regression that reintroduces a
# default-path write fails the suite immediately instead of silently
# corrupting a real log again.
REAL_REPORTS_DIR = Path(BACKEND) / 'reports'
_reports_snapshot_before = None


def _snapshot_reports_dir():
    snap = {}
    if REAL_REPORTS_DIR.exists():
        for p in REAL_REPORTS_DIR.rglob('*'):
            if p.is_file():
                st = p.stat()
                snap[str(p)] = (st.st_mtime_ns, st.st_size)
    return snap


def setUpModule():
    global _reports_snapshot_before
    _reports_snapshot_before = _snapshot_reports_dir()


def tearDownModule():
    after = _snapshot_reports_dir()
    if after != _reports_snapshot_before:
        added = sorted(set(after) - set(_reports_snapshot_before))
        removed = sorted(set(_reports_snapshot_before) - set(after))
        changed = sorted(k for k in after
                          if k in _reports_snapshot_before and after[k] != _reports_snapshot_before[k])
        raise AssertionError(
            f'backend/reports/ was modified by this test suite -- '
            f'added={added!r} removed={removed!r} changed={changed!r}'
        )


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def _fake_work(raw_affiliation_strings_by_author):
    """Builds a minimal OpenAlex work dict with one authorship per
    (display_name, orcid, openalex_id, raw_affiliation_strings) tuple."""
    authorships = []
    for display_name, orcid, openalex_id, raws in raw_affiliation_strings_by_author:
        authorships.append({
            "author": {"display_name": display_name, "orcid": orcid, "id": openalex_id},
            "institutions": [],
            "raw_affiliation_strings": raws,
        })
    return {"authorships": authorships}


class BackfillAuthorsAffiliationTests(unittest.TestCase):
    """One shared real-DB fixture lifecycle per test method -- each test
    creates its own marker-tagged rows and cleans them up itself, so
    tests never interfere with each other or leave residue."""

    def setUp(self):
        self._tmp_log_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_log_dir.cleanup)

        self.conn = raw_conn()
        self.cur = self.conn.cursor()
        self._counter = 0
        self.created_user_ids = []
        self.created_paper_ids = []
        self.created_author_link_ids = []

        self.cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 2')
        rows = self.cur.fetchall()
        if len(rows) < 2:
            self.skipTest("need >=2 Tenant rows in litrix_mt_test")
        self.tenant_a, self.tenant_b = rows[0][0], rows[1][0]

    def tearDown(self):
        if self.created_author_link_ids:
            self.cur.execute('DELETE FROM "Authors" WHERE "AuthorLinkID" = ANY(%s)', (self.created_author_link_ids,))
        if self.created_paper_ids:
            self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (self.created_paper_ids,))
            self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (self.created_paper_ids,))
        if self.created_user_ids:
            self.cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (self.created_user_ids,))
            self.cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (self.created_user_ids,))
        self.conn.commit()
        self.cur.close()
        self.conn.close()

    # -- fixture helpers --------------------------------------------------

    def _user(self, tenant_id, orcid=None, openalex_author_id=None, full_name_ar=None,
              scholar_display_name=None, first_name="Test", last_name=None):
        self._counter += 1
        n = self._counter
        last_name = last_name or f"User{n}"
        self.cur.execute(
            'INSERT INTO "Users" ("FirstName", "LastName", "FullName_Ar", "ScholarDisplayName", '
            '"UserType", "Litrix_ID", "TenantID", "Orcid_ID") '
            "VALUES (%s, %s, %s, %s, 'Researcher', %s, %s, %s) RETURNING \"UserID\"",
            (first_name, last_name, full_name_ar, scholar_display_name,
             f"Lit-BFAFTEST{n:04d}", tenant_id, None),
        )
        user_id = self.cur.fetchone()[0]
        self.created_user_ids.append(user_id)
        if orcid or openalex_author_id:
            self.cur.execute(
                'INSERT INTO "Researcher" ("UserID", "ORCID_ID", "OpenAlex_AuthorID") VALUES (%s, %s, %s)',
                (user_id, orcid, openalex_author_id),
            )
        self.conn.commit()
        return user_id

    def _paper(self, doi=None, raw_data_log=None):
        self._counter += 1
        n = self._counter
        self.cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "RawData_Log") '
            "VALUES (%s, %s, %s::jsonb) RETURNING \"PaperID\"",
            (f"{MARKER} Paper {n}", doi, json.dumps(raw_data_log) if raw_data_log is not None else None),
        )
        paper_id = self.cur.fetchone()[0]
        self.created_paper_ids.append(paper_id)
        self.conn.commit()
        return paper_id

    def _author(self, paper_id, user_id, author_name_raw=None, affiliation_raw=None):
        self.cur.execute(
            'INSERT INTO "Authors" ("PaperID", "UserID", "AuthorNameRaw", "AffiliationRaw") '
            'VALUES (%s, %s, %s, %s) RETURNING "AuthorLinkID"',
            (paper_id, user_id, author_name_raw, affiliation_raw),
        )
        author_link_id = self.cur.fetchone()[0]
        self.created_author_link_ids.append(author_link_id)
        self.conn.commit()
        return author_link_id

    def _affiliation_raw(self, author_link_id):
        self.cur.execute('SELECT "AffiliationRaw" FROM "Authors" WHERE "AuthorLinkID" = %s', (author_link_id,))
        return self.cur.fetchone()[0]

    def _rawdata_log(self, paper_id):
        self.cur.execute('SELECT "RawData_Log" FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
        return self.cur.fetchone()[0]

    def _run(self, argv, mock_lookup=None):
        """Returns (summary_dict, mock_lookup_fn) -- main() now returns its
        own summary dict so tests can assert on it directly instead of
        parsing the JSONL log file. ALWAYS passes --log-dir pointed at this
        test's own tempfile.TemporaryDirectory() (see setUp) -- never the
        script's real backend/reports/ default -- so a test run can never
        collide with, or overwrite, a real production log file."""
        full_argv = ['backfill_authors_affiliation.py', '--log-dir', self._tmp_log_dir.name] + argv
        with patch.object(sys, 'argv', full_argv), \
             patch.object(script.OpenAlexClient, 'lookup_by_doi', side_effect=mock_lookup) as mock_fn:
            summary = script.main()
        return summary, mock_fn

    # -- tests --------------------------------------------------------------

    def test_01_dry_run_default_makes_no_writes(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0001')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('A. Researcher', '0000-0001-0000-0001', None,
              ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a)])
        self.assertIsNone(self._affiliation_raw(author_link_id))

    def test_02_cached_authorships_used_without_network_call(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0002')
        paper_id = self._paper(doi='10.9999/test-bfaf-02', raw_data_log={'authorships': _fake_work(
            [('A. Researcher', '0000-0001-0000-0002', None,
              ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        _, mock_fn = self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        mock_fn.assert_not_called()
        self.assertEqual(
            self._affiliation_raw(author_link_id),
            'Department of Computer Science, Al-Baha University, Saudi Arabia',
        )

    def test_03_live_fetch_used_and_rawdata_log_write_back_preserves_other_keys(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0003')
        paper_id = self._paper(doi='10.9999/test-bfaf-03', raw_data_log={'unrelated_key': 'keep-me'})
        author_link_id = self._author(paper_id, user_id)

        work = _fake_work([('A. Researcher', '0000-0001-0000-0003', None,
                             ['Department of Software Engineering, Al-Baha University, Saudi Arabia'])])
        self._run(['--tenant-id', str(self.tenant_a), '--apply'], mock_lookup=lambda doi: work)

        self.assertEqual(
            self._affiliation_raw(author_link_id),
            'Department of Software Engineering, Al-Baha University, Saudi Arabia',
        )
        rawdata_log = self._rawdata_log(paper_id)
        self.assertEqual(rawdata_log['unrelated_key'], 'keep-me')
        self.assertEqual(rawdata_log['authorships'], work['authorships'])
        self.assertEqual(rawdata_log['authorships_source'], 'backfill_openalex')
        self.assertIn('authorships_fetched_at', rawdata_log)

    def test_03b_race_guard_never_overwrites_existing_authorships_key(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0004')
        pre_existing_authorships = _fake_work(
            [('A. Researcher', '0000-0001-0000-0004', None,
              ['Department of Networks and Systems, Al-Baha University, Saudi Arabia'])])['authorships']
        paper_id = self._paper(doi='10.9999/test-bfaf-03b', raw_data_log={'authorships': pre_existing_authorships})
        author_link_id = self._author(paper_id, user_id)

        # Even though 'authorships' is already present (so the eligible-row
        # query should source it as 'cached', never calling lookup_by_doi at
        # all), this test's REAL purpose is to directly exercise the guard
        # function itself, proving a 0-row UPDATE never clobbers the
        # existing value even if something tried.
        won = script._cache_authorships_in_rawdata_log(
            self.cur, paper_id, [{'author': {'display_name': 'Someone Else'}, 'raw_affiliation_strings': []}],
        )
        self.conn.commit()
        self.assertFalse(won)
        self.assertEqual(self._rawdata_log(paper_id)['authorships'], pre_existing_authorships)

    def test_04_no_doi_and_no_cache_is_skipped(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0005')
        paper_id = self._paper(doi=None, raw_data_log=None)
        author_link_id = self._author(paper_id, user_id)

        _, mock_fn = self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        mock_fn.assert_not_called()
        self.assertIsNone(self._affiliation_raw(author_link_id))

    def test_05_fetch_failure_returns_none_is_skipped_not_raised(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0006')
        paper_id = self._paper(doi='10.9999/test-bfaf-05', raw_data_log=None)
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'], mock_lookup=lambda doi: None)
        self.assertIsNone(self._affiliation_raw(author_link_id))

    def test_06_orcid_match_writes_basis_orcid(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0007')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('Someone Else', None, None, ['MIT, USA']),
             ('A. Researcher', '0000-0001-0000-0007', None,
              ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        self.assertEqual(
            self._affiliation_raw(author_link_id),
            'Department of Computer Science, Al-Baha University, Saudi Arabia',
        )

    def test_07_users_orcid_id_used_when_researcher_orcid_id_is_null(self):
        user_id = self._user(self.tenant_a)  # no Researcher row at all
        self.cur.execute('UPDATE "Users" SET "Orcid_ID" = %s WHERE "UserID" = %s',
                          ('0000-0001-0000-0008', user_id))
        self.conn.commit()
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('A. Researcher', '0000-0001-0000-0008', None,
              ['Department of Information Technology, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        self.assertEqual(
            self._affiliation_raw(author_link_id),
            'Department of Information Technology, Al-Baha University, Saudi Arabia',
        )

    def test_08_openalex_author_id_match_when_no_orcid(self):
        user_id = self._user(self.tenant_a, openalex_author_id='A1234567')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('A. Researcher', None, 'https://openalex.org/A1234567',
              ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        self.assertIsNotNone(self._affiliation_raw(author_link_id))

    def test_09_strict_name_fallback_writes_basis_name(self):
        user_id = self._user(self.tenant_a, full_name_ar='M. Alzahrani')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('M. Alzahrani', None, None,
              ['Department of Software Engineering, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        self.assertIsNotNone(self._affiliation_raw(author_link_id))

    def test_10_ambiguous_name_match_writes_nothing(self):
        user_id = self._user(self.tenant_a, full_name_ar='S. Alghamdi')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('S. Alghamdi', None, None, ['Department of Computer Science, Al-Baha University, Saudi Arabia']),
             ('S. Alghamdi', None, None, ['Department of Physics, King Abdulaziz University, Saudi Arabia'])],
        )['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        self.assertIsNone(self._affiliation_raw(author_link_id))

    def test_11_already_set_affiliation_raw_is_skipped_without_rerun(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0011')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('A. Researcher', '0000-0001-0000-0011', None,
              ['Department of Networks and Systems, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id, affiliation_raw='PRE-EXISTING VALUE')

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])
        self.assertEqual(self._affiliation_raw(author_link_id), 'PRE-EXISTING VALUE')

    def test_12_re_run_flag_forces_rematch_of_already_set_rows(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0012')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('A. Researcher', '0000-0001-0000-0012', None,
              ['Department of Networks and Systems, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id, affiliation_raw='STALE VALUE')

        self._run(['--tenant-id', str(self.tenant_a), '--apply', '--re-run'])
        self.assertEqual(
            self._affiliation_raw(author_link_id),
            'Department of Networks and Systems, Al-Baha University, Saudi Arabia',
        )

    def test_13_resume_after_id_and_limit_interact_correctly(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0013')
        link_ids = []
        for i in range(5):
            paper_id = self._paper(raw_data_log={'authorships': _fake_work(
                [('A. Researcher', '0000-0001-0000-0013', None,
                  ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
            link_ids.append(self._author(paper_id, user_id))

        resume_after = link_ids[1]
        self._run(['--tenant-id', str(self.tenant_a), '--apply',
                    '--resume-after-id', str(resume_after), '--limit', '2'])

        self.assertIsNone(self._affiliation_raw(link_ids[0]))
        self.assertIsNone(self._affiliation_raw(link_ids[1]))
        self.assertIsNotNone(self._affiliation_raw(link_ids[2]))
        self.assertIsNotNone(self._affiliation_raw(link_ids[3]))
        self.assertIsNone(self._affiliation_raw(link_ids[4]))

    def test_14a_failing_row_is_isolated_by_savepoint(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0014')
        link_ids = []
        for i in range(27):
            paper_id = self._paper(raw_data_log={'authorships': _fake_work(
                [('A. Researcher', '0000-0001-0000-0014', None,
                  ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
            link_ids.append(self._author(paper_id, user_id))

        # Row #26 (index 25, 0-based) is forced to raise -- SAVEPOINT
        # isolation must roll back ONLY that row, and the commit at row 25
        # (the 25th processed row) must already be durable regardless of
        # what happens afterward.
        failing_id = link_ids[25]
        original_process_author = script.process_author

        def wrapper(cur, author_row, *a, **kw):
            if author_row['AuthorLinkID'] == failing_id:
                raise RuntimeError('simulated failure')
            return original_process_author(cur, author_row, *a, **kw)

        with patch.object(script, 'process_author', side_effect=wrapper):
            self._run(['--tenant-id', str(self.tenant_a), '--apply'])

        for i in range(25):
            self.assertIsNotNone(self._affiliation_raw(link_ids[i]), msg=f'row {i} should be written')
        self.assertIsNone(self._affiliation_raw(failing_id))
        self.assertIsNotNone(self._affiliation_raw(link_ids[26]))

    def test_14b_periodic_commit_survives_an_aborted_run(self):
        """27 eligible rows; the 27th raises KeyboardInterrupt, which
        main()'s own `except Exception` does NOT catch (KeyboardInterrupt
        is a BaseException, not an Exception) -- so it propagates all the
        way out of main() uncaught, skipping both the end-of-run commit
        and the SAVEPOINT rollback machinery entirely. Only the periodic
        `conn.commit()` already made at row 25 (i % 25 == 0) is durable;
        row 26's write (issued but never committed, since the next
        periodic commit point -- row 50 -- is never reached) and row 27
        (never even processed) are both lost when the script's own
        connection is abandoned."""
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0014b')
        link_ids = []
        for i in range(27):
            paper_id = self._paper(raw_data_log={'authorships': _fake_work(
                [('A. Researcher', '0000-0001-0000-0014b', None,
                  ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
            link_ids.append(self._author(paper_id, user_id))

        failing_id = link_ids[26]  # the 27th row
        original_process_author = script.process_author

        def wrapper(cur, author_row, *a, **kw):
            if author_row['AuthorLinkID'] == failing_id:
                raise KeyboardInterrupt()
            return original_process_author(cur, author_row, *a, **kw)

        with patch.object(script, 'process_author', side_effect=wrapper):
            with self.assertRaises(KeyboardInterrupt):
                self._run(['--tenant-id', str(self.tenant_a), '--apply'])

        # Force the script's own abandoned connection/transaction to be
        # garbage-collected (psycopg2 rolls back an uncommitted
        # transaction on connection close/__del__) before reading back on
        # a SEPARATE connection -- belt-and-suspenders against relying
        # purely on CPython's refcounting timing being immediate.
        import gc
        gc.collect()

        with raw_conn() as check_conn:
            check_cur = check_conn.cursor()
            for i in range(25):
                check_cur.execute('SELECT "AffiliationRaw" FROM "Authors" WHERE "AuthorLinkID" = %s', (link_ids[i],))
                self.assertIsNotNone(check_cur.fetchone()[0], msg=f'row {i} should be committed')
            for i in (25, 26):
                check_cur.execute('SELECT "AffiliationRaw" FROM "Authors" WHERE "AuthorLinkID" = %s', (link_ids[i],))
                self.assertIsNone(check_cur.fetchone()[0], msg=f'row {i} should NOT be committed')

    def test_18_rawdata_log_cache_counters_in_summary(self):
        user_id = self._user(self.tenant_a, orcid='0000-0001-0000-0018')
        paper_id = self._paper(doi='10.9999/test-bfaf-18', raw_data_log=None)
        self._author(paper_id, user_id)
        work = _fake_work([('A. Researcher', '0000-0001-0000-0018', None,
                             ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])

        summary_apply, _ = self._run(['--tenant-id', str(self.tenant_a), '--apply'], mock_lookup=lambda doi: work)
        self.assertEqual(summary_apply['rawdata_log_rows_cached'], 1)
        self.assertEqual(summary_apply['rawdata_log_bytes_added'], len(json.dumps(work['authorships'])))

        # Dry-run, same shape of eligible row (a second paper -- the first
        # one's AffiliationRaw and RawData_Log are already set, so it's no
        # longer eligible, and would be cached either way): the live fetch
        # still happens (to determine what WOULD be written), but the
        # write-back is skipped entirely -- both counters stay 0.
        user_id2 = self._user(self.tenant_a, orcid='0000-0001-0000-0018b')
        paper_id2 = self._paper(doi='10.9999/test-bfaf-18b', raw_data_log=None)
        self._author(paper_id2, user_id2)
        work2 = _fake_work([('A. Researcher', '0000-0001-0000-0018b', None,
                              ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])

        summary_dry, _ = self._run(['--tenant-id', str(self.tenant_a)], mock_lookup=lambda doi: work2)
        self.assertEqual(summary_dry['rawdata_log_rows_cached'], 0)
        self.assertEqual(summary_dry['rawdata_log_bytes_added'], 0)

    def test_15_tenant_id_excludes_other_tenant_researcher(self):
        user_id = self._user(self.tenant_b, orcid='0000-0001-0000-0015')
        paper_id = self._paper(raw_data_log={'authorships': _fake_work(
            [('A. Researcher', '0000-0001-0000-0015', None,
              ['Department of Computer Science, Al-Baha University, Saudi Arabia'])])['authorships']})
        author_link_id = self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--apply'])  # scoped to tenant_a, user is tenant_b
        self.assertIsNone(self._affiliation_raw(author_link_id))

    def test_16_missing_database_url_exits_before_other_import_side_effects(self):
        # Re-import the module fresh with DATABASE_URL unset, in a
        # subprocess so the real module-level sys.exit(1) is observed
        # without tearing down this test process's own already-imported
        # module state.
        import subprocess
        env = os.environ.copy()
        env.pop('DATABASE_URL', None)
        result = subprocess.run(
            [sys.executable, os.path.join(TOOLS_DIR, 'backfill_authors_affiliation.py'), '--apply'],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn('DATABASE_URL', result.stdout)

    def test_17_missing_contact_email_exits_before_openalexclient_construction(self):
        import subprocess
        env = os.environ.copy()
        env.pop('CONTACT_EMAIL', None)
        result = subprocess.run(
            [sys.executable, os.path.join(TOOLS_DIR, 'backfill_authors_affiliation.py'), '--apply'],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn('CONTACT_EMAIL', result.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
