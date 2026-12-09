# 2026-12-09 -- unit tests for litrix_db.py's production guard, added after
# a migration was accidentally run against Neon because DATABASE_URL was
# left set in .env from unrelated manual work. These tests never open a
# real connection -- guard_host() must refuse (or allow) before any
# psycopg2.connect call is reached, so there is nothing here to point at a
# real database.
#
# How to run this file:
#   cd backend
#   python test_litrix_db_guard.py
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import ProductionGuardError, guard_host, resolve_host  # noqa: E402


class ResolveHostTests(unittest.TestCase):
    def test_from_url_hostname(self):
        self.assertEqual(
            resolve_host('postgres://user:pass@ep-fragrant-violet.neon.tech:5432/db'),
            'ep-fragrant-violet.neon.tech',
        )

    def test_from_ipv6_url_strips_brackets(self):
        self.assertEqual(resolve_host('postgres://user:pass@[::1]:5433/db'), '::1')

    def test_no_url_falls_back_to_db_host_env(self):
        old = os.environ.get('DB_HOST')
        try:
            os.environ['DB_HOST'] = 'some-remote-host'
            self.assertEqual(resolve_host(None), 'some-remote-host')
        finally:
            if old is None:
                os.environ.pop('DB_HOST', None)
            else:
                os.environ['DB_HOST'] = old

    def test_no_url_no_db_host_defaults_localhost(self):
        old = os.environ.pop('DB_HOST', None)
        try:
            self.assertEqual(resolve_host(None), 'localhost')
        finally:
            if old is not None:
                os.environ['DB_HOST'] = old


class GuardHostTests(unittest.TestCase):
    def setUp(self):
        self._old_allow = os.environ.pop('LITRIX_ALLOW_PROD', None)

    def tearDown(self):
        if self._old_allow is None:
            os.environ.pop('LITRIX_ALLOW_PROD', None)
        else:
            os.environ['LITRIX_ALLOW_PROD'] = self._old_allow

    def test_localhost_always_allowed(self):
        guard_host('localhost')  # must not raise

    def test_loopback_ip_always_allowed(self):
        guard_host('127.0.0.1')

    def test_ipv6_loopback_always_allowed(self):
        guard_host('::1')

    def test_remote_host_without_flag_refuses(self):
        with self.assertRaises(ProductionGuardError):
            guard_host('ep-fragrant-violet-alciwd6u-pooler.c-3.eu-central-1.aws.neon.tech')

    def test_remote_host_without_flag_is_a_system_exit(self):
        # ProductionGuardError IS a SystemExit -- callers that only know to
        # catch/expect SystemExit (argparse-style scripts) still see it.
        with self.assertRaises(SystemExit):
            guard_host('some-remote-host')

    def test_remote_host_with_flag_allowed(self):
        os.environ['LITRIX_ALLOW_PROD'] = '1'
        guard_host('some-remote-host')  # must not raise

    def test_remote_host_with_wrong_flag_value_still_refuses(self):
        os.environ['LITRIX_ALLOW_PROD'] = 'true'  # only the literal '1' counts
        with self.assertRaises(ProductionGuardError):
            guard_host('some-remote-host')

    def test_refuses_before_any_connection_attempt(self):
        # No psycopg2 import/connect happens anywhere in this module or in
        # guard_host() itself -- if this test can even be collected and run
        # without a database available, that already demonstrates it.
        with self.assertRaises(ProductionGuardError):
            guard_host('production.example.com')


class DbFunctionGuardIntegrationTests(unittest.TestCase):
    """db() itself must consult the guard before connecting -- exercised
    via DATABASE_URL pointed at a non-local host, never a real one."""

    def setUp(self):
        self._old_url = os.environ.pop('DATABASE_URL', None)
        self._old_allow = os.environ.pop('LITRIX_ALLOW_PROD', None)

    def tearDown(self):
        for name, old in (('DATABASE_URL', self._old_url), ('LITRIX_ALLOW_PROD', self._old_allow)):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    def test_db_refuses_remote_url_without_flag(self):
        from litrix_db import db
        os.environ['DATABASE_URL'] = 'postgres://user:pass@prod.example.com:5432/db'
        with self.assertRaises(ProductionGuardError):
            db()


if __name__ == '__main__':
    unittest.main(verbosity=2)
