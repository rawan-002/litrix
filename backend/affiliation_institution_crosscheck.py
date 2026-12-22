"""Phase 3.4 Slice 2: read-only cross-check of every ResearchPaper against
every OpenAlex work carrying the Al-Baha University institution id
(I52207611 / ror.org/0403jak37).

Purpose: affiliation_verifier.py decides per-paper, tier-by-tier, whether a
paper was authored under Al-Baha affiliation. This script instead starts
from OpenAlex's own authoritative institution index -- every work OpenAlex
itself links to Al-Baha -- and cross-checks that set against our current
AffiliationVerified state, to surface rows where the two disagree:
  - AffiliationVerified = FALSE but OpenAlex links the work to Al-Baha
    (candidates for correction);
  - AffiliationVerified IS NULL (pending or never verified) but OpenAlex
    already links the work to Al-Baha (candidates for TRUE).

READ ONLY. Makes no writes to the database (SET SESSION CHARACTERISTICS AS
TRANSACTION READ ONLY, never commits) and never calls update_paper_
verification() or any other write path. There is no --apply flag in this
slice -- it only produces a CSV + a JSON summary under backend/reports/.

Requires DATABASE_URL to be set explicitly (no Django-settings fallback --
unlike affiliation_verifier.py, this script is DB-URL-only by design).

Run: cd backend && python affiliation_institution_crosscheck.py [--refresh]
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import psycopg2
from psycopg2.extras import RealDictCursor

try:
    import requests
except ImportError:
    print("ERROR: 'requests' library not installed. Run: pip install requests")
    sys.exit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# This script is DB-URL-only -- fail fast, BEFORE importing
# affiliation_verifier (which, at import time, falls back to
# django.setup()/settings when DATABASE_URL is unset). The check must run
# first so that fallback path is never reached.
if not os.environ.get('DATABASE_URL'):
    print('ERROR: DATABASE_URL must be set. This script is DB-URL-only by '
          'design (read-only report; never falls back to Django settings).')
    sys.exit(1)

# Reuse the project's existing Al-Baha text matcher and title normalizer
# instead of re-implementing them. title_tokens() is imported from its own
# module, never re-exported through affiliation_verifier.
from affiliation_verifier import detect_albaha_in_text  # noqa: E402
from doi_pipeline.normalize import title_tokens  # noqa: E402

ALBAHA_OPENALEX_INSTITUTION_ID = 'I52207611'
ALBAHA_ROR = '0403jak37'

REPORTS_DIR = Path(__file__).resolve().parent / 'reports'

# Phase 3.4 Slice 2: mailto ONLY from an env var, never hardcoded (unlike
# affiliation_verifier.py's pre-existing CONTACT_EMAIL default, which is
# out of scope for this new script).
_CONTACT_EMAIL = os.environ.get('LITRIX_CONTACT_EMAIL')
USER_AGENT = (f'Litrix-AffiliationCrosscheck/1.0 (mailto:{_CONTACT_EMAIL})'
              if _CONTACT_EMAIL else 'Litrix-AffiliationCrosscheck/1.0')

OPENALEX_DELAY = 0.1   # polite pacing between pages
PER_PAGE = 200
API_TIMEOUT = 20

# Phase 3.4 Slice 2 fix: OpenAlex now requires an API key for cursor paging
# (HTTP 401 "API key required for cursor paging" from the second page on --
# the first page works without one). Read ONLY from the environment, never
# hardcoded, and never logged/printed -- every place that could leak it
# into a log line or exception message redacts it first (see _redact()).
OPENALEX_API_KEY = os.environ.get('OPENALEX_API_KEY')

# Without a key, basic (page=1..N) paging still works, but OpenAlex caps it
# at 10,000 results total (page * per-page <= 10,000) regardless of what
# meta.count reports -- Al-Baha's ~8.4k works fits today, but this is a
# real ceiling, not a number we chose.
MAX_BASIC_PAGING_RESULTS = 10_000

_DOI_PREFIXES = ('https://doi.org/', 'http://doi.org/', 'doi:')

logging.basicConfig(
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S',
    level=logging.INFO,
)
log = logging.getLogger('crosscheck')


class OpenAlexFetchError(RuntimeError):
    """Base class for a failed OpenAlex fetch in this script. Caught in
    main() to print a clean message instead of a raw traceback."""


class OpenAlexAuthError(OpenAlexFetchError):
    """HTTP 401/429 from OpenAlex. Never retried automatically -- the
    caller must set/fix OPENALEX_API_KEY and re-run."""


class OpenAlexPagingLimitError(OpenAlexFetchError):
    """This filter has more than MAX_BASIC_PAGING_RESULTS results and no
    OPENALEX_API_KEY is set, so cursor paging (the only way past the
    basic-paging cap) isn't available."""


def _redact(text: Optional[str], api_key: Optional[str] = None) -> Optional[str]:
    """Never let OPENALEX_API_KEY's value appear in a log line or exception
    message -- a failed request's exception text, or an error response
    body, can otherwise echo back the full request URL (key included)."""
    key = api_key if api_key is not None else OPENALEX_API_KEY
    if not text or not key:
        return text
    return text.replace(key, '***REDACTED***')


def normalize_doi(doi: Optional[str]) -> Optional[str]:
    """Strip the doi.org/doi: prefixes and lowercase, so a ResearchPaper DOI
    and an OpenAlex `doi` field (which is a full https://doi.org/... URL)
    compare equal."""
    if not doi:
        return None
    d = doi.strip().lower()
    for p in _DOI_PREFIXES:
        if d.startswith(p):
            d = d[len(p):]
    return d or None


def _albaha_institution_match(inst: dict) -> bool:
    """True if an OpenAlex authorships[].institutions[] entry IS the
    verified Al-Baha institution (by OpenAlex id or ROR suffix)."""
    oa_id = (inst.get('id') or '').rstrip('/').rsplit('/', 1)[-1]
    ror = (inst.get('ror') or '').rstrip('/').rsplit('/', 1)[-1]
    return oa_id == ALBAHA_OPENALEX_INSTITUTION_ID or ror == ALBAHA_ROR


def extract_albaha_authorship_evidence(work: dict) -> list[dict]:
    """For each authorship OpenAlex itself links to Al-Baha, record the
    author's name, their raw_affiliation_strings, and whether
    detect_albaha_in_text() actually matches that raw text ('raw-string')
    or the link exists ONLY via the structured institution id/ROR, with no
    textual confirmation ('institution-only')."""
    evidence = []
    for auth in (work.get('authorships') or []):
        institutions = auth.get('institutions') or []
        if not any(_albaha_institution_match(i) for i in institutions):
            continue
        raw_strings = [s for s in (auth.get('raw_affiliation_strings') or []) if s and s.strip()]
        matched_raw = None
        for raw in raw_strings:
            if detect_albaha_in_text(raw):
                matched_raw = raw
                break
        evidence.append({
            'author': (auth.get('author') or {}).get('display_name', ''),
            'raw_affiliation_strings': raw_strings,
            'evidence': 'raw-string' if matched_raw else 'institution-only',
            'matched_raw_affiliation': matched_raw,
        })
    return evidence


# A title with fewer tokens than this is never eligible for title matching,
# on EITHER side (a ResearchPaper row, or an OpenAlex work) -- a short
# title like "Editorial" or "Preface" is common across completely
# unrelated venues/years, so an exact-token-set "match" on one carries no
# real signal.
MIN_TITLE_TOKENS = 4


def build_indexes(papers: list[dict]) -> tuple[dict[str, list[dict]], dict[frozenset, list[dict]]]:
    """Splits ResearchPaper rows into a DOI index (rows WITH a DOI) and a
    title-token-set index (rows WITHOUT one) -- a row with a DOI is never
    placed in the title index, so it can only ever be matched by DOI. Rows
    whose normalized title has fewer than MIN_TITLE_TOKENS tokens are
    excluded from the title index entirely -- they can never be
    title-matched (see MIN_TITLE_TOKENS)."""
    doi_index: dict[str, list[dict]] = {}
    title_index: dict[frozenset, list[dict]] = {}
    for p in papers:
        doi = normalize_doi(p.get('DOI'))
        if doi:
            doi_index.setdefault(doi, []).append(p)
        else:
            toks = title_tokens(p.get('Title'))
            if len(toks) >= MIN_TITLE_TOKENS:
                title_index.setdefault(toks, []).append(p)
    return doi_index, title_index


def match_work_to_papers(
    work: dict,
    doi_index: dict[str, list[dict]],
    title_index: dict[frozenset, list[dict]],
) -> tuple[Optional[str], list[dict]]:
    """(a) normalized DOI exact match (strong), else (b) normalized title
    EXACT token-set match (both sides >= MIN_TITLE_TOKENS tokens) AND
    |year diff| <= 1 (weaker -- reported separately via match_type)."""
    doi = normalize_doi(work.get('doi'))
    if doi and doi in doi_index:
        return 'doi', doi_index[doi]

    toks = title_tokens(work.get('title'))
    if len(toks) >= MIN_TITLE_TOKENS and toks in title_index:
        wy = work.get('publication_year')
        rows = [
            row for row in title_index[toks]
            if wy is None or row.get('PubYear') is None
            or abs(int(wy) - int(row['PubYear'])) <= 1
        ]
        if rows:
            return 'title', rows

    return None, []


def verification_status_category(row: dict) -> str:
    """TRUE / FALSE / NULL-pending (VerificationSource='pending-review') /
    NULL-never (AffiliationVerified IS NULL and never actually processed)."""
    av_ = row.get('AffiliationVerified')
    if av_ is True:
        return 'TRUE'
    if av_ is False:
        return 'FALSE'
    if row.get('VerificationSource') == 'pending-review':
        return 'NULL-pending'
    return 'NULL-never'


def fetch_research_papers(conn) -> list[dict]:
    """READ ONLY. Sets the transaction read-only before the SELECT, and
    rolls back (never commits) afterward -- this function never writes."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute('SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY')
        cur.execute('''
            SELECT "PaperID", "DOI", "Title", "PubYear",
                   "AffiliationVerified", "VerificationSource"
            FROM "ResearchPaper"
        ''')
        rows = list(cur.fetchall())
    conn.rollback()
    return rows


def _openalex_get(params: dict, api_key: Optional[str]) -> dict:
    """One GET against the OpenAlex works endpoint. Adds `api_key` to the
    query when given. On HTTP 401/429, raises OpenAlexAuthError immediately
    -- NEVER retried in a loop -- naming OPENALEX_API_KEY in the message,
    with the key itself redacted from the response body it quotes. Any
    other request failure is wrapped the same way (also redacted) so the
    key can never reach an uncaught traceback via from-chaining."""
    req_params = dict(params)
    if api_key:
        req_params['api_key'] = api_key
    try:
        r = requests.get(
            'https://api.openalex.org/works',
            params=req_params,
            headers={'User-Agent': USER_AGENT},
            timeout=API_TIMEOUT,
        )
    except requests.RequestException as e:
        raise OpenAlexFetchError(_redact(str(e), api_key)) from None

    if r.status_code in (401, 429):
        reason = 'requires an API key' if r.status_code == 401 else 'is rate-limiting this request'
        detail = _redact(r.text[:300], api_key)
        raise OpenAlexAuthError(
            f'OpenAlex returned HTTP {r.status_code} ({reason}). Set the '
            f'OPENALEX_API_KEY environment variable (or fix its value) and '
            f're-run -- this is not retried automatically. Response: {detail}'
        ) from None
    try:
        r.raise_for_status()
    except requests.RequestException as e:
        raise OpenAlexFetchError(_redact(str(e), api_key)) from None
    return r.json()


def _fetch_cursor_paginated(base_params: dict, api_key: str, delay: float) -> list[dict]:
    """Cursor-paginated fetch (requires api_key -- OpenAlex rejects cursor
    paging without one). Stops when a page returns no results or no
    further cursor."""
    works: list[dict] = []
    cursor = '*'
    while cursor:
        data = _openalex_get({**base_params, 'cursor': cursor}, api_key)
        results = data.get('results') or []
        works.extend(results)
        if not results:
            break
        cursor = (data.get('meta') or {}).get('next_cursor')
        if cursor:
            time.sleep(delay)
    return works


def _fetch_basic_paginated(base_params: dict, delay: float) -> list[dict]:
    """Basic (page=1..N) paging -- works without an API key, but OpenAlex
    caps it at MAX_BASIC_PAGING_RESULTS total results regardless of
    meta.count. Aborts up front if this filter has more results than that
    cap (cursor paging, which needs a key, is the only way past it)."""
    per_page = base_params.get('per-page', PER_PAGE)
    max_pages = MAX_BASIC_PAGING_RESULTS // per_page

    data = _openalex_get({**base_params, 'page': 1}, api_key=None)
    total_count = (data.get('meta') or {}).get('count') or 0
    if total_count > MAX_BASIC_PAGING_RESULTS:
        raise OpenAlexPagingLimitError(
            f'This filter has {total_count} results, which exceeds the '
            f'{MAX_BASIC_PAGING_RESULTS}-result basic-paging cap (no '
            f'OPENALEX_API_KEY is set, so cursor paging is unavailable). '
            f'Set OPENALEX_API_KEY to fetch the full set.'
        )

    works: list[dict] = list(data.get('results') or [])
    page = 1
    while len(works) < total_count and page < max_pages:
        page += 1
        time.sleep(delay)
        data = _openalex_get({**base_params, 'page': page}, api_key=None)
        results = data.get('results') or []
        if not results:
            break
        works.extend(results)
    return works


def fetch_openalex_works_by_institution(
    institution_id: str,
    per_page: int = PER_PAGE,
    delay: float = OPENALEX_DELAY,
    api_key: Optional[str] = None,
) -> list[dict]:
    """Fetch every OpenAlex work linked to the given institution id.
    Cursor-paginated when an API key is available (OPENALEX_API_KEY env
    var, or the `api_key` override); falls back to basic page=1..N paging
    otherwise (capped at MAX_BASIC_PAGING_RESULTS -- see
    _fetch_basic_paginated). Raises OpenAlexFetchError (never retries) on
    a 401/429 or a paging-limit overflow."""
    key = OPENALEX_API_KEY if api_key is None else api_key
    base_params = {
        'filter': f'institutions.id:{institution_id}',
        'per-page': per_page,
        'select': 'id,doi,title,publication_year,authorships',
    }
    if key:
        log.info('OPENALEX_API_KEY is set -- using cursor paging.')
        return _fetch_cursor_paginated(base_params, key, delay)
    log.info(f'OPENALEX_API_KEY is not set -- falling back to basic paging '
            f'(capped at {MAX_BASIC_PAGING_RESULTS} results).')
    return _fetch_basic_paginated(base_params, delay)


def _cache_path(for_date: Optional[str] = None) -> Path:
    d = for_date or date.today().isoformat()
    return REPORTS_DIR / f'openalex_albaha_works_{d}.json'


def get_openalex_albaha_works(refresh: bool = False, for_date: Optional[str] = None) -> list[dict]:
    """Loads the cached fetch for today (or `for_date`) unless `refresh` is
    set or no cache exists yet. If fetch_openalex_works_by_institution()
    raises (401/429/paging-limit/network), that propagates out of this
    function BEFORE the cache file is written -- a partial/failed fetch is
    never cached."""
    path = _cache_path(for_date)
    if path.exists() and not refresh:
        log.info(f'Using cached OpenAlex works: {path}')
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)

    log.info(f'Fetching OpenAlex works for institution {ALBAHA_OPENALEX_INSTITUTION_ID}...')
    works = fetch_openalex_works_by_institution(ALBAHA_OPENALEX_INSTITUTION_ID)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(works, f, ensure_ascii=False)
    log.info(f'Fetched {len(works)} works -> cached at {path}')
    return works


def count_no_doi_empty_title_tokens(papers: list[dict]) -> int:
    """Papers with no DOI whose normalized title token set is EMPTY (not
    merely below MIN_TITLE_TOKENS) -- e.g. an Arabic-only title, since
    title_tokens() keeps only Latin/digit tokens. Title matching can
    never reach these at all, regardless of the token-count threshold; this
    is reported separately so the summary shows how many papers are outside
    title matching's reach entirely."""
    count = 0
    for p in papers:
        if normalize_doi(p.get('DOI')):
            continue
        if not title_tokens(p.get('Title')):
            count += 1
    return count


def run_crosscheck(conn, refresh: bool = False) -> dict[str, Any]:
    papers = fetch_research_papers(conn)
    doi_index, title_index = build_indexes(papers)
    no_doi_empty_title_tokens_count = count_no_doi_empty_title_tokens(papers)
    works = get_openalex_albaha_works(refresh=refresh)

    matches = []  # one entry per (ResearchPaper row, OpenAlex work) pair
    for work in works:
        match_type, rows = match_work_to_papers(work, doi_index, title_index)
        if not match_type:
            continue
        authorship_evidence = extract_albaha_authorship_evidence(work)
        if authorship_evidence:
            evidence_category = ('raw-string'
                                  if any(e['evidence'] == 'raw-string' for e in authorship_evidence)
                                  else 'institution-only')
        else:
            evidence_category = 'none'
        for row in rows:
            matches.append({
                'paper': row,
                'work': work,
                'match_type': match_type,
                'evidence_category': evidence_category,
                'authorship_evidence': authorship_evidence,
            })

    cross_tab: dict[tuple[str, str, str], int] = {}
    for m in matches:
        key = (verification_status_category(m['paper']), m['match_type'], m['evidence_category'])
        cross_tab[key] = cross_tab.get(key, 0) + 1

    false_candidates = sorted({
        m['paper']['PaperID'] for m in matches
        if verification_status_category(m['paper']) == 'FALSE'
    })
    null_candidates = sorted({
        m['paper']['PaperID'] for m in matches
        if verification_status_category(m['paper']) in ('NULL-pending', 'NULL-never')
    })

    return {
        'papers_considered': len(papers),
        'openalex_works_fetched': len(works),
        'matches': matches,
        'cross_tab': cross_tab,
        'false_candidates': false_candidates,
        'null_candidates': null_candidates,
        'no_doi_empty_title_tokens_count': no_doi_empty_title_tokens_count,
    }


def write_outputs(result: dict[str, Any], out_dir: Path = REPORTS_DIR,
                  tag: Optional[str] = None) -> tuple[Path, Path]:
    tag = tag or date.today().isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f'affiliation_institution_crosscheck_{tag}.csv'
    json_path = out_dir / f'affiliation_institution_crosscheck_{tag}.json'

    with open(csv_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow([
            'PaperID', 'DOI', 'Title', 'PubYear', 'AffiliationVerified',
            'VerificationSource', 'match_type', 'evidence_category',
            'openalex_work_id', 'openalex_doi', 'openalex_title', 'openalex_year',
            'matched_authors', 'matched_raw_affiliation',
        ])
        for m in result['matches']:
            paper, work = m['paper'], m['work']
            authors = '; '.join(e['author'] for e in m['authorship_evidence'] if e['author'])
            matched_raw = next(
                (e['matched_raw_affiliation'] for e in m['authorship_evidence']
                 if e['matched_raw_affiliation']), '')
            writer.writerow([
                paper.get('PaperID'), paper.get('DOI'), paper.get('Title'), paper.get('PubYear'),
                paper.get('AffiliationVerified'), paper.get('VerificationSource'),
                m['match_type'], m['evidence_category'],
                work.get('id'), work.get('doi'), work.get('title'), work.get('publication_year'),
                authors, matched_raw,
            ])

    summary = {
        'generated_at': datetime.now().isoformat(),
        'papers_considered': result['papers_considered'],
        'openalex_works_fetched': result['openalex_works_fetched'],
        'total_matches': len(result['matches']),
        'cross_tab': {'|'.join(k): v for k, v in result['cross_tab'].items()},
        'false_candidates_paper_ids': result['false_candidates'],
        'null_candidates_paper_ids': result['null_candidates'],
        'no_doi_empty_title_tokens_count': result['no_doi_empty_title_tokens_count'],
    }
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    return csv_path, json_path


def main():
    for _stream in ('stdout', 'stderr'):
        s = getattr(sys, _stream)
        if getattr(s, 'encoding', '') and s.encoding.lower() != 'utf-8' and hasattr(s, 'buffer'):
            import io
            setattr(sys, _stream, io.TextIOWrapper(s.buffer, encoding='utf-8', errors='replace'))

    parser = argparse.ArgumentParser(
        description='Phase 3.4 Slice 2: read-only OpenAlex Al-Baha institution '
                    'cross-check against ResearchPaper (NO DB WRITES).',
    )
    parser.add_argument('--refresh', action='store_true',
                        help="Refetch OpenAlex works, bypassing today's cache file")
    args = parser.parse_args()

    log.info('Connecting to database (READ ONLY)...')
    conn = psycopg2.connect(dsn=os.environ['DATABASE_URL'], connect_timeout=15)
    try:
        result = run_crosscheck(conn, refresh=args.refresh)
    except OpenAlexFetchError as e:
        log.error(str(e))
        sys.exit(1)
    finally:
        conn.close()

    csv_path, json_path = write_outputs(result)

    print()
    print('=' * 80)
    print(' INSTITUTION CROSS-CHECK SUMMARY (READ ONLY -- no writes made)'.center(80))
    print('=' * 80)
    print(f'  Papers considered:              {result["papers_considered"]}')
    print(f'  OpenAlex Al-Baha works fetched: {result["openalex_works_fetched"]}')
    print(f'  Total matches:                  {len(result["matches"])}')
    print(f'  FALSE-row candidates (correct?):{len(result["false_candidates"])}')
    print(f'  NULL-row candidates (-> TRUE?): {len(result["null_candidates"])}')
    print(f'  No-DOI, empty title tokens:     {result["no_doi_empty_title_tokens_count"]} '
          f'(outside title matching\'s reach)')
    print(f'  CSV:  {csv_path}')
    print(f'  JSON: {json_path}')
    print()


if __name__ == '__main__':
    main()
