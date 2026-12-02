# Phase 3.6, Slice 3 -- scrapers/manual.py's own
# _maybe_verify_created_or_updated_papers(): the in-process (never a
# subprocess) call into affiliation_verifier.cmd_verify(), scoped by
# import_run_id, ONLY when this run actually created/updated at least
# one paper.
#
# Fully mocked -- NO real database connection is ever opened here
# (manual.db and psycopg2.connect are both patched), and
# affiliation_verifier.cmd_verify is patched too, so this file never
# runs a real verification pass or depends on ANY environment variable
# (DATABASE_URL, DB_*) resolving to a safe test database. This is
# deliberate: unlike this file's sibling test_import_provenance_
# manual_scrape.py (which hardcodes ::1:5433/litrix_mt_test for manual.db),
# affiliation_verifier.DB_KWARGS is built from the real ambient
# environment at ITS OWN import time -- letting psycopg2.connect(**that)
# actually run here could reach a completely different database.
#
# manual.py imports affiliation_verifier LAZILY, inside
# _maybe_verify_created_or_updated_papers() itself (Slice 3 fix,
# 2026-12-02) -- there is no module-level `manual.affiliation_verifier`
# attribute to patch any more. This file imports the real
# affiliation_verifier module directly (same module object Python's
# import cache will hand back to manual.py's own `import
# affiliation_verifier` statement) and patches ITS attributes instead.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_manual_auto_verify_trigger.py
import builtins
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, "scrapers"))

import manual  # noqa: E402 -- backend/scrapers/manual.py
import affiliation_verifier  # noqa: E402 -- backend/affiliation_verifier.py


class _FakeCountCursor:
    def __init__(self, count):
        self._count = count
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return (self._count,)


class _FakeCountConnection:
    def __init__(self, count):
        self._cur = _FakeCountCursor(count)

    def cursor(self):
        return self._cur

    def close(self):
        pass


class MaybeVerifyCreatedOrUpdatedPapersTests(unittest.TestCase):
    def test_zero_touched_skips_entirely_no_connect_no_cmd_verify(self):
        with patch.object(manual, 'db', return_value=_FakeCountConnection(0)), \
             patch.object(manual.psycopg2, 'connect') as mock_connect, \
             patch.object(affiliation_verifier, 'cmd_verify') as mock_cmd_verify:
            manual._maybe_verify_created_or_updated_papers(42)  # must not raise

        mock_connect.assert_not_called()
        mock_cmd_verify.assert_not_called()

    def test_at_least_one_touched_connects_and_calls_cmd_verify_scoped_by_import_run(self):
        fake_verify_conn = MagicMock()
        with patch.object(manual, 'db', return_value=_FakeCountConnection(3)), \
             patch.object(manual.psycopg2, 'connect', return_value=fake_verify_conn) as mock_connect, \
             patch.object(affiliation_verifier, 'DB_KWARGS', {'dsn': 'fake'}), \
             patch.object(affiliation_verifier, 'cmd_verify') as mock_cmd_verify:
            manual._maybe_verify_created_or_updated_papers(42)

        mock_connect.assert_called_once_with(connect_timeout=15, dsn='fake')
        mock_cmd_verify.assert_called_once()
        call_conn, call_args = mock_cmd_verify.call_args[0]
        self.assertIs(call_conn, fake_verify_conn)
        self.assertEqual(call_args.import_run, 42)
        self.assertTrue(call_args.apply)
        self.assertIsNone(call_args.paper_id)
        self.assertIsNone(call_args.source)
        self.assertTrue(call_args.resume)
        self.assertFalse(call_args.re_verify)
        fake_verify_conn.close.assert_called_once()

    def test_count_check_failure_is_caught_never_raises_and_skips_cmd_verify(self):
        broken_cursor = MagicMock()
        broken_cursor.execute.side_effect = RuntimeError("DB is on fire")
        broken_conn = MagicMock()
        broken_conn.cursor.return_value = broken_cursor
        with patch.object(manual, 'db', return_value=broken_conn), \
             patch.object(manual.psycopg2, 'connect') as mock_connect, \
             patch.object(affiliation_verifier, 'cmd_verify') as mock_cmd_verify:
            manual._maybe_verify_created_or_updated_papers(42)  # must not raise

        mock_connect.assert_not_called()
        mock_cmd_verify.assert_not_called()
        broken_conn.close.assert_called_once()

    def test_connect_failure_is_caught_never_raises(self):
        with patch.object(manual, 'db', return_value=_FakeCountConnection(1)), \
             patch.object(manual.psycopg2, 'connect', side_effect=RuntimeError("no route to host")), \
             patch.object(affiliation_verifier, 'cmd_verify') as mock_cmd_verify:
            manual._maybe_verify_created_or_updated_papers(42)  # must not raise

        mock_cmd_verify.assert_not_called()

    def test_cmd_verify_failure_is_caught_never_raises_connection_still_closed(self):
        fake_verify_conn = MagicMock()
        with patch.object(manual, 'db', return_value=_FakeCountConnection(1)), \
             patch.object(manual.psycopg2, 'connect', return_value=fake_verify_conn), \
             patch.object(affiliation_verifier, 'cmd_verify', side_effect=RuntimeError("tier blew up")):
            manual._maybe_verify_created_or_updated_papers(42)  # must not raise

        fake_verify_conn.close.assert_called_once()

    def test_import_raising_system_exit_is_caught_never_raises_no_connect(self):
        """Simulates affiliation_verifier's own module-level DB-config
        loader calling sys.exit() (SystemExit, not a plain Exception)
        during manual.py's lazy `import affiliation_verifier` statement.
        manual.py's run must still complete normally -- the COUNT check
        (manual.db) must never even be reached, since there is nothing
        this function could do with the module even if it tried."""
        original_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == 'affiliation_verifier':
                raise SystemExit(1)
            return original_import(name, *args, **kwargs)

        with patch('builtins.__import__', side_effect=fake_import), \
             patch.object(manual, 'db') as mock_db:
            manual._maybe_verify_created_or_updated_papers(42)  # must not raise

        mock_db.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
