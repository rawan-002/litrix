"""Tests for tools/run_readonly_sql.py, run as real subprocess invocations
against litrix_mt_test (never production) -- this is a CLI tool, so
exercising it the way a human would (stdin/stdout/exit code) is more
faithful than importing its internals.

Each fixture .sql is written to a temp file and removed afterward; no
fixture ever runs anything that could mutate litrix_mt_test (every test's
own SQL is a SELECT, and the refusal tests deliberately contain a write
keyword specifically to prove it's rejected before a connection even opens).

Usage: python tools/test_run_readonly_sql.py
"""
import os
import subprocess
import sys
import tempfile

DATABASE_URL = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
TOOL = os.path.join(os.path.dirname(__file__), 'run_readonly_sql.py')

passed = 0
failed = 0


def check(label, actual, expected):
    global passed, failed
    if actual == expected:
        passed += 1
        print(f'  PASS  {label}')
    else:
        failed += 1
        print(f'  FAIL  {label}: expected {expected!r}, got {actual!r}')


def run_tool(sql_text):
    """Write sql_text to a temp .sql file, run the tool against it, return
    (returncode, stdout). Always cleans up the temp file."""
    fd, path = tempfile.mkstemp(suffix='.sql')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(sql_text)
        proc = subprocess.run(
            [sys.executable, TOOL, path],
            env={**os.environ, 'DATABASE_URL': DATABASE_URL},
            capture_output=True, text=True, timeout=30,
        )
        return proc.returncode, proc.stdout + proc.stderr
    finally:
        os.remove(path)


def main():
    print('-- trailing comment-only block (the reported bug) --')
    rc, out = run_tool('''-- STATEMENT 1
SELECT 1 AS one;
-- expect: trailing comment with no following statement, same shape as
-- citation_counting_standard_verify.sql's final block
''')
    check('exit code 0', rc, 0)
    check('no "empty query" error', "can't execute an empty query" in out, False)
    check('statement 1 still ran', '=== Statement 1:' in out, True)
    check('no phantom Statement 2', '=== Statement 2:' in out, False)

    print('\n-- comment-only fragment BETWEEN two real statements (a stray ; after a comment block) --')
    rc, out = run_tool('''-- first
SELECT 1 AS a;
-- just a separator, no SQL here
;
-- second
SELECT 2 AS b;
''')
    check('exit code 0', rc, 0)
    check('exactly two statements ran', out.count('=== Statement') == 2, True)
    check('second statement correctly numbered 2 (not 3)', '=== Statement 2: second ===' in out, True)

    print('\n-- file that is ONLY comments --')
    rc, out = run_tool('-- just a comment\n-- another comment\n')
    check('exit code 1', rc, 1)
    check('reports no statements found', 'no statements found' in out, True)

    print('\n-- happy path: multi-statement, labeled titles --')
    rc, out = run_tool('''-- first statement
SELECT 1 AS a;
-- second statement
SELECT 2 AS b;
''')
    check('exit code 0', rc, 0)
    check('statement 1 titled', '=== Statement 1: first statement ===' in out, True)
    check('statement 2 titled', '=== Statement 2: second statement ===' in out, True)

    print('\n-- refusal: real UPDATE is rejected before any connection --')
    rc, out = run_tool('UPDATE "Department" SET "DepartmentName" = \'x\' WHERE "DepartmentID" = -999;')
    check('exit code 1', rc, 1)
    check('refused', 'REFUSED' in out and 'UPDATE' in out, True)

    print('\n-- false-positive avoidance: forbidden word only in a comment/string --')
    rc, out = run_tool('''-- this comment mentions UPDATE and DELETE but is not SQL
SELECT 'this literal contains the word update and delete' AS note;
''')
    check('exit code 0 (not refused)', rc, 0)
    check('statement actually ran', '=== Statement 1:' in out, True)

    print(f'\n=== {passed} passed, {failed} failed ===')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
