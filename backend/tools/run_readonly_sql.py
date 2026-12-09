"""Run a .sql file's statements one at a time, read-only, printing each
result as its own labeled table.

Why this exists: Neon's own SQL editor only shows the result of the FIRST
statement when you paste a multi-statement script -- every later SELECT in
the same paste is silently discarded from the UI. This tool is the
workaround: it opens exactly ONE transaction, issues SET TRANSACTION READ
ONLY, runs every statement in the given file in order inside that same
transaction, prints each one's result set separately, and ALWAYS rolls
back at the end -- nothing a file given to this tool runs can ever persist,
even if a statement somehow slipped past the keyword check below.

Usage:
    DATABASE_URL=postgres://... python tools/run_readonly_sql.py path/to/file.sql

Refuses to run -- before opening any connection -- if any statement in the
file contains INSERT/UPDATE/DELETE/ALTER/CREATE/DROP/TRUNCATE as an actual
SQL keyword (not inside a comment or a string literal; checked via
sqlparse's own tokenizer, not a naive text search, so a comment that says
"this used to be an UPDATE" or a string literal containing the word
'delete' does not trigger a false refusal). This is a fast, fail-loud
pre-flight -- SET TRANSACTION READ ONLY is the real enforcement; Postgres
itself rejects a write attempt regardless of whether this check catches it
first.

Never prints DATABASE_URL, or any substring of it, under any circumstance
-- including inside a caught exception's message, which is passed through
_redact() first (see there for exactly what's scrubbed).

A trailing comment block after the file's last real statement's ';' (a
common way to end a .sql file) becomes its own empty sqlparse.split()
fragment -- skipped before ever reaching cur.execute(), which would
otherwise raise "can't execute an empty query" on it.
"""
import os
import re
import sys

# DATABASE_URL-only, fail fast, before any other project import (same
# convention as affiliation_institution_crosscheck.py) -- this check must
# run before psycopg2.connect is ever reached.
if not os.environ.get('DATABASE_URL'):
    print('ERROR: DATABASE_URL must be set. This tool is DB-URL-only by '
          'design (read-only; never falls back to Django settings).')
    sys.exit(1)

# litrix_db.py lives at the repo root; guard_host()/resolve_host() are pure
# functions with no Django dependency, so importing them doesn't reintroduce
# a Django-settings fallback -- only db()'s own DB_* branch would do that,
# and this tool never calls db().
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # noqa: E402
from litrix_db import guard_host, resolve_host  # noqa: E402
guard_host(resolve_host(os.environ['DATABASE_URL']))

import psycopg2  # noqa: E402
import sqlparse  # noqa: E402
from sqlparse import tokens as T  # noqa: E402

FORBIDDEN_KEYWORDS = {
    'INSERT', 'UPDATE', 'DELETE', 'ALTER', 'CREATE', 'DROP', 'TRUNCATE',
}

# Matches the DATABASE_URL value itself, plus any scheme://user:pass@ shaped
# substring in case a driver-normalized form differs slightly from the raw
# env var (e.g. a re-encoded password).
_DSN_SHAPE_RE = re.compile(r'[a-zA-Z][\w+]*://[^/\s]*@')


def _redact(text: str) -> str:
    """Strip anything connection-string-shaped out of a message before it
    is ever printed -- applied to every exception message in this tool."""
    text = str(text)
    dsn = os.environ.get('DATABASE_URL')
    if dsn:
        text = text.replace(dsn, '<DATABASE_URL redacted>')
    text = _DSN_SHAPE_RE.sub('<redacted>@', text)
    return text


def find_forbidden_keyword(statement_sql: str) -> str | None:
    """Return the first forbidden keyword found as an actual SQL keyword
    token (never inside a comment or string literal), or None."""
    for token in sqlparse.parse(statement_sql)[0].flatten():
        if token.ttype in (T.Keyword, T.Keyword.DDL, T.Keyword.DML) \
                and token.value.upper() in FORBIDDEN_KEYWORDS:
            return token.value.upper()
    return None


def is_empty_or_comment_only(statement_sql: str) -> bool:
    """True when a sqlparse.split() fragment has no actual SQL to run --
    a trailing comment block after the file's last real statement's ';',
    or a comment block followed by a stray bare ';' with nothing else
    (sqlparse.format(strip_comments=True) alone leaves that lone ';'
    behind, so it's checked here too). Postgres raises "can't execute an
    empty query" on either shape, so neither must ever reach
    cur.execute()."""
    for token in sqlparse.parse(statement_sql)[0].flatten():
        if token.is_whitespace or token.ttype in T.Comment:
            continue
        if token.ttype is T.Punctuation and token.value == ';':
            continue
        return False
    return True


def first_comment_title(statement_sql: str) -> str:
    """The first comment line with real content (skipping blank/pure
    '---...'/'===...' separator lines), stripped of its '--' prefix. Falls
    back to '(no comment)' if the statement has no usable comment line."""
    for line in statement_sql.splitlines():
        line = line.strip()
        if not line.startswith('--'):
            continue
        content = line[2:].strip()
        if not content or content.lstrip('-=') == '':
            continue
        return content
    return '(no comment)'


def print_result_table(cur) -> None:
    """Pretty-print the current cursor's result set, or note there wasn't
    one (e.g. a SET statement has no description/rows)."""
    if cur.description is None:
        print('  (no result set)')
        return
    columns = [d.name for d in cur.description]
    rows = cur.fetchall()
    if not rows:
        print('  (0 rows)')
        return
    widths = [
        max(len(columns[i]), *(len(str(row[i])) for row in rows))
        for i in range(len(columns))
    ]
    header = '  '.join(columns[i].ljust(widths[i]) for i in range(len(columns)))
    print('  ' + header)
    print('  ' + '-' * len(header))
    for row in rows:
        print('  ' + '  '.join(str(row[i]).ljust(widths[i]) for i in range(len(columns))))
    print(f'  ({len(rows)} row{"s" if len(rows) != 1 else ""})')


def main():
    if len(sys.argv) != 2:
        print('Usage: python tools/run_readonly_sql.py path/to/file.sql')
        sys.exit(1)

    path = sys.argv[1]
    if not os.path.exists(path):
        print(f'ERROR: file not found: {path}')
        sys.exit(1)

    with open(path, encoding='utf-8') as f:
        sql = f.read()

    statements = [
        s for s in sqlparse.split(sql)
        if s.strip() and not is_empty_or_comment_only(s)
    ]
    if not statements:
        print('ERROR: no statements found in file.')
        sys.exit(1)

    for i, statement in enumerate(statements, start=1):
        bad = find_forbidden_keyword(statement)
        if bad:
            print(f'REFUSED: statement {i} contains {bad}, which this '
                  f'read-only tool never runs (even though SET TRANSACTION '
                  f'READ ONLY would also reject it at the database level).')
            sys.exit(1)

    conn = None
    try:
        conn = psycopg2.connect(dsn=os.environ['DATABASE_URL'], connect_timeout=15)
        cur = conn.cursor()
        cur.execute('SET TRANSACTION READ ONLY')

        for i, statement in enumerate(statements, start=1):
            title = first_comment_title(statement)
            print(f'\n=== Statement {i}: {title} ===')
            cur.execute(statement)
            print_result_table(cur)

    except Exception as e:
        print(f'\nERROR: {_redact(e)}')
        sys.exit(1)
    finally:
        if conn is not None:
            # Always rollback -- this session never commits, regardless of
            # whether every statement above succeeded.
            conn.rollback()
            conn.close()


if __name__ == '__main__':
    main()
