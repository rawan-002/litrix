"""Department Attribution -- Slice 2, Phase 1: TEXT CAPTURE ONLY.

Backfills Authors.AffiliationRaw for existing papers -- the raw OpenAlex
affiliation string(s) for THIS researcher's specific authorship on THIS
paper, never a co-author's. Does NOT write Authors.AttributedDepartmentID
or Authors.DepartmentBasis -- that is a later phase, after the dry-run
report (department_attribution_dry_run.py) has been reviewed.

Source priority per paper, cached in-memory per PaperID within one run
(so N Litrix co-authors on one paper trigger at most one OpenAlex call):
  1. ResearchPaper.RawData_Log->'authorships' if already present and
     non-empty (free -- no API call).
  2. A live OpenAlex lookup_by_doi() call if the paper has a DOI (free,
     not budget-gated). On success, the fetched authorships array is
     cached back into RawData_Log via a race-safe conditional UPDATE
     (never overwrites an existing 'authorships' key -- see
     _cache_authorships_in_rawdata_log()) so future runs, and the
     dry-run report, never need to re-fetch it.
  3. No DOI and nothing cached: skipped (authorships_source='no_doi').

Per Authors row (UserID NOT NULL), the matching authorship is picked via
department_attribution.matcher.find_our_authorship() -- ORCID, then
OpenAlex Author ID, then a strict name fallback (unique match AND that
match's own affiliation passes detect_albaha_in_text()). AffiliationRaw
is written ONLY when a match is found; the identification basis
(orcid/openalex_id/name/none) is recorded in this run's JSONL log, never
as a new DB column (see the design doc -- avoids a 3rd migration file;
department_attribution_dry_run.py recomputes basis live instead of
reading this log back).

Tenant scoping is via Users.TenantID -- NEVER ResearchPaper.TenantID,
which (per docs/phase3_known_issues.md (b)) only records the first
tenant that ever imported a globally-shared paper.

Resumable + idempotent via the WHERE clause alone (Authors."AffiliationRaw"
IS NULL is a true per-row idempotency filter here -- the match is
deterministic given the same authorships input, unlike the fuzzy-match
DOI/venue backfills that need a checkpoint file). --re-run forces
re-matching of already-set rows.

DATABASE_URL-only -- no litrix_db.db(), no load_dotenv(), no Django
fallback. CONTACT_EMAIL has no hardcoded default; both env vars are
required before any OpenAlexClient is constructed.

Run: cd backend && python tools/backfill_authors_affiliation.py [--apply] [--limit N] [--tenant-id N] [--resume-after-id N] [--re-run] [--log-dir DIR]
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2

# DATABASE_URL-only -- fail fast, BEFORE importing anything that could
# fall back to Django settings (department_attribution.matcher itself
# never does this at import time, but keep the check first regardless,
# matching affiliation_institution_crosscheck.py's ordering discipline
# exactly, in case a future edit adds such an import above this line).
if not os.environ.get('DATABASE_URL'):
    print('ERROR: DATABASE_URL must be set. This script is DB-URL-only by '
          'design (no litrix_db.db(), no .env loading, no Django fallback).')
    sys.exit(1)

# CONTACT_EMAIL has NO hardcoded fallback (unlike affiliation_verifier.py's
# own CONTACT_EMAIL default) -- required before constructing OpenAlexClient,
# since this script can make live OpenAlex calls.
CONTACT_EMAIL = os.environ.get('CONTACT_EMAIL')
if not CONTACT_EMAIL:
    print('ERROR: CONTACT_EMAIL must be set (no hardcoded fallback). '
          'OpenAlex asks for a contact email to stay in the "polite pool".')
    sys.exit(1)

OPENALEX_API_KEY = os.environ.get('OPENALEX_API_KEY')

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(BACKEND_DIR / 'citations'))

from openalex_client import OpenAlexClient  # noqa: E402
from department_attribution import matcher  # noqa: E402

REPORTS_DIR = BACKEND_DIR / 'reports'
OPENALEX_DELAY = 0.1  # polite pacing between LIVE per-paper fetches only


def fetch_eligible_authors(cur, tenant_id, resume_after_id, limit, re_run):
    """Tenant-scoped via Users.TenantID -- never ResearchPaper.TenantID
    (docs/phase3_known_issues.md (b))."""
    query = '''
        SELECT a."AuthorLinkID", a."PaperID", a."UserID", a."AuthorNameRaw",
               rp."DOI", rp."RawData_Log"->'authorships' AS authorships_jsonb,
               u."FullName_Ar", u."ScholarDisplayName", u."FirstName", u."LastName",
               COALESCE(NULLIF(TRIM(u."Orcid_ID"), ''), r."ORCID_ID") AS orcid,
               r."OpenAlex_AuthorID" AS openalex_author_id
        FROM "Authors" a
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        JOIN "Users" u ON u."UserID" = a."UserID"
        LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE a."UserID" IS NOT NULL
          AND u."TenantID" = %(tenant_id)s
          AND (a."AffiliationRaw" IS NULL OR %(re_run)s)
          AND a."AuthorLinkID" > %(resume_after_id)s
        ORDER BY a."AuthorLinkID"
    '''
    params = {'tenant_id': tenant_id, 're_run': re_run, 'resume_after_id': resume_after_id}
    if limit:
        query += ' LIMIT %(limit)s'
        params['limit'] = limit
    cur.execute(query, params)
    columns = [c.name for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def candidate_names_for(author_row):
    names = {
        author_row.get('AuthorNameRaw'),
        author_row.get('FullName_Ar'),
        author_row.get('ScholarDisplayName'),
    }
    first, last = author_row.get('FirstName'), author_row.get('LastName')
    if first or last:
        names.add(f'{first or ""} {last or ""}'.strip())
    return {n for n in names if n}


def _cache_authorships_in_rawdata_log(cur, paper_id, authorships):
    """Race-safe: never overwrites an existing 'authorships' key, even if
    a concurrent run (or a future ingestion-time capture path) wrote one
    first. Returns True if THIS call's write won, False if it lost the
    race (caller should then re-read the DB's own value instead of
    trusting what it just fetched)."""
    cur.execute(
        '''
        UPDATE "ResearchPaper"
        SET "RawData_Log" = COALESCE("RawData_Log", '{}'::jsonb) || jsonb_build_object(
            'authorships', %(authorships)s::jsonb,
            'authorships_source', 'backfill_openalex',
            'authorships_fetched_at', %(fetched_at)s
        )
        WHERE "PaperID" = %(paper_id)s
          AND NOT (COALESCE("RawData_Log", '{}'::jsonb) ? 'authorships')
        ''',
        {
            'authorships': json.dumps(authorships),
            'fetched_at': datetime.now(timezone.utc).isoformat(),
            'paper_id': paper_id,
        },
    )
    return cur.rowcount == 1


def get_authorships_for_paper(cur, paper_id, doi, cached_authorships_jsonb, client, apply_mode, paper_cache, stats):
    """Returns (authorships: list | None, source: str). paper_cache is a
    dict shared across the whole run, keyed by PaperID, so co-authors on
    the same paper never trigger a second OpenAlex call."""
    if paper_id in paper_cache:
        return paper_cache[paper_id]

    if cached_authorships_jsonb:
        result = (cached_authorships_jsonb, 'cached')
        paper_cache[paper_id] = result
        return result

    if not doi:
        result = (None, 'no_doi')
        paper_cache[paper_id] = result
        return result

    work = client.lookup_by_doi(doi)
    time.sleep(OPENALEX_DELAY)
    if not work:
        result = (None, 'fetch_failed')
        paper_cache[paper_id] = result
        return result

    authorships = work.get('authorships') or []
    if apply_mode:
        won_race = _cache_authorships_in_rawdata_log(cur, paper_id, authorships)
        if won_race:
            stats['rawdata_log_rows_cached'] += 1
            stats['rawdata_log_bytes_added'] += len(json.dumps(authorships))
        else:
            # Another writer cached 'authorships' first -- use ITS value,
            # never overwrite it with what we just fetched.
            cur.execute('SELECT "RawData_Log"->\'authorships\' FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
            row = cur.fetchone()
            authorships = row[0] if row and row[0] else authorships

    result = (authorships, 'fetched')
    paper_cache[paper_id] = result
    return result


def _unique_log_path(log_dir, stem):
    """Never silently overwrite an existing log file -- a real run's log
    (and a second same-day run, test or real) must never clobber one that
    already exists. If '{stem}.jsonl' is already there, append an HHMMSS
    time suffix instead."""
    candidate = log_dir / f'{stem}.jsonl'
    if not candidate.exists():
        return candidate
    return log_dir / f"{stem}_{datetime.now().strftime('%H%M%S')}.jsonl"


def process_author(cur, author_row, client, apply_mode, paper_cache, stats):
    authorships, source = get_authorships_for_paper(
        cur, author_row['PaperID'], author_row['DOI'], author_row['authorships_jsonb'],
        client, apply_mode, paper_cache, stats,
    )
    stats[f'source_{source}'] = stats.get(f'source_{source}', 0) + 1

    match = None
    if authorships:
        match = matcher.find_our_authorship(
            authorships,
            orcid=author_row['orcid'],
            openalex_author_id=author_row['openalex_author_id'],
            candidate_names=candidate_names_for(author_row),
        )

    if match:
        raw = match.get('raw_affiliation_strings') or []
        affiliation_raw = '; '.join(raw) if isinstance(raw, list) else str(raw)
        basis = match['basis']
    else:
        affiliation_raw = None
        basis = 'none'
    stats[f'basis_{basis}'] = stats.get(f'basis_{basis}', 0) + 1

    action = 'skipped_no_match'
    if affiliation_raw:
        if apply_mode:
            cur.execute(
                'UPDATE "Authors" SET "AffiliationRaw" = %s WHERE "AuthorLinkID" = %s',
                (affiliation_raw, author_row['AuthorLinkID']),
            )
            action = 'written'
        else:
            action = 'would_write'

    return {
        'author_link_id': author_row['AuthorLinkID'],
        'paper_id': author_row['PaperID'],
        'user_id': author_row['UserID'],
        'authorships_source': source,
        'basis': basis,
        'affiliation_raw': affiliation_raw,
        'action': action,
    }


def main():
    for _stream in ('stdout', 'stderr'):
        s = getattr(sys, _stream)
        if getattr(s, 'encoding', '') and s.encoding.lower() != 'utf-8' and hasattr(s, 'buffer'):
            setattr(sys, _stream, io.TextIOWrapper(s.buffer, encoding='utf-8', errors='replace'))

    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='Write AffiliationRaw. Default is dry-run.')
    ap.add_argument('--tenant-id', type=int, default=1)
    ap.add_argument('--limit', type=int, default=None)
    ap.add_argument('--resume-after-id', type=int, default=0)
    ap.add_argument('--re-run', action='store_true', help='Re-match rows that already have AffiliationRaw set.')
    ap.add_argument('--log-dir', type=Path, default=None,
                     help='Directory for the JSONL log. Defaults to backend/reports/ -- '
                          'tests MUST pass an explicit tempfile.TemporaryDirectory() here, '
                          'never the default, so a test run can never collide with a real '
                          "run's log file.")
    args = ap.parse_args()

    conn = psycopg2.connect(dsn=os.environ['DATABASE_URL'], connect_timeout=15)
    cur = conn.cursor()
    client = OpenAlexClient(contact_email=CONTACT_EMAIL, api_key=OPENALEX_API_KEY)

    rows = fetch_eligible_authors(cur, args.tenant_id, args.resume_after_id, args.limit, args.re_run)
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN'} | eligible Authors rows: {len(rows)}")

    log_dir = args.log_dir if args.log_dir else REPORTS_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    stem = f"backfill_authors_affiliation_{today}_{'apply' if args.apply else 'dryrun'}"
    log_path = _unique_log_path(log_dir, stem)

    stats = {'rawdata_log_rows_cached': 0, 'rawdata_log_bytes_added': 0, 'errors': 0}
    paper_cache = {}
    started = datetime.now(timezone.utc)

    with open(log_path, 'w', encoding='utf-8') as log_file:
        for i, author_row in enumerate(rows, 1):
            try:
                cur.execute('SAVEPOINT sp_backfill_affiliation')
                record = process_author(cur, author_row, client, args.apply, paper_cache, stats)
                cur.execute('RELEASE SAVEPOINT sp_backfill_affiliation')
                log_file.write(json.dumps(record, ensure_ascii=False) + '\n')
            except Exception as e:
                cur.execute('ROLLBACK TO SAVEPOINT sp_backfill_affiliation')
                stats['errors'] += 1
                print(f"  [ERROR] AuthorLinkID {author_row['AuthorLinkID']}: {e}")
            if i % 25 == 0:
                print(f"  [{i}/{len(rows)}] processed...", flush=True)
                if args.apply:
                    conn.commit()

        if args.apply:
            conn.commit()

        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        summary = {'total_eligible': len(rows), 'elapsed_s': round(elapsed, 1), **stats}
        log_file.write(json.dumps({'summary': summary}, ensure_ascii=False) + '\n')

    print('\n=== SUMMARY ===')
    for k, v in summary.items():
        print(f'  {k}: {v}')
    print(f'\nLog: {log_path}')

    cur.close()
    conn.close()
    return summary


if __name__ == '__main__':
    main()
