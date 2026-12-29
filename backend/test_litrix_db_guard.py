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
import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import (  # noqa: E402
    ProductionGuardError, guard_host, require_explicit_local, resolve_host,
)

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))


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
        self._old_env = {
            k: os.environ.pop(k, None)
            for k in ('LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS')
        }

    def tearDown(self):
        for k, old in self._old_env.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old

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

    def test_render_true_allows_remote_host_without_flag(self):
        os.environ['RENDER'] = 'true'
        guard_host('ep-fragrant-violet.neon.tech')  # must not raise

    def test_github_actions_true_allows_remote_host_without_flag(self):
        os.environ['GITHUB_ACTIONS'] = 'true'
        guard_host('ep-fragrant-violet.neon.tech')  # must not raise

    def test_render_wrong_value_still_refuses(self):
        os.environ['RENDER'] = '1'  # Render sets the literal string 'true', not '1'
        with self.assertRaises(ProductionGuardError):
            guard_host('some-remote-host')

    def test_neither_flag_nor_deployed_context_refuses(self):
        with self.assertRaises(ProductionGuardError):
            guard_host('some-remote-host')

    def test_refuses_before_any_connection_attempt(self):
        # No psycopg2 import/connect happens anywhere in this module or in
        # guard_host() itself -- if this test can even be collected and run
        # without a database available, that already demonstrates it.
        with self.assertRaises(ProductionGuardError):
            guard_host('production.example.com')


class RequireExplicitLocalTests(unittest.TestCase):
    """2026-12-12 -- guardrail against the opposite incident: an empty
    DATABASE_URL (e.g. an interactive prompt left blank) silently sent an
    apply run to the local DB_* Postgres instead of refusing outright.
    Like GuardHostTests above, this never opens a real connection --
    require_explicit_local() must refuse (or allow) before any
    psycopg2.connect call is reached."""

    def setUp(self):
        self._old_url = os.environ.pop('DATABASE_URL', None)

    def tearDown(self):
        if self._old_url is None:
            os.environ.pop('DATABASE_URL', None)
        else:
            os.environ['DATABASE_URL'] = self._old_url

    def test_empty_database_url_without_local_flag_refuses(self):
        os.environ['DATABASE_URL'] = ''
        with self.assertRaises(ProductionGuardError):
            require_explicit_local(False)

    def test_missing_database_url_without_local_flag_refuses(self):
        # Key absent entirely (not just empty) -- same refusal either way.
        with self.assertRaises(ProductionGuardError):
            require_explicit_local(False)

    def test_refusal_is_a_system_exit(self):
        os.environ['DATABASE_URL'] = ''
        with self.assertRaises(SystemExit):
            require_explicit_local(False)

    def test_empty_database_url_with_local_flag_proceeds(self):
        os.environ['DATABASE_URL'] = ''
        require_explicit_local(True)  # must not raise

    def test_non_empty_database_url_without_local_flag_proceeds(self):
        os.environ['DATABASE_URL'] = 'postgres://user:pass@prod.example.com:5432/db'
        require_explicit_local(False)  # must not raise -- a real target was given

    def test_prints_target_host_as_first_line_when_refusing(self):
        os.environ['DATABASE_URL'] = ''
        os.environ['DB_HOST'] = 'some-local-dev-host'
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                with self.assertRaises(ProductionGuardError):
                    require_explicit_local(False)
        finally:
            os.environ.pop('DB_HOST', None)
        first_line = buf.getvalue().splitlines()[0]
        self.assertEqual(first_line, 'Target DB host: some-local-dev-host')

    def test_prints_target_host_as_first_line_when_proceeding(self):
        os.environ['DATABASE_URL'] = 'postgres://user:pass@ep-fragrant-violet.neon.tech:5432/db'
        buf = io.StringIO()
        with redirect_stdout(buf):
            require_explicit_local(False)
        first_line = buf.getvalue().splitlines()[0]
        self.assertEqual(first_line, 'Target DB host: ep-fragrant-violet.neon.tech')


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
        # db() reads .env first; this test must not.
        with patch('litrix_db._load_dotenv_once'), patch('litrix_db.psycopg2.connect') as connect:
            with self.assertRaises(ProductionGuardError):
                db()
        connect.assert_not_called()


class SubprocessInheritanceTests(unittest.TestCase):
    """accounts/sync_views.py spawns scrapers/orcid.py etc. via
    subprocess.run(..., env=os.environ.copy()) -- confirms the guard
    actually sees RENDER through that exact inheritance path (a real
    child process), not just when checked in-process."""

    _CHECK_SNIPPET = (
        "import sys; sys.path.insert(0, {backend!r}); "
        "from litrix_db import guard_host; "
        "guard_host('ep-fragrant-violet.neon.tech')"
    ).format(backend=BACKEND_DIR)

    def _run_child(self, extra_env):
        env = os.environ.copy()
        for k in ('LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS'):
            env.pop(k, None)
        env.update(extra_env)
        return subprocess.run(
            [sys.executable, '-c', self._CHECK_SNIPPET],
            env=env, capture_output=True, text=True, timeout=30,
        )

    def test_subprocess_on_render_is_allowed(self):
        result = self._run_child({'RENDER': 'true'})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_subprocess_without_render_is_refused(self):
        result = self._run_child({})
        self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
