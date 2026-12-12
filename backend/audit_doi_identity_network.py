"""Network-based DOI-identity audit (2026-12-07).

Companion to affiliation_verifier.py's resolve_doi_by_title() hardening
and paper_submission_service.detect_doi_identity_conflict() (the
claim-flow guard): this tool answers the question those two can only ask
going forward -- "of the DOIs ALREADY stored, which ones look wrong right
now?" -- by fetching each DOI's REAL, current OpenAlex record and
comparing it against what Litrix has on file, independent of any locally
cached data (unlike backend/reports/doi_title_contamination_audit_2026-12-07.sql,
which can only cross-check a DOI PaperMetadataJob happened to have cached).

READ-ONLY on the database: issues SELECT only, never writes anything, no
matter what DATABASE_URL points at. Makes real network calls -- OpenAlex
only, via the shared, hardened scrapers.orcid.openalex_get() client
(citations/openalex_client.py), batched up to 50 DOIs per call using
OpenAlex's free `filter=doi:a|b|c` listing endpoint (NOT the paid
works?search= title-search endpoint, so this has no $ budget impact).
mailto/api_key are handled entirely inside that shared client and are
never logged here, or by it (see that module's own 2026-12-07 fix pinning
httpx/httpcore's logger to WARNING).

Scope: every ResearchPaper with a stored DOI whose Source is 'Scholar'
(the scraper that produces the unsplit-author-string / AuthorOrder-NULL
ingestion shape -- see PaperID 5973) OR whose DoiResolvedBy is set (the
DOI was assigned by the automated title-resolution path, regardless of
Source) -- the same two populations the code-path investigation and
affiliation_verifier.py hardening identified as at risk.

Verdict per paper, using doi_pipeline.identity_match's YEAR_DIFF_MAX and
author_lists_overlap() -- the SAME two legs of the ONE shared rule also
enforced by resolve_doi_by_title() and detect_doi_identity_conflict()
(the 2026-12-07 decision: "use ONE shared function for all three
places"). This is a deliberately STRICTER criterion than an earlier
draft of this tool used: missing evidence on either side (no year, or no
parseable author overlap) now counts as a MISMATCH for that leg, never
as "nothing to contradict" -- the same "absent evidence must never mean
agreement" rule the other two sites enforce. A paper whose stored DOI is
genuinely correct but whose OpenAlex record happens to be thin on author
data will therefore show as NO_AUTHOR_OVERLAP, not MATCH -- expected and
intentional, not a bug in this tool.
    MATCH               -- both years present and within 1, AND
                           author_lists_overlap() confirms whole-list
                           overlap by surname+first-initial.
    YEAR_MISMATCH       -- year leg fails (missing on either side, or
                           |diff| > 1); author leg passes.
    NO_AUTHOR_OVERLAP   -- author leg fails; year leg passes.
    BOTH                -- both legs fail.
    NOT_FOUND_IN_OPENALEX -- the DOI isn't resolvable there at all (kept
                           separate -- NOT folded into MATCH or an error
                           bucket, since it proves nothing either way)

2026-12-09: when OpenAlex has nothing for a DOI, a read-only Crossref
fallback (api.crossref.org/works/<doi>, see fetch_crossref_fallback())
is tried before settling on NOT_FOUND_IN_OPENALEX. A Crossref hit
produces one of the same four MATCH/YEAR_MISMATCH/NO_AUTHOR_OVERLAP/BOTH
verdicts, suffixed '_CROSSREF' (e.g. 'MATCH_CROSSREF') so a reviewer can
tell which provider resolved it. NOT_FOUND_IN_OPENALEX itself is now, in
effect, "not found in OpenAlex OR Crossref" -- Crossref having nothing
either leaves the plain, unsuffixed verdict.

The title leg (token Jaccard >= TITLE_JACCARD_MIN) is NOT folded into the
4-bucket verdict above -- the requested taxonomy has no title-specific
bucket, and every row here already has a stored DOI, so a title mismatch
is reported losslessly as its own CSV column (TitleJaccardBelowMin)
rather than silently dropped or forced into one of the four buckets.

ORCID is intentionally NOT part of this comparison: the 2026-12-07
decision on the shared matching rule specifies surname+first-initial
overlap only (no ORCID/OpenAlex-author-id leg) -- consistent with the
other two sites, which also compare on surname+first-initial alone.

The structural fingerprint (an Authors row with AuthorOrder IS NULL, or
an unsplit AuthorNameRaw matching ', ' + a digit) is reported as its own,
SEPARATE data-quality count in the summary -- a risk signal correlated
with the ingestion shape that produced PaperID 5973, NOT proof that any
specific DOI is wrong. Only the network-grounded verdict above decides
that.

Usage (run from backend/):
    python audit_doi_identity_network.py --out-dir reports/doi_identity_audit_2026-12-07
    python audit_doi_identity_network.py --out-dir ... --limit 200   # smaller run
"""
import argparse
import csv
import json
import os
import re
import sys
import time

import requests  # only used by fetch_crossref_fallback() below

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

import psycopg2  # noqa: E402

from litrix_db import db, setup_utf8_stdout, guard_host, require_explicit_local, resolve_host  # noqa: E402
from analytics.display_name import decode_linked_user_display_names  # noqa: E402
from doi_pipeline.identity_match import (  # noqa: E402
    TITLE_JACCARD_MIN,
    YEAR_DIFF_MAX,
    author_lists_overlap,
    parse_name,
    split_author_list,
)
from doi_pipeline.normalize import normalize_doi, title_token_jaccard  # noqa: E402
from scrapers.orcid import openalex_get  # noqa: E402

setup_utf8_stdout()

BATCH_SIZE = 50
BATCH_DELAY_SECONDS = 0.3  # polite -- OpenAlex's free listing endpoint has no $ budget,
                           # but this is still a bulk, scripted client.

_DSN_SHAPE_RE = re.compile(r'[a-zA-Z][\w+]*://[^/\s]*@')


def _redact(text) -> str:
    """Never print a connection string -- same convention as
    tools/run_readonly_sql.py's own _redact()."""
    text = str(text)
    dsn = os.environ.get('DATABASE_URL')
    if dsn:
        text = text.replace(dsn, '<DATABASE_URL redacted>')
    return _DSN_SHAPE_RE.sub('<redacted>@', text)


def fetch_target_papers(conn, limit=None):
    """Read-only. Every ResearchPaper with a stored DOI whose Source is
    'Scholar' or whose DoiResolvedBy is set -- see module docstring for
    why these two populations are in scope. Excludes any paper with
    "ExcludedReason" IS NOT NULL (2026-12-09): the 34 non-paper Scholar
    records (committee pages, editorial boards, etc.) are not research
    output, so their DOIs -- if they even have one -- are not in scope
    for an identity audit; every row this returns already satisfies
    ExcludedReason IS NULL, so summary.json's "official set" count never
    needs a second query."""
    sql = '''
        SELECT
            rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."Source",
            rp."DoiResolvedBy", rp."AffiliationVerified",
            COALESCE((SELECT string_agg(DISTINCT a."AuthorNameRaw", ' | ')
                      FROM "Authors" a WHERE a."PaperID" = rp."PaperID"
                      AND a."AuthorNameRaw" IS NOT NULL AND a."AuthorNameRaw" <> ''), '')
                AS authors_raw_text,
            COALESCE((SELECT string_agg(
                          DISTINCT COALESCE(u."ScholarDisplayName", '') || chr(31) ||
                                   COALESCE(u."FirstName", '') || chr(31) ||
                                   COALESCE(u."LastName", ''),
                          chr(30))
                      FROM "Authors" a2 JOIN "Users" u ON u."UserID" = a2."UserID"
                      WHERE a2."PaperID" = rp."PaperID"), '')
                AS linked_users_encoded,
            EXISTS (
                SELECT 1 FROM "Authors" a4 WHERE a4."PaperID" = rp."PaperID"
                AND (a4."AuthorOrder" IS NULL
                     OR (a4."AuthorNameRaw" LIKE '%,%' AND a4."AuthorNameRaw" ~ '[0-9]'))
            ) AS structural_fingerprint
        FROM "ResearchPaper" rp
        WHERE rp."DOI" IS NOT NULL AND rp."DOI" <> ''
          AND (rp."Source" = 'Scholar' OR rp."DoiResolvedBy" IS NOT NULL)
          AND rp."ExcludedReason" IS NULL
        ORDER BY rp."PaperID"
    '''
    if limit:
        sql += f' LIMIT {int(limit)}'
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    for row in rows:
        # 2026-12-08 hotfix: never feed a raw, un-filtered FirstName/
        # LastName concatenation into the author-overlap leg -- see
        # decode_linked_user_display_names()'s own docstring. Kept on the
        # row (not discarded) as albaha_authors -- the display-name chain,
        # never FullName_Ar -- for the CSV's AlBahaAuthorsOnPaper column.
        linked_names = decode_linked_user_display_names(row.pop('linked_users_encoded'))
        row['albaha_authors'] = linked_names
        row['authors_raw'] = (row.pop('authors_raw_text') or '') + ' | ' + ' | '.join(linked_names)
    return rows


def _format_name_pair(initial, surname):
    """(initial, surname) -- both as returned by doi_pipeline.identity_match's
    parse_name(), i.e. lowercase -- rendered for human review, e.g.
    ('m', 'krichen') -> 'Krichen M.'. Surname alone when there's no initial."""
    if not surname:
        return ''
    if initial:
        return f'{surname.capitalize()} {initial.upper()}.'
    return surname.capitalize()


def _parsed_author_pairs(pieces):
    """Deduplicated (initial, surname) pairs from an iterable of raw name
    pieces, in first-seen order -- the same shape/dedup
    doi_pipeline.identity_match.author_lists_overlap() computes
    internally, exposed here read-only for the CSV's OpenAlexAuthors/
    MatchedAuthorCount columns. Never imports that function's own private
    _dedup_preserve_order -- this is independent, display-only code, so a
    future change to the shared matching rule can't silently change what
    the CSV reports."""
    return list(dict.fromkeys(
        pair for pair in (parse_name(piece) for piece in pieces) if pair[1]))


def matched_author_count(our_authors_raw, oa_names):
    """How many (initial, surname) pairs our side and OpenAlex's side have
    in common -- the same overlap count author_lists_overlap() uses
    internally to decide MATCH/NO_AUTHOR_OVERLAP, surfaced as its own
    number so a human reviewing the grey-zone CSV doesn't have to
    recompute it by hand."""
    ours = set(_parsed_author_pairs(split_author_list(our_authors_raw)))
    theirs = set(_parsed_author_pairs(oa_names or []))
    return len(ours & theirs)


def fetch_openalex_batch(dois):
    """One free OpenAlex `works?filter=doi:a|b|c` call for up to 50
    normalized DOIs (BATCH_SIZE). Returns {normalized_doi: work_dict} for
    whatever OpenAlex actually found -- a DOI missing from the result is
    simply absent from the returned dict (NOT_FOUND_IN_OPENALEX, decided
    by the caller)."""
    if not dois:
        return {}
    data = openalex_get('works', {
        'filter': 'doi:' + '|'.join(dois),
        'per-page': len(dois),
        'select': 'doi,title,publication_year,authorships',
    })
    if not data:
        return {}
    out = {}
    for w in data.get('results') or []:
        doi = (w.get('doi') or '').replace('https://doi.org/', '')
        nd = normalize_doi(doi)
        if nd:
            out[nd] = w
    return out


def openalex_work_signals(work):
    """(year, title, names) -- `names` is a list of full display-name
    strings, the shape author_lists_overlap() needs for surname+first-
    initial comparison (a bare surname alone would lose the initial)."""
    year = work.get('publication_year')
    title = work.get('title')
    names = [((a.get('author') or {}).get('display_name') or '')
             for a in (work.get('authorships') or [])]
    return year, title, names


CROSSREF_REQUEST_TIMEOUT = 15


def crossref_user_agent():
    """Polite User-Agent with a mailto token, read from the environment at
    call time -- NEVER a hardcoded email (same convention
    affiliation_institution_crosscheck.py's own USER_AGENT uses). Omits
    the mailto clause entirely when LITRIX_CONTACT_EMAIL isn't set --
    Crossref's own etiquette guide treats a plain User-Agent as
    acceptable, just not preferential."""
    contact_email = os.environ.get('LITRIX_CONTACT_EMAIL')
    if contact_email:
        return f'Litrix-DoiIdentityAudit/1.0 (mailto:{contact_email})'
    return 'Litrix-DoiIdentityAudit/1.0'


def fetch_crossref_fallback(doi):
    """2026-12-09: read-only Crossref fallback (api.crossref.org/works/<doi>)
    for a DOI OpenAlex could not resolve (NOT_FOUND_IN_OPENALEX) -- same
    shape as openalex_work_signals()'s (year, title, names), so the
    caller can feed it straight into decide_verdict()/title_token_jaccard().
    Returns None on ANY failure (non-200, timeout, malformed JSON, no
    DOI) -- this is a fallback for a tool that must never crash because
    one more external call didn't pan out."""
    if not doi:
        return None
    try:
        resp = requests.get(
            f'https://api.crossref.org/works/{doi}',
            headers={'User-Agent': crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        item = (resp.json() or {}).get('message') or {}
    except Exception:
        return None

    titles = item.get('title') or []
    title = titles[0] if titles else None
    date = item.get('published-print') or item.get('published-online') or item.get('issued') or {}
    year = (date.get('date-parts') or [[None]])[0][0]
    names = [
        ' '.join(filter(None, [a.get('given'), a.get('family')]))
        for a in (item.get('author') or [])
    ]
    return year, title, [n for n in names if n]


def decide_verdict(our_year, our_authors_raw, oa_year, oa_names):
    """Both legs of the shared rule (see module docstring): missing
    evidence on either side fails that leg -- never treated as
    agreement."""
    year_ok = (
        our_year is not None and oa_year is not None
        and abs(int(our_year) - int(oa_year)) <= YEAR_DIFF_MAX
    )
    author_ok = author_lists_overlap(our_authors_raw, oa_names)
    if year_ok and author_ok:
        return 'MATCH'
    if not year_ok and not author_ok:
        return 'BOTH'
    if not year_ok:
        return 'YEAR_MISMATCH'
    return 'NO_AUTHOR_OVERLAP'


def main():
    ap = argparse.ArgumentParser(description=(
        'Read-only, network-based DOI-identity audit against live OpenAlex data'))
    ap.add_argument('--out-dir', required=True, help='Directory to write the CSV + summary into')
    ap.add_argument('--limit', type=int, default=None, help='Cap the number of papers audited')
    ap.add_argument('--local', action='store_true',
                     help='Allow running against local DB_* Postgres when DATABASE_URL is empty')
    args = ap.parse_args()

    require_explicit_local(args.local)

    os.makedirs(args.out_dir, exist_ok=True)

    database_url = os.environ.get('DATABASE_URL')
    if database_url:
        guard_host(resolve_host(database_url))

    try:
        conn = db() if not database_url else psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {_redact(e)}')
        sys.exit(1)

    try:
        papers = fetch_target_papers(conn, args.limit)
    except Exception as e:
        print(f'ERROR: query failed: {_redact(e)}')
        sys.exit(1)

    print(f'Papers in scope (Source=Scholar or DoiResolvedBy set, has a DOI): {len(papers)}')
    if not papers:
        conn.close()
        return

    rows = []
    verdict_by_verified = {}  # (verdict, AffiliationVerified) -> count
    structural_fingerprint_count = 0

    for i in range(0, len(papers), BATCH_SIZE):
        batch = papers[i:i + BATCH_SIZE]
        normalized = {normalize_doi(p['DOI']): p for p in batch if normalize_doi(p['DOI'])}
        print(f'  Batch {i // BATCH_SIZE + 1}: {len(normalized)} DOIs...')
        oa_results = fetch_openalex_batch(list(normalized.keys()))
        time.sleep(BATCH_DELAY_SECONDS)

        for nd, p in normalized.items():
            if p['structural_fingerprint']:
                structural_fingerprint_count += 1

            work = oa_results.get(nd)
            if work is None:
                # 2026-12-09: Crossref fallback -- same shared identity
                # rule, just against a different provider's record. A
                # successful fallback gets a '_CROSSREF'-suffixed verdict
                # so a reviewer can tell at a glance which provider
                # resolved it; Crossref also having nothing leaves the
                # verdict as plain NOT_FOUND_IN_OPENALEX (not found
                # anywhere, not just not found in OpenAlex).
                crossref_result = fetch_crossref_fallback(p['DOI'])
                if crossref_result is None:
                    verdict = 'NOT_FOUND_IN_OPENALEX'
                    oa_year = None
                    oa_title = None
                    oa_names = []
                    title_jaccard = 0.0
                    title_below_min = None
                else:
                    oa_year, oa_title, oa_names = crossref_result
                    verdict = decide_verdict(p['PubYear'], p['authors_raw'], oa_year, oa_names) + '_CROSSREF'
                    title_jaccard = title_token_jaccard(p['Title'], oa_title)
                    title_below_min = title_jaccard < TITLE_JACCARD_MIN
            else:
                oa_year, oa_title, oa_names = openalex_work_signals(work)
                verdict = decide_verdict(p['PubYear'], p['authors_raw'], oa_year, oa_names)
                title_jaccard = title_token_jaccard(p['Title'], oa_title)
                title_below_min = title_jaccard < TITLE_JACCARD_MIN

            key = (verdict, p['AffiliationVerified'])
            verdict_by_verified[key] = verdict_by_verified.get(key, 0) + 1

            local_authors = [_format_name_pair(*pair)
                              for pair in _parsed_author_pairs(split_author_list(p['authors_raw']))]
            openalex_authors = [_format_name_pair(*pair)
                                 for pair in _parsed_author_pairs(oa_names)]

            rows.append({
                'PaperID': p['PaperID'],
                'Title': (p['Title'] or '')[:200],
                'DOI': p['DOI'],
                'PubYear': p['PubYear'],
                'Source': p['Source'],
                'DoiResolvedBy': p['DoiResolvedBy'],
                'AffiliationVerified': p['AffiliationVerified'],
                'Verdict': verdict,
                'OpenAlexTitle': (oa_title or '')[:200],
                'OpenAlexYear': oa_year,
                'OpenAlexAuthors': '; '.join(openalex_authors),
                'LocalAuthors': '; '.join(local_authors),
                'MatchedAuthorCount': matched_author_count(p['authors_raw'], oa_names),
                'TitleJaccard': round(title_jaccard, 4),
                'TitleJaccardBelowMin': title_below_min,
                'AlBahaAuthorsOnPaper': '; '.join(p['albaha_authors']),
                'StructuralFingerprint': p['structural_fingerprint'],
            })

    conn.close()

    csv_path = os.path.join(args.out_dir, 'doi_identity_audit.csv')
    with open(csv_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f'\nCSV written: {csv_path} ({len(rows)} rows)')

    # Every row in `rows` already has ExcludedReason IS NULL (filtered at
    # the SQL level in fetch_target_papers) -- the "official set" (what
    # actually feeds the affiliation-review queue / public dashboard) is
    # therefore just its AffiliationVerified=TRUE subset, no second query
    # needed.
    official_verdict_counts = {}
    for (verdict, verified), count in verdict_by_verified.items():
        if verified:
            official_verdict_counts[verdict] = official_verdict_counts.get(verdict, 0) + count

    summary = {
        'total_audited': len(rows),
        'structural_fingerprint_count': structural_fingerprint_count,
        'note': ('structural_fingerprint_count is a data-quality signal (AuthorOrder NULL or '
                 'an unsplit AuthorNameRaw), counted independently of verdict -- it is NOT '
                 'proof that any specific DOI is wrong. total_audited and every count below '
                 'already exclude ExcludedReason IS NOT NULL papers (filtered in the query).'),
        'verdict_by_affiliation_verified': {
            f'{verdict}__AffiliationVerified={verified}': count
            for (verdict, verified), count in sorted(verdict_by_verified.items(), key=str)
        },
        'official_set_affiliation_verified_true': {
            'description': ('Counts restricted to AffiliationVerified = TRUE AND '
                             'ExcludedReason IS NULL -- the official, counted set.'),
            'total': sum(official_verdict_counts.values()),
            'by_verdict': dict(sorted(official_verdict_counts.items())),
        },
    }
    summary_path = os.path.join(args.out_dir, 'summary.json')
    with open(summary_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, default=str)
    print(f'Summary written: {summary_path}')
    print('\n' + json.dumps(summary, indent=2, default=str))


if __name__ == '__main__':
    main()
