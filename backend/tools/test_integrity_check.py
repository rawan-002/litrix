# tools/integrity_check.py -- real-DB tests of the Authors link checks. Every test
# runs in one transaction that is rolled back. Counts are compared before and after
# the fixture rows, so other rows in the test database do not matter.
#
# Hard requirement: only ever ::1:5433/litrix_mt_test -- never production, and .env
# is never read (litrix_db.db() is not called).
#
# Usage (from backend/):  python tools/test_integrity_check.py
import io
import os
import sys
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, 'tools'))

import psycopg2  # noqa: E402

import integrity_check as script  # noqa: E402

TENANT, PAPER, USER, MISSING = 9908001, 9908201, 9908101, 9908999
ARGS = Namespace(max_internal_authors=10, max_orphan_ratio=0.60, max_zero_paper_researchers=45)


class AuthorLinkTests(unittest.TestCase):

    def setUp(self):
        self.conn = psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.cur = self.conn.cursor()
        self.cur.execute('INSERT INTO "Tenant" ("TenantID", "Name", "Slug") VALUES (%s, %s, %s)',
                         (TENANT, 'Integrity test', 'integrity-test'))
        self.cur.execute('INSERT INTO "Users" ("UserID", "TenantID", "FirstName", "LastName", "Email", "UserType") '
                         "VALUES (%s, %s, 'Ali', 'Harbi', 'integrity@test.invalid', 'Researcher')", (USER, TENANT))
        self.cur.execute('INSERT INTO "ResearchPaper" ("PaperID", "TenantID", "Title") VALUES (%s, %s, %s)',
                         (PAPER, TENANT, 'Integrity check fixture paper'))
        self.before = self.checks()

    def checks(self):
        return {f['key']: f for f in script.run_checks(self.cur, ARGS)}

    def link(self, paper_id, user_id):
        self.cur.execute('INSERT INTO "Authors" ("PaperID", "UserID", "AuthorNameRaw") VALUES (%s, %s, %s)',
                         (paper_id, user_id, 'Fixture, Author'))

    def link_without_foreign_keys(self, paper_id, user_id):
        # The foreign keys reject such a row, so they are switched off for this
        # insert only; the setting ends with the transaction.
        self.cur.execute("SET LOCAL session_replication_role = 'replica'")
        self.link(paper_id, user_id)
        self.cur.execute("SET LOCAL session_replication_role = 'origin'")

    def added(self, key):
        return self.checks()[key]['count'] - self.before[key]['count']

    def test_a_coauthor_without_a_user_is_only_reported(self):
        self.link(PAPER, None)
        self.link(PAPER, None)
        self.link(PAPER, USER)
        self.assertEqual(self.added('dangling_author_links'), 0)
        self.assertEqual(self.added('coauthors_without_user'), 2)
        found = self.checks()['coauthors_without_user']
        self.assertEqual((found['tier'], found['ok']), ('WATCH', True))

    def test_a_missing_user_fails(self):
        self.link_without_foreign_keys(PAPER, MISSING)
        self.assertEqual(self.added('dangling_author_links'), 1)
        found = self.checks()['dangling_author_links']
        self.assertEqual((found['tier'], found['ok']), ('HARD', False))
        self.assertEqual(self.added('coauthors_without_user'), 0)

    def test_a_missing_paper_fails_with_and_without_a_user(self):
        self.link_without_foreign_keys(MISSING, USER)
        self.link_without_foreign_keys(MISSING, None)
        self.assertEqual(self.added('dangling_author_links'), 2)
        self.assertFalse(self.checks()['dangling_author_links']['ok'])

    def test_the_foreign_keys_reject_both_cases(self):
        for paper_id, user_id in ((PAPER, MISSING), (MISSING, USER)):
            self.cur.execute('SAVEPOINT fk')
            with self.assertRaises(psycopg2.errors.ForeignKeyViolation):
                self.link(paper_id, user_id)
            self.cur.execute('ROLLBACK TO SAVEPOINT fk')

    def exit_code(self):
        conn = mock.MagicMock()
        conn.cursor.return_value.__enter__.return_value = self.cur
        out = io.StringIO()
        # --strict is left out: other rows of the test database may pass a ceiling.
        with mock.patch.object(script, 'db', return_value=conn), \
                mock.patch.object(sys, 'argv', ['integrity_check.py']), \
                redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            script.main()
        return stop.exception.code, out.getvalue()

    def test_exit_code_of_the_daily_run(self):
        if any(f['tier'] == 'HARD' and not f['ok'] for f in self.before.values()):
            self.skipTest('the test database already fails a HARD check')
        self.link(PAPER, None)
        code, out = self.exit_code()
        self.assertEqual(code, 0, out)
        self.assertIn('Co-authors without a user account', out)
        self.link_without_foreign_keys(PAPER, MISSING)
        self.assertEqual(self.exit_code()[0], 1)


if __name__ == '__main__':
    unittest.main()
