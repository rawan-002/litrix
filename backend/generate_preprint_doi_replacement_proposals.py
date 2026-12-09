"""Read-only Crossref DOI-replacement proposals (2026-12-09 re-audit review).

For a small, hand-picked set of PaperIDs the re-audit review identified as
"NOT excluded -- published version carries a preprint-server DOI" (e.g.
PaperID 4742: a 10.48550/arXiv DOI, but actually published in CMC), this
searches Crossref by title (api.crossref.org/works?query.bibliographic=,
narrowed by +/- 1 publication year) and proposes a replacement DOI ONLY
when a candidate passes BOTH:
  1. doi_pipeline.identity_match.doi_identity_match() -- the SAME shared
     title/year/author-overlap rule used by resolve_doi_by_title(),
     detect_doi_identity_conflict(), and audit_doi_identity_network.py.
  2. The candidate DOI is NOT itself on a preprint-server prefix
     (preprint_filter.is_preprint_doi()/is_review_only_preprint_doi()) --
     never propose another preprint DOI as the "real" replacement.

This is READ-ONLY end to end: a read-only DB connection (same guard_host()
production protection as audit_doi_identity_network.py) plus read-only
Crossref GETs. It writes NOTHING to the database and does NOT touch
"ResearchPaper"."DOI" -- the output CSV is a proposal for a human to
review; applying an accepted proposal is a separate, future step (not
built here, per the "prepare, do not apply" instruction).

A paper with NO passing candidate still gets a row (ProposedDOI empty,
Note='NO_CONFIDENT_MATCH') so the reviewer can see every input paper was
actually considered, not silently dropped.

Also writes a second, unrelated CSV for the venue-cleanup-only follow-up
list (real DOI, just a wrong/garbled scraped venue string -- no DOI change
needed, no network lookup, straight from the DB).

Usage (run from backend/, DATABASE_URL set to the target DB):
    python generate_preprint_doi_replacement_proposals.py
"""
import csv
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

import psycopg2  # noqa: E402

from litrix_db import setup_utf8_stdout, guard_host, resolve_host  # noqa: E402
from analytics.display_name import decode_linked_user_display_names  # noqa: E402
from doi_pipeline.identity_match import doi_identity_match  # noqa: E402
from doi_pipeline.normalize import normalize_doi, title_token_jaccard  # noqa: E402
from preprint_filter import is_preprint_doi, is_review_only_preprint_doi  # noqa: E402
from audit_doi_identity_network import crossref_user_agent, CROSSREF_REQUEST_TIMEOUT  # noqa: E402

setup_utf8_stdout()

# "NOT excluded -- published version carries a preprint-server DOI (keep
# counted)" from the 2026-12-09 re-audit review.
REPLACEMENT_CANDIDATE_PAPER_IDS = [4742, 5488, 5733, 6099, 5776, 6017, 6510]

# "NOT excluded -- real DOI, wrong scraped venue string" -- venue-cleanup
# follow-up only, no DOI change needed.
VENUE_CLEANUP_FOLLOWUP_PAPER_IDS = [4215, 5341, 5636, 5684, 5752]

# "Hold for human review" -- unknown DOI registrant prefix. Not written to
# either CSV; just surfaced in the console output + summary below.
HELD_FOR_HUMAN_REVIEW_PAPER_IDS = [7627]

PROPOSALS_CSV_PATH = os.path.join('reports', 'preprint_doi_replacement_proposals_2026-12-09.csv')
VENUE_CLEANUP_CSV_PATH = os.path.join('reports', 'preprint_venue_cleanup_followup_2026-12-09.csv')

CROSSREF_SEARCH_ROWS = 5
CROSSREF_REQUEST_DELAY_SECONDS = 1.0  # polite -- a handful of papers, no bulk-rate need


def fetch_papers(conn, paper_ids):
    """Read-only. Title/DOI/PubYear/scraped-venue/authors_raw for exactly
    these PaperIDs -- same authors_raw shape (raw strings + linked-user
    display names) as audit_doi_identity_network.fetch_target_papers(), so
    doi_identity_match() sees the same evidence that tool already uses."""
    if not paper_ids:
        return []
    sql = '''
        SELECT
            rp."PaperID", rp."Title", rp."DOI", rp."PubYear",
            j."JournalName" AS scraped_venue,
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
                AS linked_users_encoded
        FROM "ResearchPaper" rp
        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        WHERE rp."PaperID" = ANY(%s)
        ORDER BY rp."PaperID"
    '''
    with conn.cursor() as cur:
        cur.execute(sql, (paper_ids,))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    for row in rows:
        linked_names = decode_linked_user_display_names(row.pop('linked_users_encoded'))
        row['authors_raw'] = (row.pop('authors_raw_text') or '') + ' | ' + ' | '.join(linked_names)
    return rows


def search_crossref_by_title(title, year=None, rows=CROSSREF_SEARCH_ROWS):
    """Read-only Crossref bibliographic search. Returns a list of dicts
    {doi, title, year, authors, venue} -- [] on any failure (non-200,
    timeout, malformed JSON, no title), same never-crash convention as
    audit_doi_identity_network.fetch_crossref_fallback()."""
    if not title:
        return []
    params = {'query.bibliographic': title, 'rows': rows}
    if year:
        try:
            y = int(year)
            params['filter'] = f'from-pub-date:{y - 1}-01-01,until-pub-date:{y + 1}-12-31'
        except (TypeError, ValueError):
            pass
    try:
        resp = requests.get(
            'https://api.crossref.org/works', params=params,
            headers={'User-Agent': crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        items = ((resp.json() or {}).get('message') or {}).get('items') or []
    except Exception:
        return []

    out = []
    for item in items:
        titles = item.get('title') or []
        cand_title = titles[0] if titles else None
        date = item.get('published-print') or item.get('published-online') or item.get('issued') or {}
        cand_year = (date.get('date-parts') or [[None]])[0][0]
        names = [' '.join(filter(None, [a.get('given'), a.get('family')]))
                 for a in (item.get('author') or [])]
        venues = item.get('container-title') or []
        out.append({
            'doi': item.get('DOI'),
            'title': cand_title,
            'year': cand_year,
            'authors': [n for n in names if n],
            'venue': venues[0] if venues else None,
        })
    return out


def best_replacement_candidate(paper, candidates):
    """The highest-title-Jaccard candidate that passes BOTH the shared
    identity rule and the not-itself-a-preprint-DOI check. None if no
    candidate qualifies."""
    current_doi_normalized = normalize_doi(paper['DOI'])
    best = None
    best_jaccard = -1.0
    for c in candidates:
        cand_doi_normalized = normalize_doi(c['doi'])
        if not cand_doi_normalized:
            continue
        if cand_doi_normalized == current_doi_normalized:
            continue  # not a replacement -- same DOI already on file
        if is_preprint_doi(cand_doi_normalized) or is_review_only_preprint_doi(cand_doi_normalized):
            continue  # never propose another preprint DOI as the "real" replacement
        if not doi_identity_match(paper['Title'], paper['PubYear'], paper['authors_raw'],
                                   c['title'], c['year'], c['authors']):
            continue
        jaccard = title_token_jaccard(paper['Title'], c['title'])
        if jaccard > best_jaccard:
            best = c
            best_jaccard = jaccard
    return best, (best_jaccard if best is not None else None)


def main():
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('ERROR: DATABASE_URL must be set (read-only; never falls back to Django settings).')
        sys.exit(1)
    guard_host(resolve_host(database_url))

    try:
        conn = psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    os.makedirs('reports', exist_ok=True)

    # ------------------------------------------------------------------
    # Part 1: DOI-replacement proposals (network lookups).
    # ------------------------------------------------------------------
    papers = fetch_papers(conn, REPLACEMENT_CANDIDATE_PAPER_IDS)
    proposal_rows = []
    for p in papers:
        print(f'PaperID {p["PaperID"]}: searching Crossref for {p["Title"][:80]!r} ({p["PubYear"]})...')
        candidates = search_crossref_by_title(p['Title'], p['PubYear'])
        time.sleep(CROSSREF_REQUEST_DELAY_SECONDS)
        best, jaccard = best_replacement_candidate(p, candidates)
        if best is None:
            proposal_rows.append({
                'PaperID': p['PaperID'],
                'CurrentDOI': p['DOI'],
                'CurrentScrapedVenue': p['scraped_venue'],
                'ProposedDOI': '',
                'ProposedVenue': '',
                'ProposedYear': '',
                'TitleJaccard': '',
                'Note': 'NO_CONFIDENT_MATCH',
            })
            print('  -> no confident match')
        else:
            proposal_rows.append({
                'PaperID': p['PaperID'],
                'CurrentDOI': p['DOI'],
                'CurrentScrapedVenue': p['scraped_venue'],
                'ProposedDOI': best['doi'],
                'ProposedVenue': best['venue'] or '',
                'ProposedYear': best['year'] or '',
                'TitleJaccard': round(jaccard, 4),
                'Note': '',
            })
            print(f'  -> proposed {best["doi"]} (title Jaccard {jaccard:.4f})')

    with open(PROPOSALS_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(proposal_rows[0].keys()) if proposal_rows else
                                 ['PaperID', 'CurrentDOI', 'CurrentScrapedVenue', 'ProposedDOI',
                                  'ProposedVenue', 'ProposedYear', 'TitleJaccard', 'Note'])
        writer.writeheader()
        writer.writerows(proposal_rows)
    print(f'\nProposals CSV written: {PROPOSALS_CSV_PATH} ({len(proposal_rows)} rows)')

    # ------------------------------------------------------------------
    # Part 2: venue-cleanup-only follow-up list (no network, DB-only).
    # ------------------------------------------------------------------
    venue_papers = fetch_papers(conn, VENUE_CLEANUP_FOLLOWUP_PAPER_IDS)
    venue_rows = [{
        'PaperID': p['PaperID'],
        'DOI': p['DOI'],
        'Title': (p['Title'] or '')[:200],
        'PubYear': p['PubYear'],
        'CurrentScrapedVenue': p['scraped_venue'],
        'Note': 'Real DOI -- wrong/garbled scraped venue string only. Venue-cleanup follow-up; no DOI change needed.',
    } for p in venue_papers]
    with open(VENUE_CLEANUP_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(venue_rows[0].keys()) if venue_rows else
                                 ['PaperID', 'DOI', 'Title', 'PubYear', 'CurrentScrapedVenue', 'Note'])
        writer.writeheader()
        writer.writerows(venue_rows)
    print(f'Venue-cleanup-followup CSV written: {VENUE_CLEANUP_CSV_PATH} ({len(venue_rows)} rows)')

    conn.close()

    print(f'\nHeld for human review (unknown DOI prefix, not written to any CSV): '
          f'{HELD_FOR_HUMAN_REVIEW_PAPER_IDS}')


if __name__ == '__main__':
    main()
