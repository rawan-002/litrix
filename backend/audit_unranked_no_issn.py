"""Read-only audit (2026-12-15): official papers whose linked journal has
NO ISSN at all, and which therefore never get a quartile from
paper_quartile() (migrations/20261212_paper_quartile_function.sql), may
actually belong to an SJR-ranked journal/book series -- mostly Springer
proceedings series (LNNS, AISC, LNBIP, LNCS, CCIS, ...) whose series ISSN
Crossref carries on the chapter DOI, but which this Journals row never
recorded because it was created from a title string alone.

NO WRITES anywhere in this script. It only proposes a relink; nothing is
applied. See apply_journal_merge.py / apply_duplicate_exclusion.py for the
write-side convention this repo uses when a human approves a CSV like the
one this script produces.

Population (read-only SQL, see fetch_population()):
    "ResearchPaper"."AffiliationVerified" = TRUE
    AND "ResearchPaper"."ExcludedReason" IS NULL
    AND paper_quartile("ResearchPaper"."JournalID", "ResearchPaper"."PubYear")
        NOT IN ('Q1','Q2','Q3','Q4')   -- includes NULL (unranked)
    AND the linked "Journals" row has empty ISSN_Print AND empty ISSN_Online
(an INNER JOIN to "Journals" -- a paper with no JournalID at all is out of
scope; it has no "linked journal" to have an empty ISSN).

Per DOI-bearing paper in that population:
  1. One Crossref lookup (api.crossref.org/works/<doi>, same endpoint/
     User-Agent/timeout as audit_paper_venue_links.fetch_crossref_venue()
     and audit_doi_identity_network.fetch_crossref_fallback() -- see
     fetch_crossref_work() below, which combines what those two functions
     fetch separately into the one container-title + ISSN list + published
     year this audit needs, so no DOI is ever fetched from Crossref twice).
     Disk-cached (same atomic-write pattern as audit_paper_venue_links.py's
     cache, imported from there) under reports/unranked_no_issn_audit_cache/
     -- a distinct cache dir from paper_venue_audit_cache/, since the cached
     shape here (container_title/issns/year) differs from that script's
     (display_name/issn_l/issns/type/method/crossref_issns).
  2. Every Crossref ISSN (normalized, no hyphen -- classification.
     scimago_import.normalize_issn()) is matched against the local
     scimagojr<year>.csv for the paper's own PubYear, clamped to [2006,
     2025] exactly like paper_quartile() itself (clamp_ranking_year(),
     reused from audit_paper_venue_links.py). First ISSN that matches an
     SJR row wins; its Title/Type/"SJR Best Quartile" are recorded.
  3. If the matched SJR row's quartile is Q1-Q4, look for an EXISTING
     "Journals" row (any of this paper's Crossref ISSNs matching its
     ISSN_Print or ISSN_Online) via build_issn_index()/find_target_journal()
     -- reused verbatim from audit_paper_venue_links.py, which already
     implements exactly this "existing row holding the rankings, else any
     existing row with that ISSN, else None" search.

Actions (proposals.csv, one row per paper in the population):
  NO_DOI                 -- paper has no DOI; can't look anything up.
  NO_SJR_MATCH            -- has a DOI, but either Crossref returned no
                             usable ISSN, or none of its ISSNs appear in
                             the paper's own SJR year-file.
  PROCEEDINGS_NO_QUARTILE -- an SJR row matched (so we know what it IS),
                             but its own "SJR Best Quartile" is empty --
                             common for a conference-proceedings series
                             SCImago carries with no quartile assigned.
  RELINK                  -- SJR match has a real Q1-Q4 quartile AND an
                             existing "Journals" row already carries that
                             ISSN -- propose moving the paper there.
  NEED_NEW_JOURNAL        -- same as RELINK, but no existing "Journals" row
                             has that ISSN; this script creates nothing.

Outputs (reports/unranked_no_issn_audit_<run-date>/):
    proposals.csv  -- PaperID, DOI, PubYear, CurrentJournalID,
                      CurrentJournalName, CrossrefContainer, CrossrefISSNs,
                      SJRTitle, SJRType, SJRQuartileAtYear, TargetJournalID,
                      TargetJournalName, Action
    summary.json   -- counts per Action, quartile-gain breakdown (RELINK
                      rows only), and the JournalID 899 -> 2137 merge-
                      candidate check (report only -- see check_899_merge_
                      candidate(), no merge performed).

Usage (run from backend/):
    python audit_unranked_no_issn.py [--local] [--refresh]
--local is required whenever DATABASE_URL is empty (would otherwise
silently target local Postgres -- see litrix_db.require_explicit_local()).
A non-local DATABASE_URL (production) is refused unless LITRIX_ALLOW_PROD=1
is set in the environment (litrix_db.guard_host()) -- this script never
sets that itself; the operator does, deliberately, when ready to run it
against production.
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import date

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
from audit_doi_identity_network import crossref_user_agent, CROSSREF_REQUEST_TIMEOUT  # noqa: E402
from audit_paper_venue_links import (  # noqa: E402
    clamp_ranking_year, build_issn_index, find_target_journal,
    fetch_all_journals, fetch_ranked_journal_ids,
    load_cached_resolution, save_cached_resolution,
)
from classification.scimago_import import normalize_issn, split_issn_field  # noqa: E402
from import_scimago_rankings import discover_sjr_files  # noqa: E402

setup_utf8_stdout()

CROSSREF_CACHE_DIR = os.path.join('reports', 'unranked_no_issn_audit_cache')
REQUEST_DELAY_SECONDS = 1.0

MERGE_CANDIDATE_JOURNAL_ID = 899
MERGE_CANDIDATE_TARGET_ID = 2137

PROPOSAL_FIELDS = [
    'PaperID', 'DOI', 'PubYear', 'CurrentJournalID', 'CurrentJournalName',
    'CrossrefContainer', 'CrossrefISSNs', 'SJRTitle', 'SJRType',
    'SJRQuartileAtYear', 'TargetJournalID', 'TargetJournalName', 'Action',
]

QUARTILES = ('Q1', 'Q2', 'Q3', 'Q4')


# ---------------------------------------------------------------------------
# DB read (one query, read-only) -- see fetch_population()'s docstring.
# ---------------------------------------------------------------------------

def fetch_population(conn):
    """Every official, non-excluded paper whose linked journal has NO
    ISSN at all and whose quartile (via paper_quartile(), the single
    choke-point SQL function -- migrations/20261212_paper_quartile_
    function.sql) is not Q1-Q4. INNER JOIN "Journals": a paper with no
    JournalID has no "linked journal" to have an empty ISSN, so it is out
    of scope for THIS audit (it would need a journal link first, a
    different problem). Quartile filtering is done in Python (see
    `row['Quartile'] not in QUARTILES` at the call site) rather than in
    this SQL so a surprising non-Q1..Q4 value from paper_quartile() is
    still included defensively instead of silently excluded by a NOT IN."""
    sql = '''
        SELECT rp."PaperID", rp."DOI", rp."PubYear", rp."JournalID",
               j."JournalName",
               paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile"
        FROM "ResearchPaper" rp
        JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        WHERE rp."AffiliationVerified" = TRUE
          AND rp."ExcludedReason" IS NULL
          AND COALESCE(TRIM(j."ISSN_Print"), '') = ''
          AND COALESCE(TRIM(j."ISSN_Online"), '') = ''
        ORDER BY rp."PaperID"
    '''
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [c.name for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return [r for r in rows if r['Quartile'] not in QUARTILES]


def check_899_merge_candidate(conn):
    """Report-only (step 7 of the task): confirm JournalID 899 ("...
    6 (1), 2015", no ISSN) and 2137 (the proper IJACSA row) both exist and
    look like the expected merge pair. Returns a dict for summary.json;
    never merges anything."""
    with conn.cursor() as cur:
        cur.execute(
            'SELECT "JournalID", "JournalName", "ISSN_Print", "ISSN_Online" '
            'FROM "Journals" WHERE "JournalID" = ANY(%s)',
            ([MERGE_CANDIDATE_JOURNAL_ID, MERGE_CANDIDATE_TARGET_ID],),
        )
        rows = {r[0]: {'JournalName': r[1], 'ISSN_Print': r[2], 'ISSN_Online': r[3]}
                for r in cur.fetchall()}
    with conn.cursor() as cur:
        cur.execute(
            'SELECT COUNT(*) FROM "ResearchPaper" WHERE "JournalID" = %s',
            (MERGE_CANDIDATE_JOURNAL_ID,),
        )
        paper_count = cur.fetchone()[0]
    return {
        'source_journal_id': MERGE_CANDIDATE_JOURNAL_ID,
        'source_journal': rows.get(MERGE_CANDIDATE_JOURNAL_ID),
        'target_journal_id': MERGE_CANDIDATE_TARGET_ID,
        'target_journal': rows.get(MERGE_CANDIDATE_TARGET_ID),
        'papers_on_source': paper_count,
        'note': 'report only -- no merge performed by this script',
    }


# ---------------------------------------------------------------------------
# Crossref (network, cached) -- NO DB access.
# ---------------------------------------------------------------------------

def fetch_crossref_work(doi):
    """One GET to api.crossref.org/works/<doi> -- same endpoint, User-Agent
    (crossref_user_agent()) and timeout (CROSSREF_REQUEST_TIMEOUT) as
    audit_paper_venue_links.fetch_crossref_venue() and audit_doi_identity_
    network.fetch_crossref_fallback(), combined into the one call this
    audit needs (container-title + ISSN list + published year) so a DOI is
    never fetched from Crossref twice. Returns None on any failure
    (non-200, timeout, malformed JSON, no DOI)."""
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
    containers = item.get('container-title') or []
    container_title = containers[0] if containers else None
    issns = item.get('ISSN') or []
    date_parts = item.get('published-print') or item.get('published-online') or item.get('issued') or {}
    year = (date_parts.get('date-parts') or [[None]])[0][0]
    return {'container_title': container_title, 'issns': issns, 'year': year}


def resolve_crossref_cached(doi, cache_dir=CROSSREF_CACHE_DIR):
    """Cache-or-fetch for one DOI. An empty dict {} is a valid, cached
    'fetched, nothing usable' result -- distinct from None, which means
    'not yet fetched' (load_cached_resolution()'s own convention, reused
    verbatim from audit_paper_venue_links.py)."""
    cached = load_cached_resolution(doi, cache_dir)
    if cached is not None:
        return cached
    result = fetch_crossref_work(doi) or {}
    time.sleep(REQUEST_DELAY_SECONDS)
    save_cached_resolution(doi, result, cache_dir)
    return result


# ---------------------------------------------------------------------------
# SCImago year-file lookup -- local CSV only, no DB, no network.
# ---------------------------------------------------------------------------

def load_sjr_year_index(year, _cache=None):
    """{normalized_issn: {'title', 'type', 'quartile'}} for one SCImago
    year-file (scimagojr<year>.csv, repo root). Same delimiter-detection
    and column-matching as import_scimago_rankings.load_sjr_rows(), plus
    the Type column that script doesn't need but this audit does. Indexed
    by every normalized ISSN the row's Issn field holds (classification.
    scimago_import.split_issn_field()) -- first-seen row wins for a given
    ISSN (SCImago's own yearly files don't repeat an ISSN across rows in
    practice). In-process cached per year via the mutable-default-as-cache
    idiom (deliberate here: one process, one run, never re-entered)."""
    if _cache is None:
        _cache = load_sjr_year_index._cache
    if year in _cache:
        return _cache[year]
    files = discover_sjr_files()
    index = {}
    path = files.get(year)
    if path:
        with open(path, encoding='utf-8-sig') as f:
            sample = f.read(2048)
            f.seek(0)
            delim = ';' if sample.count(';') > sample.count(',') else ','
            reader = csv.DictReader(f, delimiter=delim)
            col_title = next((c for c in reader.fieldnames if c.lower() == 'title'), None)
            col_type = next((c for c in reader.fieldnames if c.lower() == 'type'), None)
            col_issn = next((c for c in reader.fieldnames if c.lower() == 'issn'), None)
            col_quartile = next((c for c in reader.fieldnames if 'best quartile' in c.lower()), None)
            for row in reader:
                title = (row.get(col_title) or '').strip() if col_title else ''
                sjr_type = (row.get(col_type) or '').strip() if col_type else ''
                quartile = (row.get(col_quartile) or '').strip() if col_quartile else ''
                if quartile == '-':
                    quartile = ''
                for issn in split_issn_field(row.get(col_issn) or '' if col_issn else ''):
                    index.setdefault(issn, {
                        'title': title or None, 'type': sjr_type or None,
                        'quartile': quartile or None,
                    })
    _cache[year] = index
    return index


load_sjr_year_index._cache = {}


# ---------------------------------------------------------------------------
# Pure classification -- no DB, no network, no file I/O.
# ---------------------------------------------------------------------------

def classify_proposal(crossref_result, pub_year, issn_index, ranked_journal_ids):
    """Pure. `crossref_result` is resolve_crossref_cached()'s return value
    (a dict, possibly empty). Returns a dict with CrossrefContainer,
    CrossrefISSNs, SJRTitle, SJRType, SJRQuartileAtYear, TargetJournalID,
    TargetJournalName, Action -- everything proposals.csv needs except the
    paper-identity columns, which the caller already has."""
    out = {
        'CrossrefContainer': '', 'CrossrefISSNs': '', 'SJRTitle': '',
        'SJRType': '', 'SJRQuartileAtYear': '', 'TargetJournalID': '',
        'TargetJournalName': '', 'Action': '',
    }
    crossref_result = crossref_result or {}
    out['CrossrefContainer'] = crossref_result.get('container_title') or ''
    crossref_issns = crossref_result.get('issns') or []
    out['CrossrefISSNs'] = '; '.join(crossref_issns)

    normalized = []
    for issn in crossref_issns:
        n = normalize_issn(issn)
        if n and n not in normalized:
            normalized.append(n)
    if not normalized:
        out['Action'] = 'NO_SJR_MATCH'
        return out

    year = clamp_ranking_year(pub_year)
    sjr_index = load_sjr_year_index(year) if year is not None else {}
    match = None
    for n in normalized:
        if n in sjr_index:
            match = sjr_index[n]
            break
    if match is None:
        out['Action'] = 'NO_SJR_MATCH'
        return out

    out['SJRTitle'] = match['title'] or ''
    out['SJRType'] = match['type'] or ''
    quartile = match['quartile']
    out['SJRQuartileAtYear'] = quartile or ''

    if quartile not in QUARTILES:
        out['Action'] = 'PROCEEDINGS_NO_QUARTILE'
        return out

    target = find_target_journal(set(normalized), issn_index, ranked_journal_ids)
    if target:
        out['TargetJournalID'] = target['JournalID']
        out['TargetJournalName'] = target['JournalName']
        out['Action'] = 'RELINK'
    else:
        out['Action'] = 'NEED_NEW_JOURNAL'
    return out


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def run_audit(population, issn_index, ranked_journal_ids, resolve_crossref=resolve_crossref_cached):
    """Pure given `resolve_crossref` (defaults to the real cached-network
    one; tests pass a stub). Returns the list of proposal-row dicts, in
    population order."""
    proposals = []
    total = len(population)
    for i, p in enumerate(population, 1):
        row = {
            'PaperID': p['PaperID'], 'DOI': p['DOI'] or '', 'PubYear': p['PubYear'],
            'CurrentJournalID': p['JournalID'], 'CurrentJournalName': p['JournalName'],
        }
        doi = (p['DOI'] or '').strip()
        if not doi:
            row.update({
                'CrossrefContainer': '', 'CrossrefISSNs': '', 'SJRTitle': '',
                'SJRType': '', 'SJRQuartileAtYear': '', 'TargetJournalID': '',
                'TargetJournalName': '', 'Action': 'NO_DOI',
            })
            proposals.append(row)
            continue
        print(f'[{i}/{total}] PaperID {p["PaperID"]}: DOI {doi}')
        crossref_result = resolve_crossref(doi)
        row.update(classify_proposal(crossref_result, p['PubYear'], issn_index, ranked_journal_ids))
        proposals.append(row)
    return proposals


def write_outputs(proposals, merge_candidate, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    proposals_path = os.path.join(output_dir, 'proposals.csv')
    with open(proposals_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=PROPOSAL_FIELDS)
        writer.writeheader()
        for row in proposals:
            writer.writerow(row)

    action_counts = {}
    gain_by_quartile = {'Q1': 0, 'Q2': 0, 'Q3': 0, 'Q4': 0}
    for row in proposals:
        action_counts[row['Action']] = action_counts.get(row['Action'], 0) + 1
        if row['Action'] == 'RELINK' and row['SJRQuartileAtYear'] in QUARTILES:
            gain_by_quartile[row['SJRQuartileAtYear']] += 1

    summary = {
        'population_total': len(proposals),
        'action_counts': action_counts,
        'relink_quartile_gain': gain_by_quartile,
        'merge_candidate_899_into_2137': merge_candidate,
    }
    summary_path = os.path.join(output_dir, 'summary.json')
    with open(summary_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'proposals.csv: {len(proposals)} rows -> {proposals_path}')
    print(f'summary.json: {json.dumps(summary, indent=2, ensure_ascii=False, default=str)}')
    return summary


# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--local', action='store_true',
                         help='Confirm running against local Postgres (DATABASE_URL empty).')
    parser.add_argument('--refresh', action='store_true',
                         help='Ignore the on-disk Crossref cache and re-fetch every DOI.')
    args = parser.parse_args()

    require_explicit_local(args.local)

    conn = db()
    conn.set_session(readonly=True)
    try:
        population = fetch_population(conn)
        journals_by_id = fetch_all_journals(conn)
        ranked_journal_ids = fetch_ranked_journal_ids(conn)
        merge_candidate = check_899_merge_candidate(conn)
    finally:
        conn.close()

    issn_index = build_issn_index(journals_by_id)
    print(f'DB connection closed. Population (unranked, no-ISSN journal): {len(population)}')

    cache_dir = CROSSREF_CACHE_DIR

    def resolver(doi):
        if args.refresh:
            result = fetch_crossref_work(doi) or {}
            time.sleep(REQUEST_DELAY_SECONDS)
            save_cached_resolution(doi, result, cache_dir)
            return result
        return resolve_crossref_cached(doi, cache_dir)

    proposals = run_audit(population, issn_index, ranked_journal_ids, resolve_crossref=resolver)

    output_dir = os.path.join('reports', f'unranked_no_issn_audit_{date.today().isoformat()}')
    write_outputs(proposals, merge_candidate, output_dir)


if __name__ == '__main__':
    main()
