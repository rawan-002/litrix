"""Shared DB + console helpers for the standalone pipeline scripts.

Every scraper/classifier/tool used to carry its own copy of `db()` plus a
UTF-8 stdout wrapper — the same ~30 lines pasted ~20 times, which let
connection behaviour (keepalives, timeouts) drift between scripts. They all
import from here instead now.

Scripts one level under the repo root bootstrap it with a 2-line sys.path
insert, then `from litrix_db import db, setup_utf8_stdout`. The DB switch is
the same one Django uses: DATABASE_URL set means prod (Neon), empty means
local Postgres via the discrete DB_* vars.
"""
import io
import os
import sys
from urllib.parse import urlparse

import psycopg2

# Load a repo-root .env if python-dotenv is available, so scripts pick up
# DATABASE_URL the same way whether or not the caller exported it.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# Neon drops idle SSL connections; these keepalives keep long scrape/classify
# runs from dying mid-way.
_KEEPALIVE = dict(
    keepalives=1, keepalives_idle=30,
    keepalives_interval=10, keepalives_count=5,
)

LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1'}


class ProductionGuardError(SystemExit):
    """Raised (as a SystemExit) when a non-local target is refused."""


_UNSET = object()


def resolve_host(url=_UNSET):
    """The host a connection would use: from `url` if given (explicit None
    means "no DATABASE_URL", distinct from not passing anything, which
    checks the current DATABASE_URL env var), else DB_HOST (defaulting to
    'localhost', matching db()'s own default)."""
    if url is _UNSET:
        url = os.getenv('DATABASE_URL')
    if url:
        return (urlparse(url).hostname or '').strip('[]')
    return os.getenv('DB_HOST', 'localhost')


def _running_in_deployed_context():
    """True on Render (accounts/sync_views.py shells out to scrapers/*.py,
    citations/refresh_hybrid.py, affiliation_verifier.py as subprocesses
    there -- they all connect via db(), and Render's DATABASE_URL is
    always Neon) or inside a GitHub Actions workflow (integrity.yml runs
    tools/integrity_check.py against the DATABASE_URL secret). Both
    platforms set their own variable to the literal string 'true' --
    checked here, not guessed from DATABASE_URL's shape, so this can
    never be set by anything an attacker-controlled input influences. A
    local Windows dev machine never has either set, so the guard still
    protects the laptop."""
    return os.environ.get('RENDER') == 'true' or os.environ.get('GITHUB_ACTIONS') == 'true'


def guard_host(host):
    """2026-12-09 -- added after a migration was accidentally run against
    Neon production because DATABASE_URL was left set in .env from unrelated
    manual work. Must never again depend on .env state alone: any non-local
    host is refused unless LITRIX_ALLOW_PROD=1 is explicitly set in the
    process environment, OR this is a deployed context (Render/GitHub
    Actions -- see _running_in_deployed_context()) where DATABASE_URL is
    always the real production value by design. Exits before any
    connection is attempted."""
    if host in LOCAL_HOSTS:
        return
    if os.environ.get('LITRIX_ALLOW_PROD') == '1':
        return
    if _running_in_deployed_context():
        return
    print(f"Refusing to connect: target host is '{host}', which is not "
          f"local. Set LITRIX_ALLOW_PROD=1 in the environment first if "
          f"this is really intended.", file=sys.stderr)
    raise ProductionGuardError(1)


def db():
    """Canonical psycopg2 connection.

    DATABASE_URL (prod/Neon) when set, otherwise discrete DB_* vars
    (local Postgres). The single environment switch shared with Django.
    Refuses a non-local target unless LITRIX_ALLOW_PROD=1 -- see guard_host().
    """
    url = os.getenv('DATABASE_URL')
    guard_host(resolve_host(url))
    if url:
        return psycopg2.connect(url, connect_timeout=20, **_KEEPALIVE)
    return psycopg2.connect(
        host=os.getenv('DB_HOST', 'localhost'),
        port=os.getenv('DB_PORT', '5432'),
        dbname=os.getenv('DB_NAME', 'LitrixDB'),
        user=os.getenv('DB_USER', 'postgres'),
        password=os.getenv('DB_PASSWORD', ''),
        connect_timeout=20, **_KEEPALIVE,
    )


def setup_utf8_stdout():
    """Wrap stdout/stderr in UTF-8 so Arabic text + box-drawing characters
    don't crash on a Windows cp1252 console. No-op if already UTF-8."""
    for _name in ('stdout', 'stderr'):
        s = getattr(sys, _name, None)
        enc = (getattr(s, 'encoding', '') or '')
        if s is not None and enc.lower() != 'utf-8' and hasattr(s, 'buffer'):
            setattr(sys, _name, io.TextIOWrapper(
                s.buffer, encoding='utf-8', errors='replace', line_buffering=True))
