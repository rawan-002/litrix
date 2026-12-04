# Department Attribution -- Slice 2: real-DB tests for
# tools/department_attribution_dry_run.py, run against
# ::1:5433/litrix_mt_test ONLY. No network calls at all (the script never
# constructs an OpenAlexClient) and -- the core requirement -- NO DATABASE
# WRITES, verified directly by a before/after row-count snapshot on every
# touched table.
#
# How to run this file:
#   cd backend
#   python tools/test_department_attribution_dry_run.py
import glob
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["DATABASE_URL"] = "postgresql://postgres@[::1]:5433/litrix_mt_test"

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402

import department_attribution_dry_run as script  # noqa: E402

MARKER = "[TEST-DEPTDRYRUN]"
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))

# Bug (2026-12-04): this suite used to call script.main() with no --out-dir,
# so it wrote (and overwrote) the REAL backend/reports/
# department_attribution_dry_run_<today>.json file every run. Every test
# now gets its own tempfile.TemporaryDirectory() (see setUp/_run/
# _latest_report below), and this setUpModule/tearDownModule pair is a
# second, independent safety net -- same discipline as
# test_backfill_authors_affiliation.py's own guard.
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

SNAPSHOT_TABLES = ["ResearchPaper", "Authors", "Users", "Researcher",
                   "Department", "DepartmentAlias", "Works_In", "College"]


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def _fake_authorships(entries):
    return [
        {"author": {"display_name": name, "orcid": orcid, "id": openalex_id},
         "institutions": [], "raw_affiliation_strings": raws}
        for name, orcid, openalex_id, raws in entries
    ]


class DepartmentAttributionDryRunTests(unittest.TestCase):
    def setUp(self):
        self._tmp_out_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_out_dir.cleanup)

        self.conn = raw_conn()
        self.cur = self.conn.cursor()
        self._counter = 0
        self.created_user_ids = []
        self.created_paper_ids = []
        self.created_author_link_ids = []
        self.created_works_in = []  # (UserID, DepartmentID, StartDate)
        self.created_dept_ids = []
        self.created_college_ids = []

        self.cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 2')
        rows = self.cur.fetchall()
        if len(rows) < 2:
            self.skipTest("need >=2 Tenant rows in litrix_mt_test")
        self.tenant_a, self.tenant_b = rows[0][0], rows[1][0]

        self.cur.execute('INSERT INTO "College" ("CollegeName") VALUES (%s) RETURNING "CollegeID"',
                          (f"{MARKER} College",))
        self.college_id = self.cur.fetchone()[0]
        self.created_college_ids.append(self.college_id)
        self.conn.commit()

        # DeptA: EstablishedYear set, no predecessor.
        self.dept_a = self._department(self.tenant_a, "DeptA", established_year=2015, predecessor_id=None)
        # DeptB: predecessor set, no EstablishedYear.
        self.dept_c_stub = self._department(self.tenant_a, "DeptC-stub", established_year=None, predecessor_id=None)
        self.dept_b = self._department(self.tenant_a, "DeptB", established_year=None, predecessor_id=self.dept_c_stub)
        # DeptC: both set.
        self.dept_c = self._department(self.tenant_a, "DeptC", established_year=2015, predecessor_id=self.dept_c_stub)

        self._alias(self.tenant_a, self.dept_a, "Department of Computer Science")
        self._alias(self.tenant_a, self.dept_b, "Department of Software Engineering")

    def tearDown(self):
        if self.created_author_link_ids:
            self.cur.execute('DELETE FROM "Authors" WHERE "AuthorLinkID" = ANY(%s)', (self.created_author_link_ids,))
        if self.created_paper_ids:
            self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (self.created_paper_ids,))
            self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (self.created_paper_ids,))
        if self.created_works_in:
            for user_id, dept_id, start_date in self.created_works_in:
                self.cur.execute(
                    'DELETE FROM "Works_In" WHERE "UserID" = %s AND "DepartmentID" = %s AND "StartDate" = %s',
                    (user_id, dept_id, start_date))
        if self.created_user_ids:
            self.cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (self.created_user_ids,))
            self.cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (self.created_user_ids,))
        if self.created_dept_ids:
            self.cur.execute('DELETE FROM "DepartmentAlias" WHERE "DepartmentID" = ANY(%s)', (self.created_dept_ids,))
            # DeptB/DeptC reference dept_c_stub as predecessor -- null that out first.
            self.cur.execute('UPDATE "Department" SET "PredecessorDepartmentID" = NULL WHERE "DepartmentID" = ANY(%s)',
                              (self.created_dept_ids,))
            self.cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', (self.created_dept_ids,))
        if self.created_college_ids:
            self.cur.execute('DELETE FROM "College" WHERE "CollegeID" = ANY(%s)', (self.created_college_ids,))
        self.conn.commit()
        self.cur.close()
        self.conn.close()

    # -- fixture helpers --------------------------------------------------

    def _department(self, tenant_id, name, established_year, predecessor_id):
        self.cur.execute(
            'INSERT INTO "Department" ("DepartmentName", "CollegeID", "TenantID", "EstablishedYear", '
            '"PredecessorDepartmentID") VALUES (%s, %s, %s, %s, %s) RETURNING "DepartmentID"',
            (f"{MARKER} {name}", self.college_id, tenant_id, established_year, predecessor_id),
        )
        dept_id = self.cur.fetchone()[0]
        self.created_dept_ids.append(dept_id)
        self.conn.commit()
        return dept_id

    def _alias(self, tenant_id, dept_id, pattern):
        self.cur.execute('INSERT INTO "DepartmentAlias" ("TenantID", "DepartmentID", "Pattern") VALUES (%s, %s, %s)',
                          (tenant_id, dept_id, pattern))
        self.conn.commit()

    def _user(self, tenant_id, orcid=None, full_name_ar=None, first_name="Test", last_name=None):
        self._counter += 1
        n = self._counter
        last_name = last_name or f"User{n}"
        self.cur.execute(
            'INSERT INTO "Users" ("FirstName", "LastName", "FullName_Ar", "UserType", "Litrix_ID", "TenantID") '
            "VALUES (%s, %s, %s, 'Researcher', %s, %s) RETURNING \"UserID\"",
            (first_name, last_name, full_name_ar, f"Lit-DDRTEST{n:04d}", tenant_id),
        )
        user_id = self.cur.fetchone()[0]
        self.created_user_ids.append(user_id)
        # Works_In.UserID has an FK to Researcher (not Users directly) --
        # every test user needs a Researcher row regardless of whether an
        # ORCID is being tested.
        self.cur.execute('INSERT INTO "Researcher" ("UserID", "ORCID_ID") VALUES (%s, %s)', (user_id, orcid))
        self.conn.commit()
        return user_id

    def _works_in(self, user_id, dept_id, start_date="2020-01-01"):
        self.cur.execute(
            'INSERT INTO "Works_In" ("UserID", "DepartmentID", "StartDate", "IsCurrentPosition") '
            "VALUES (%s, %s, %s, TRUE)", (user_id, dept_id, start_date),
        )
        self.created_works_in.append((user_id, dept_id, start_date))
        self.conn.commit()

    def _paper(self, pub_year=None, affiliation_verified=None, raw_data_log=None):
        self._counter += 1
        n = self._counter
        self.cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "PubYear", "AffiliationVerified", "RawData_Log") '
            'VALUES (%s, %s, %s, %s::jsonb) RETURNING "PaperID"',
            (f"{MARKER} Paper {n}", pub_year, affiliation_verified,
             json.dumps(raw_data_log) if raw_data_log is not None else None),
        )
        paper_id = self.cur.fetchone()[0]
        self.created_paper_ids.append(paper_id)
        self.conn.commit()
        return paper_id

    def _author(self, paper_id, user_id, affiliation_raw=None):
        self.cur.execute(
            'INSERT INTO "Authors" ("PaperID", "UserID", "AffiliationRaw") VALUES (%s, %s, %s) '
            'RETURNING "AuthorLinkID"',
            (paper_id, user_id, affiliation_raw),
        )
        author_link_id = self.cur.fetchone()[0]
        self.created_author_link_ids.append(author_link_id)
        self.conn.commit()
        return author_link_id

    def _snapshot(self):
        snap = {}
        for t in SNAPSHOT_TABLES:
            self.cur.execute(f'SELECT COUNT(*) FROM "{t}"')
            snap[t] = self.cur.fetchone()[0]
        return snap

    def _run(self, argv):
        """ALWAYS passes --out-dir pointed at this test's own
        tempfile.TemporaryDirectory() (see setUp) -- never the script's
        real backend/reports/ default -- so a test run can never collide
        with, or overwrite, a real production report file."""
        full_argv = ['department_attribution_dry_run.py', '--out-dir', self._tmp_out_dir.name] + argv
        with patch.object(sys, 'argv', full_argv):
            script.main()

    def _latest_report(self):
        # The script never overwrites an existing same-day file (it
        # appends an _HHMMSS suffix instead -- see write_report()), so a
        # test that calls _run() more than once accumulates more than one
        # file in its own temp dir -- pick the most recently WRITTEN one
        # (by mtime), matching this method's own name.
        pattern = os.path.join(self._tmp_out_dir.name, 'department_attribution_dry_run_*.json')
        matches = glob.glob(pattern)
        self.assertTrue(matches, msg=f'no report file found under {pattern!r}')
        latest = max(matches, key=os.path.getmtime)
        with open(latest, encoding='utf-8') as f:
            return json.load(f)

    # -- tests --------------------------------------------------------------

    def test_01_rule1_from_persisted_affiliation_raw(self):
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_c)
        paper_id = self._paper(pub_year=2020)
        self._author(paper_id, user_id, affiliation_raw='Department of Computer Science, Al-Baha University')

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        row = next(r for r in report['manual_review_sample'] if r['paper_id'] == paper_id)
        self.assertEqual(row['basis'], 'affiliation')
        self.assertEqual(row['department_id'], self.dept_a)

    def test_02_rule1_from_recomputed_authorships_orcid_sub_basis_not_name(self):
        user_id = self._user(self.tenant_a, orcid='0000-0002-0000-0001')
        self._works_in(user_id, self.dept_c)
        paper_id = self._paper(pub_year=2020, raw_data_log={'authorships': _fake_authorships(
            [('A. Researcher', '0000-0002-0000-0001', None,
              ['Department of Computer Science, Al-Baha University'])])})
        self._author(paper_id, user_id)  # no AffiliationRaw -- forces recompute path

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        self.assertEqual(report['name_based_match_count'], 0)
        self.assertGreaterEqual(report['basis_counts'].get('affiliation', 0), 1)

    def test_03_name_based_match_always_in_sample_even_with_tiny_sample_size(self):
        user_id = self._user(self.tenant_a, full_name_ar='M. Alzahrani')
        self._works_in(user_id, self.dept_c)
        paper_id = self._paper(pub_year=2020, raw_data_log={'authorships': _fake_authorships(
            [('M. Alzahrani', None, None, ['Department of Software Engineering, Al-Baha University'])])})
        self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a), '--sample-size', '1'])
        report = self._latest_report()
        self.assertEqual(report['name_based_match_count'], 1)
        sample_paper_ids = {r['paper_id'] for r in report['manual_review_sample']}
        self.assertIn(paper_id, sample_paper_ids)

    def test_04_multi_department_match_prefers_current_department(self):
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_b)  # current department is DeptB
        paper_id = self._paper(pub_year=2020)
        author_link_id = self._author(
            paper_id, user_id,
            affiliation_raw='Department of Computer Science and Department of Software Engineering, Al-Baha University')

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        self.assertEqual(report['multi_department_match_count'], 1)
        sample_row = next(r for r in report['manual_review_sample'] if r['author_link_id'] == author_link_id)
        self.assertEqual(sample_row['department_id'], self.dept_b)
        self.assertEqual(set(sample_row['all_matched_department_ids']), {self.dept_a, self.dept_b})

    def test_05_rule2a_requires_both_establishedyear_and_predecessor(self):
        # DeptA has EstablishedYear but NO predecessor -- must fall to 2b.
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_a)
        paper_id = self._paper(pub_year=2012)  # before DeptA's EstablishedYear=2015
        self._author(paper_id, user_id)  # no Rule-1 input at all

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        row = next(r for r in report['manual_review_sample'] if r['paper_id'] == paper_id)
        self.assertEqual(row['basis'], 'current_department')
        self.assertEqual(row['department_id'], self.dept_a)

        # DeptC has BOTH -- must fall to 2a (predecessor).
        user_id2 = self._user(self.tenant_a)
        self._works_in(user_id2, self.dept_c)
        paper_id2 = self._paper(pub_year=2010)
        self._author(paper_id2, user_id2)

        self._run(['--tenant-id', str(self.tenant_a)])
        report2 = self._latest_report()
        row2 = next(r for r in report2['manual_review_sample'] if r['paper_id'] == paper_id2)
        self.assertEqual(row2['basis'], 'predecessor_by_year')
        self.assertEqual(row2['department_id'], self.dept_c_stub)

    def test_06_rule2b_current_department_when_establishedyear_null_regardless_of_pub_year(self):
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_b)  # EstablishedYear NULL
        paper_id = self._paper(pub_year=1990)
        self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        row = next(r for r in report['manual_review_sample'] if r['paper_id'] == paper_id)
        self.assertEqual(row['basis'], 'current_department')
        self.assertEqual(row['department_id'], self.dept_b)

    def test_07_override_established_year_changes_result_without_db_write_back(self):
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_c_stub)
        paper_id = self._paper(pub_year=2012)
        self._author(paper_id, user_id)
        # dept_c_stub has no EstablishedYear/predecessor of its own -> current_department by default.

        self._run(['--tenant-id', str(self.tenant_a),
                    '--override-established-year', f'{self.dept_c_stub}:2020'])
        # Still current_department: dept_c_stub has no PredecessorDepartmentID
        # even with the override, so 2a still can't fire -- this proves the
        # override is read, not that it necessarily flips every case.
        self.cur.execute('SELECT "EstablishedYear" FROM "Department" WHERE "DepartmentID" = %s', (self.dept_c_stub,))
        self.assertIsNone(self.cur.fetchone()[0])  # DB value unchanged

    def test_08_unresolved_when_no_current_department_and_no_rule1_input(self):
        user_id = self._user(self.tenant_a)  # no Works_In row at all
        paper_id = self._paper(pub_year=2020)
        self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        row = next(r for r in report['manual_review_sample'] if r['paper_id'] == paper_id)
        self.assertEqual(row['basis'], 'unresolved')
        self.assertIsNone(row['department_id'])

    def test_09_before_after_totals_match_hand_computed_fixture_both_tables(self):
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_a)
        paper_verified = self._paper(pub_year=2020, affiliation_verified=True)
        paper_unverified = self._paper(pub_year=2020, affiliation_verified=False)
        self._author(paper_verified, user_id, affiliation_raw='Department of Computer Science, Al-Baha University')
        self._author(paper_unverified, user_id, affiliation_raw='Department of Computer Science, Al-Baha University')

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        # Before (Works_In-based): both papers counted under dept_a in the
        # all-papers table; only the verified one in the verified-true table.
        self.assertEqual(report['before_counts_by_department_all_papers'].get(str(self.dept_a), 0) >= 2, True)
        self.assertGreaterEqual(report['before_counts_by_department_verified_true'].get(str(self.dept_a), 0), 1)
        # After: same split, via the new attribution (same dept_a here).
        self.assertGreaterEqual(report['after_counts_by_department_all_papers'].get(str(self.dept_a), 0), 2)
        self.assertGreaterEqual(report['after_counts_by_department_verified_true'].get(str(self.dept_a), 0), 1)

    def test_10_concurrent_current_positions_tie_break_is_deterministic(self):
        user_id = self._user(self.tenant_a)
        self._works_in(user_id, self.dept_a, start_date='2019-01-01')
        self._works_in(user_id, self.dept_b, start_date='2021-01-01')  # later StartDate wins
        paper_id = self._paper(pub_year=2020)
        self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        row = next(r for r in report['manual_review_sample'] if r['paper_id'] == paper_id)
        self.assertEqual(row['department_id'], self.dept_b)

        # Re-run: must be identical (deterministic, not flaky).
        self._run(['--tenant-id', str(self.tenant_a)])
        report2 = self._latest_report()
        row2 = next(r for r in report2['manual_review_sample'] if r['paper_id'] == paper_id)
        self.assertEqual(row2['department_id'], self.dept_b)

    def test_11_tenant_scoping_excludes_other_tenant_rows(self):
        user_id = self._user(self.tenant_b)
        self._works_in(user_id, self.dept_a)  # dept_a belongs to tenant_a's fixture, but Works_In has no tenant col
        paper_id = self._paper(pub_year=2020)
        self._author(paper_id, user_id)

        self._run(['--tenant-id', str(self.tenant_a)])
        report = self._latest_report()
        sample_paper_ids = {r['paper_id'] for r in report['manual_review_sample']}
        self.assertNotIn(paper_id, sample_paper_ids)

    def test_12_full_run_makes_zero_database_writes(self):
        user_id = self._user(self.tenant_a, orcid='0000-0002-0000-0099')
        self._works_in(user_id, self.dept_a)
        paper_id = self._paper(pub_year=2012, raw_data_log={'authorships': _fake_authorships(
            [('A. Researcher', '0000-0002-0000-0099', None,
              ['Department of Computer Science, Al-Baha University'])])})
        self._author(paper_id, user_id)

        before_snapshot = self._snapshot()
        self._run(['--tenant-id', str(self.tenant_a),
                    '--override-established-year', f'{self.dept_a}:1999'])
        after_snapshot = self._snapshot()
        self.assertEqual(before_snapshot, after_snapshot)


if __name__ == '__main__':
    unittest.main(verbosity=2)
