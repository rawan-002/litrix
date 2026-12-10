"""Read-only venue re-link proposals for the "junk journal records" audit
(2026-12-10) -- reports/junk_journal_records_audit_2026-12-10.sql's
candidates: "Journals" rows whose stored name is actually a scraped
citation string (e.g. "Available at SSRN 6630798, 0") even though the
papers linked to them carry real, resolvable DOIs at genuine publishers.

For every such linked, non-excluded paper that has a DOI AND whose DOI is
NOT itself on a preprint-server prefix (preprint_filter.is_preprint_doi()/
is_review_only_preprint_doi() -- out of scope here; that's the separate
preprint-exclusion concern), fetches the real venue from Crossref
(container-title + ISSN, by DOI -- never a title search) and proposes
which EXISTING "Journals" row to re-link "ResearchPaper"."JournalID" to:
  1. Match by ISSN first (either of Crossref's ISSNs against either of
     "Journals"."ISSN_Print"/"ISSN_Online", normalized).
  2. Else by EXACT normalized name (classification.classify.
     normalize_journal_name() against "Journals"."NormalizedName", or
     that same normalization of "JournalName" for a row missing
     "NormalizedName").
  3. Else: NEW (no existing Journals row matches; one would need to be
     created -- not done by this script).

This makes NO writes anywhere -- not to "ResearchPaper", not to
"Journals" (unlike scrapers/scholar.py's find_journal_id(), which
backfills a found row's missing ISSN as a side effect; this script never
calls that function for exactly that reason -- a read-only proposals tool
must not mutate anything while generating a CSV for human review). Output:
reports/junk_journal_relink_proposals_2026-12-10.csv. A human reviews this
before any relink-applying tool is built.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python generate_junk_journal_relink_proposals.py
"""
import csv
import os
import re
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

import psycopg2  # noqa: E402

from litrix_db import setup_utf8_stdout, guard_host, resolve_host  # noqa: E402
from classification.classify import normalize_journal_name  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from preprint_filter import is_preprint_doi, is_review_only_preprint_doi  # noqa: E402
from audit_doi_identity_network import crossref_user_agent, CROSSREF_REQUEST_TIMEOUT  # noqa: E402

setup_utf8_stdout()

JUNK_JOURNAL_NAME_RE = (
    r"\yarxiv\y|\yssrn\y|\ytechrxiv\y|\yauthorea\y|\ypreprints\y|"
    r"\yresearch\s+square\y|\yavailable\s+at\y|\ypreprint\s+arxiv\y"
)
JUNK_JOURNAL_TAIL_RE_1 = r',\s*(19|20)\d{2}\s*$'
JUNK_JOURNAL_TAIL_RE_2 = r',\s*0\s*$'

OUTPUT_CSV_PATH = os.path.join('reports', 'junk_journal_relink_proposals_2026-12-10.csv')

CROSSREF_REQUEST_DELAY_SECONDS = 1.0  # polite -- a handful of papers, no bulk-rate need


def fetch_junk_linked_papers(conn):
    """Read-only. Same junk-name match as reports/junk_journal_records_
    audit_2026-12-10.sql's statement 2, restricted here to rows that
    actually have a DOI (a paper with no DOI can't be looked up on
    Crossref by DOI, so it's simply out of scope for this proposals
    tool -- still visible in the audit SQL's own output)."""
    sql = '''
        SELECT
            rp."PaperID", rp."DOI", j."JournalID" AS current_journal_id,
            j."JournalName" AS current_journal_name
        FROM "Journals" j
        JOIN "ResearchPaper" rp ON rp."JournalID" = j."JournalID"
        WHERE rp."ExcludedReason" IS NULL
          AND rp."DOI" IS NOT NULL AND TRIM(rp."DOI") <> ''
          AND (
            j."JournalName" ~* %s
            OR j."JournalName" ~ %s
            OR j."JournalName" ~ %s
          )
        ORDER BY j."JournalID", rp."PaperID"
    '''
    with conn.cursor() as cur:
        cur.execute(sql, (JUNK_JOURNAL_NAME_RE, JUNK_JOURNAL_TAIL_RE_1, JUNK_JOURNAL_TAIL_RE_2))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def fetch_all_journals(conn):
    """Read-only. Every existing Journals row, for in-memory ISSN/
    normalized-name matching -- never mutated."""
    with conn.cursor() as cur:
        cur.execute('SELECT "JournalID", "JournalName", "NormalizedName", '
                     '"ISSN_Print", "ISSN_Online" FROM "Journals"')
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def normalize_issn(issn):
    """Strips a leading "ISSN-"/"ISSN " tag (same convention as
    scopus_attribution_fix.py's normalize_issn() -- some pre-existing
    Journals.ISSN_Print rows carry that Scopus-style prefix) down to the
    plain 8-char form, so a Crossref ISSN matches regardless of which
    shape either side happens to be in."""
    if not issn:
        return None
    n = re.sub(r'(?i)^issn[\s-]*', '', str(issn).strip())
    n = ''.join(c for c in n.upper() if c.isalnum())
    return n if len(n) == 8 else None


def build_journal_indexes(journals):
    """({normalized_issn: JournalID}, {normalized_name: JournalID}) --
    built once, read-only, from fetch_all_journals()'s snapshot."""
    by_issn = {}
    by_name = {}
    for j in journals:
        for issn_col in ('ISSN_Print', 'ISSN_Online'):
            n = normalize_issn(j[issn_col])
            if n and n not in by_issn:
                by_issn[n] = j['JournalID']
        norm_name = j['NormalizedName'] or normalize_journal_name(j['JournalName'])
        if norm_name and norm_name not in by_name:
            by_name[norm_name] = j['JournalID']
    return by_issn, by_name


def fetch_crossref_venue(doi):
    """Read-only Crossref lookup BY DOI (never a title search). Returns
    (container_title, issn_list) -- (None, []) on any failure (non-200,
    timeout, malformed JSON, no DOI), same never-crash convention as
    audit_doi_identity_network.fetch_crossref_fallback()."""
    if not doi:
        return None, []
    try:
        resp = requests.get(
            f'https://api.crossref.org/works/{doi}',
            headers={'User-Agent': crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None, []
        item = (resp.json() or {}).get('message') or {}
    except Exception:
        return None, []
    containers = item.get('container-title') or []
    container_title = containers[0] if containers else None
    issns = item.get('ISSN') or []
    return container_title, issns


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

    papers = fetch_junk_linked_papers(conn)
    journals = fetch_all_journals(conn)
    by_issn, by_name = build_journal_indexes(journals)
    conn.close()

    print(f'Junk-journal-linked papers with a DOI: {len(papers)}')

    rows = []
    for p in papers:
        doi_normalized = normalize_doi(p['DOI'])
        if is_preprint_doi(doi_normalized) or is_review_only_preprint_doi(doi_normalized):
            print(f'PaperID {p["PaperID"]}: DOI is itself preprint-prefixed -- out of scope, skipped.')
            continue

        print(f'PaperID {p["PaperID"]}: looking up {p["DOI"]} on Crossref...')
        container_title, issns = fetch_crossref_venue(p['DOI'])
        time.sleep(CROSSREF_REQUEST_DELAY_SECONDS)

        proposed_journal_id = None
        match_method = ''
        for issn in issns:
            n = normalize_issn(issn)
            if n and n in by_issn:
                proposed_journal_id = by_issn[n]
                match_method = 'issn'
                break
        if proposed_journal_id is None and container_title:
            norm_name = normalize_journal_name(container_title)
            if norm_name and norm_name in by_name:
                proposed_journal_id = by_name[norm_name]
                match_method = 'normalized_name'
        if proposed_journal_id is None:
            match_method = 'NEW'

        proposed_journal_name = next(
            (j['JournalName'] for j in journals if j['JournalID'] == proposed_journal_id), '')

        rows.append({
            'PaperID': p['PaperID'],
            'DOI': p['DOI'],
            'CurrentJournalID': p['current_journal_id'],
            'CurrentJournalName': p['current_journal_name'],
            'CrossrefContainerTitle': container_title or '',
            'CrossrefISSN': '; '.join(issns),
            'ProposedJournalID': proposed_journal_id or '',
            'ProposedJournalName': proposed_journal_name,
            'MatchMethod': match_method,
        })
        print(f'  -> {match_method}'
              + (f' (JournalID {proposed_journal_id})' if proposed_journal_id else ''))

    fieldnames = ['PaperID', 'DOI', 'CurrentJournalID', 'CurrentJournalName',
                  'CrossrefContainerTitle', 'CrossrefISSN', 'ProposedJournalID',
                  'ProposedJournalName', 'MatchMethod']
    with open(OUTPUT_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    print(f'\nProposals CSV written: {OUTPUT_CSV_PATH} ({len(rows)} rows)')


if __name__ == '__main__':
    main()
