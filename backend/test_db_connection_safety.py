# 2026-12-12 -- guardrail against the exact incident this was written
# after: a test file connected via a raw `psycopg2.connect(dsn=os.environ
# ['DATABASE_URL'])`, bypassing litrix_db.guard_host() entirely. Because
# importing a module that (transitively) imports litrix_db used to run
# load_dotenv() at import time, os.environ['DATABASE_URL'] could be
# silently populated from the repo-root .env (a Neon production URL) even
# though nobody exported it -- a `skipUnless(os.environ.get('DATABASE_URL'))`
# guard then saw a non-empty value and the unguarded psycopg2.connect()
# used it directly. litrix_db.py's load_dotenv() is now lazy (only inside
# db(), which always calls guard_host() first -- see its own docstring),
# but this test is the structural backstop: every test_*.py file's own
# direct psycopg2.connect() call must use ONLY the hardcoded local DSN
# (host="::1", port=5433, dbname="litrix_mt_test"), never anything built
# from an environment variable, so a future test file cannot reintroduce
# this class of bug even if litrix_db.py's own protection were ever
# weakened or bypassed again.
#
# Scope: this checks the mechanical connect() call itself, not every
# textual mention of "DATABASE_URL" (several test_*.py files mention it
# in comments/docstrings, or read it only for Django's own test-settings
# machinery, which always creates/destroys its own throwaway test DB
# regardless -- a different, already-safe mechanism). The real danger is
# a raw psycopg2.connect() fed anything other than the fixed local DSN;
# that is what this test enforces, with no exceptions.
#
# Usage: python test_db_connection_safety.py
import ast
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

CANONICAL_KWARGS = {
    'host': '::1',
    'port': 5433,
    'dbname': 'litrix_mt_test',
    'user': 'postgres',
}


def find_test_files():
    out = []
    for root, dirs, files in os.walk(BACKEND_DIR):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', '__pycache__', 'venv', '.venv')]
        for name in files:
            if name.startswith('test_') and name.endswith('.py'):
                out.append(os.path.join(root, name))
    return out


def _literal(node):
    try:
        return ast.literal_eval(node)
    except Exception:
        return _NOT_LITERAL


_NOT_LITERAL = object()


def connect_call_violations(path):
    """Parse `path` with ast (never a naive text grep, so a comment or
    docstring mentioning psycopg2.connect never triggers a false
    positive) and return a list of (lineno, reason) for every
    `psycopg2.connect(...)` call whose arguments are not exactly the
    canonical hardcoded local DSN."""
    with open(path, 'r', encoding='utf-8') as f:
        source = f.read()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return [(0, 'file has a syntax error, could not be parsed')]

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_connect = (
            (isinstance(func, ast.Attribute) and func.attr == 'connect')
            or (isinstance(func, ast.Name) and func.id == 'connect')
        )
        if not is_connect:
            continue
        # Only psycopg2.connect (module.connect / imported connect) --
        # bare attribute access named "connect" on something unrelated
        # (e.g. a mock) would be a false positive, so require either the
        # dotted form `psycopg2.connect` or a top-level `connect` name
        # that this file imported from psycopg2.
        if isinstance(func, ast.Attribute):
            if not (isinstance(func.value, ast.Name) and func.value.id == 'psycopg2'):
                continue

        if node.args:
            violations.append((node.lineno, 'positional argument to connect() -- must use keyword args only'))
            continue

        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                violations.append((node.lineno, '**kwargs expansion into connect() -- cannot verify statically'))
                break
            kwargs[kw.arg] = _literal(kw.value)
        else:
            extra_or_wrong = {
                k: v for k, v in kwargs.items()
                if k not in ('connect_timeout',) and CANONICAL_KWARGS.get(k) != v
            }
            missing = [k for k in CANONICAL_KWARGS if k not in kwargs]
            if extra_or_wrong or missing:
                violations.append((
                    node.lineno,
                    f'connect() call does not match the canonical hardcoded local DSN '
                    f'(host="::1", port=5433, dbname="litrix_mt_test", user="postgres"); '
                    f'wrong/extra={extra_or_wrong}, missing={missing}',
                ))
    return violations


def main():
    files = find_test_files()
    all_violations = {}
    for path in files:
        violations = connect_call_violations(path)
        if violations:
            all_violations[path] = violations

    if all_violations:
        print("FAILED -- found psycopg2.connect() calls that don't use the "
              "canonical hardcoded local DSN:\n")
        for path, violations in sorted(all_violations.items()):
            rel = os.path.relpath(path, BACKEND_DIR)
            for lineno, reason in violations:
                print(f"  {rel}:{lineno}: {reason}")
        print(f"\nScanned {len(files)} test_*.py files, {len(all_violations)} with violations.")
        return False

    print(f"PASSED -- scanned {len(files)} test_*.py files, "
          f"every psycopg2.connect() call uses the canonical hardcoded local DSN.")
    return True


if __name__ == '__main__':
    sys.exit(0 if main() else 1)
