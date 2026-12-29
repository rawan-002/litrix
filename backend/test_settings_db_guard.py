# litrix_backend.settings refuses a database that is not on this machine, unless
# LITRIX_ALLOW_PROD=1 or the code runs on Render / GitHub Actions.
#
# Hosts are invented. Every case runs in a child process where .env is never read
# (load_dotenv does nothing) and psycopg2.connect only prints and stops, so no
# connection can be opened.
#
#   cd backend
#   python test_settings_db_guard.py
import os
import subprocess
import sys
import unittest

BACKEND = os.path.dirname(os.path.abspath(__file__))
REMOTE = 'postgres://user:pass@db.invented-host.example:5432/invented'
LOCAL = 'postgres://user:pass@localhost:5432/invented'

SAFE = '''
import os, runpy, sys
sys.path.insert(0, os.getcwd())
import dotenv, psycopg2
dotenv.load_dotenv = lambda *a, **k: False
def connect(*a, **k):
    print("CONNECT", k.get("host"), flush=True)
    os._exit(9)
psycopg2.connect = connect
'''
LOAD = '''
from django.conf import settings
print("LOADED", settings.DATABASES["default"]["HOST"])
'''


def command(*argv):
    return f'sys.argv = {list(argv)!r}\nrunpy.run_path(sys.argv[0], run_name="__main__")\n'


class SettingsGuardTests(unittest.TestCase):
    def run_child(self, code=LOAD, **env):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ('LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS', 'DATABASE_URL')
                 and not k.startswith(('DB_', 'DJANGO_'))}
        return subprocess.run(
            [sys.executable, '-c', SAFE + code], cwd=BACKEND, capture_output=True, text=True, timeout=60,
            encoding='utf-8', errors='replace',
            env={**clean, 'DJANGO_SETTINGS_MODULE': 'litrix_backend.settings',
                 'DJANGO_SECRET_KEY': 'invented-for-this-test',
                 'PYTHONIOENCODING': 'utf-8',     # collectstatic prints the path of this folder
                 **env})

    def assert_refused(self, result):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("target host is 'db.invented-host.example'", result.stderr)
        self.assertNotIn('LOADED', result.stdout)
        self.assertNotIn('CONNECT', result.stdout)

    def assert_loaded(self, result, host):
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f'LOADED {host}'), result.stderr)

    def test_a_remote_database_url_is_refused(self):
        self.assert_refused(self.run_child(DATABASE_URL=REMOTE))
        self.assert_refused(self.run_child(DATABASE_URL=REMOTE, DB_HOST='localhost'))

    def test_a_remote_db_host_is_refused(self):
        self.assert_refused(self.run_child(DB_HOST='db.invented-host.example'))
        self.assert_refused(self.run_child(DB_HOST='db.invented-host.example', DATABASE_URL=''))

    def test_manage_py_is_refused_before_it_connects(self):
        self.assert_refused(self.run_child(command('manage.py', 'migrate', '--no-input'), DATABASE_URL=REMOTE))

    def test_a_local_database_loads(self):
        self.assert_loaded(self.run_child(), 'localhost')
        self.assert_loaded(self.run_child(DATABASE_URL=LOCAL), 'localhost')
        # Django uses DATABASE_URL and ignores DB_HOST, and so does the guard.
        self.assert_loaded(self.run_child(DATABASE_URL=LOCAL, DB_HOST='db.invented-host.example'), 'localhost')

    def test_render_github_actions_and_the_flag_load_a_remote_database(self):
        for name, value in (('RENDER', 'true'), ('GITHUB_ACTIONS', 'true'), ('LITRIX_ALLOW_PROD', '1')):
            with self.subTest(name):
                self.assert_loaded(self.run_child(DATABASE_URL=REMOTE, **{name: value}), 'db.invented-host.example')

    def test_the_render_commands_pass_the_guard(self):
        # build.sh: migrate and apply_migration.py get as far as connecting.
        for argv in (('manage.py', 'migrate', '--no-input'),
                     ('apply_migration.py', 'analytics/migrations/sprint9_research_interests.sql')):
            with self.subTest(argv[0]):
                result = self.run_child(command(*argv), DATABASE_URL=REMOTE, RENDER='true')
                self.assertEqual(result.returncode, 9, result.stderr)
                self.assertIn('CONNECT db.invented-host.example', result.stdout)
        # collectstatic, and the module gunicorn loads, need no connection.
        for code in (command('manage.py', 'collectstatic', '--no-input', '--dry-run'),
                     'from litrix_backend.wsgi import application\nassert callable(application)\n'):
            result = self.run_child(code, DATABASE_URL=REMOTE, RENDER='true')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('CONNECT', result.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
