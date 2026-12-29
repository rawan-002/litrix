"""Tests for the --tenant-id / --all-tenants gate on fetch_scholar_interests.

Mirrors the existing convention in this codebase (see
analytics/test_tenant_isolation.py, tools/test_merge_approval.py): plain
unittest, no real DB connection ever opened, assertions on the actual SQL
text and bound params passed to cursor.execute(sql, params) rather than on
query results.

`scholarly` is mocked out at import time so this suite runs without the
package installed and never makes a network call - these tests only cover
the researcher-selection query and the required/mutually-exclusive flag
gate, not the Scholar-scraping logic.

Run: cd backend && python analytics/management/commands/test_fetch_scholar_interests.py
"""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

# Stub out `scholarly` before the command module (which imports it lazily
# inside handle(), but we still want the import to succeed) is exercised.
sys.modules.setdefault('scholarly', MagicMock())

import django  # noqa: E402
django.setup()

from analytics.management.commands.fetch_scholar_interests import Command  # noqa: E402


def _base_opts(**overrides):
    opts = {
        'limit': None, 'scholar_id': None, 'force': False,
        'dry_run': False, 'sleep': 2.5, 'use_proxy': False,
        'tenant_id': None, 'all_tenants': False,
    }
    opts.update(overrides)
    return opts


class _FakeCursor:
    """Records every execute() call; fetchall() always returns no rows so
    handle() exits right after the selection query, before touching
    Scholar at all."""
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, list(params) if params is not None else []))

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FetchScholarInterestsTenantGateTests(unittest.TestCase):

    def _run(self, **opt_overrides):
        cmd = Command()
        fake_cursor = _FakeCursor()
        fake_connection = MagicMock()
        fake_connection.cursor.return_value = fake_cursor
        with patch(
            'analytics.management.commands.fetch_scholar_interests.connection',
            fake_connection,
        ):
            cmd.handle(**_base_opts(**opt_overrides))
        return fake_cursor, fake_connection

    def test_tenant_id_adds_tenantid_filter_with_correct_param(self):
        cursor, conn = self._run(tenant_id=7)
        self.assertTrue(conn.cursor.called,
                         "a specific tenant_id must still run the selection query")
        self.assertEqual(len(cursor.calls), 1)
        sql, params = cursor.calls[0]
        self.assertIn('AND u."TenantID" = %s', sql)
        self.assertEqual(params, [7])

    def test_all_tenants_keeps_existing_global_behaviour(self):
        cursor, conn = self._run(all_tenants=True)
        self.assertTrue(conn.cursor.called,
                         "--all-tenants must still run the selection query")
        self.assertEqual(len(cursor.calls), 1)
        sql, params = cursor.calls[0]
        self.assertNotIn('"TenantID"', sql)
        self.assertEqual(params, [])

    def test_neither_flag_refuses_to_run(self):
        cursor, conn = self._run(tenant_id=None, all_tenants=False)
        self.assertFalse(conn.cursor.called,
                          "must refuse before ever touching the database")

    def test_both_flags_refuses_to_run(self):
        cursor, conn = self._run(tenant_id=7, all_tenants=True)
        self.assertFalse(conn.cursor.called,
                          "must refuse before ever touching the database")

    def test_tenant_id_zero_is_rejected(self):
        cursor, conn = self._run(tenant_id=0)
        self.assertFalse(conn.cursor.called,
                          "tenant_id=0 is not a valid TenantID and must be "
                          "rejected before opening a database connection")

    def test_tenant_id_negative_is_rejected(self):
        cursor, conn = self._run(tenant_id=-1)
        self.assertFalse(conn.cursor.called,
                          "a negative tenant_id must be rejected before "
                          "opening a database connection")

    def test_positive_tenant_id_with_all_tenants_is_rejected(self):
        cursor, conn = self._run(tenant_id=3, all_tenants=True)
        self.assertFalse(conn.cursor.called,
                          "a positive --tenant-id combined with --all-tenants "
                          "is still mutually exclusive and must be rejected "
                          "before opening a database connection")


if __name__ == '__main__':
    unittest.main()
