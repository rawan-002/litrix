"""Read-only PER-PAPER venue-link audit, v3 (2026-12-11). NO writes anywhere.

v2 of this script (same filename, prior commit) crashed on a real
production run after 1833/1833 network lookups (~80 min): psycopg2.
OperationalError "SSL connection has been closed unexpectedly" inside
fetch_quartile(), called from the per-paper verdict loop AFTER the whole
network-resolution phase. Neon drops an SSL connection left idle that
long -- the connection opened at the start of the run was still the one
in use ~80 minutes later. Nothing was written; the entire run was lost.

v3 fixes this with three changes:
  1. Phased execution, enforced structurally (not just by convention):
     load_db_snapshot(conn) is the ONLY function that touches the
     database, called exactly once, before any network call, and its
     caller closes the connection immediately afterward. resolve_all_
     dois() (the network phase) and classify_and_write() (the
     classification/output phase) take NO connection parameter at all --
     there is no DB handle in scope for them to accidentally use, dead
     or not. In practice this means every DB read that used to happen
     after the network phase (fetch_quartile() per JournalID,
     fetch_department_for_paper_ids()) is replaced by an in-memory
     equivalent computed once from data load_db_snapshot() already
     fetched (build_quartile_index(), raw dept_rows passed straight
     through) -- no "open a fresh connection if unavoidable" fallback
     was needed, because nothing turned out to be unavoidable.
  2. Disk cache for OpenAlex/Crossref lookups, one JSON file per DOI
     under reports/paper_venue_audit_cache/ (resolve_cache_path()/
     load_cached_resolution()/save_cached_resolution(), atomic write via
     a temp file + os.replace so a crash mid-write can't corrupt a cache
     entry). Reused on every re-run -- a crash (or Ctrl-C) during the
     ~80-minute network phase now costs only the DOIs not yet resolved,
     never the whole run. --refresh ignores the cache and re-fetches
     every DOI (still writing fresh cache entries).
  3. per_paper.csv is now written incrementally, one row at a time with
     an explicit flush() right after, inside classify_and_write()'s main
     loop -- a crash during classification (the one DB-free phase left)
     still leaves every row computed so far on disk instead of losing
     the whole write at the end.

Everything below this point (verdict scheme, rankings-suspect audit,
quartile-impact methodology) is UNCHANGED from v2 -- only the execution
phasing, caching, and output durability changed. See the original v2
commit for the full history of why the verdict/output *shape* looks the
way it does (RENAME_IN_PLACE vs MIXED_ROW vs TRUE_MISLINK etc.).

v2 verdicts (per paper, except RENAME_IN_PLACE/MIXED_ROW which describe the
whole junk-named "Journals" ROW and are shared by every paper linked to it):
  OK                   -- current row is not junk-named and matches the
                           resolved venue (by ISSN-L, or by exact normalized
                           name when neither side has an ISSN).
  RENAME_IN_PLACE       -- current row IS junk-named, and every one of its
                           linked, resolvable papers agrees on one real
                           venue. Proposal: rename THIS row to that venue's
                           clean name + ISSN-L. Rankings stay on the row --
                           nothing moves.
  MIXED_ROW             -- current row IS junk-named, but its linked papers
                           resolve to more than one distinct real venue.
                           See mixed_row_splits.csv for the breakdown. A
                           paper that matches the row's MAJORITY venue is
                           left alone (same as RENAME_IN_PLACE); a minority
                           outlier is treated as a TRUE_MISLINK for the
                           purpose of the quartile-impact estimate below.
  NO_LINK               -- paper has no JournalID at all.
  CONFERENCE_VARIANT    -- current row is not junk-named, ISSN/name don't
                           match, but both the current and resolved venues
                           look like conference proceedings of the same
                           series (fuzzy name match after stripping
                           ordinals/years/"proceedings of the").
  TRUE_MISLINK          -- current row is not junk-named, and neither ISSN
                           nor a conference-series match explains the
                           mismatch: different ISSN-L, or journal vs
                           conference.
  UNRESOLVED            -- OpenAlex and Crossref both returned nothing
                           usable for this DOI.

Rankings sanity audit (rankings_suspect.csv): every JournalRankings row
whose own Issn (or, failing that, its Journals row's ISSN, or failing
that, its NormalizedName vs the majority resolved venue name) disagrees
with the MAJORITY resolved venue of its row's linked papers, OR whose
Journals row is named for a preprint platform (arXiv/SSRN/TechRxiv/
Authorea/Preprints.org/Research Square) -- a preprint platform should
never itself carry a journal quartile.

Quartile impact: "after" quartile is the quartile of wherever this plan
would actually leave the paper -- same row (unchanged) for RENAME_IN_PLACE
and majority-matching MIXED_ROW papers; the existing row (junk OR clean,
preferring whichever one actually holds JournalRankings; NEW/unranked if
none exists) for NO_LINK, TRUE_MISLINK, and MIXED_ROW outliers; also
re-derived (same target search) for any paper currently on a
RANKING_SUSPECT row, even if its own verdict is otherwise OK/RENAME_IN_PLACE/
CONFERENCE_VARIANT. Reported for the AffiliationVerified=TRUE AND
ExcludedReason IS NULL set, overall and per department
(department_for_paper), with the full list of quartile-changing papers and
why in quartile_changes.csv.

Outputs under reports/paper_venue_audit_2026-12-11_v2/: per_paper.csv,
rename_proposals.csv, mixed_row_splits.csv, rankings_suspect.csv,
quartile_changes.csv, summary.json. Papers without a DOI are counted only.
Cache (survives across runs, reports/paper_venue_audit_cache/): one JSON
per DOI with the resolved venue (or 'unresolved').

Usage (run from backend/, DATABASE_URL set to the target DB):
    python audit_paper_venue_links.py [--refresh]
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.parse
from collections import Counter

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import setup_utf8_stdout, guard_host, resolve_host, _load_dotenv_once  # noqa: E402
from classification.classify import normalize_journal_name  # noqa: E402
from audit_doi_identity_network import crossref_user_agent, CROSSREF_REQUEST_TIMEOUT  # noqa: E402

setup_utf8_stdout()

OUTPUT_DIR = os.path.join('reports', 'paper_venue_audit_2026-12-11_v2')
CACHE_DIR = os.path.join('reports', 'paper_venue_audit_cache')

# Neon drops idle SSL connections (the exact production crash this version
# fixes) -- same keepalive values as litrix_db.db(), applied here too even
# though the connection is now only ever held open for the short Phase-1
# DB-read burst.
_KEEPALIVE = dict(keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=5)

_JUNK_NAME_COMPILED = re.compile(
    r'\barxiv\b|\bssrn\b|\btechrxiv\b|\bauthorea\b|\bpreprints\b|'
    r'\bresearch\s+square\b|\bavailable\s+at\b|\bpreprint\s+arxiv\b|'
    r',\s*(19|20)\d{2}\s*$|,\s*0\s*$',
    re.IGNORECASE)

PREPRINT_PLATFORM_RE = re.compile(
    r'\barxiv\b|\bssrn\b|\btechrxiv\b|\bauthorea\b|\bpreprints\b|\bresearch\s+square\b',
    re.IGNORECASE)

CONFERENCE_WORD_RE = re.compile(
    r'\b(conference|symposium|workshop|proceedings|congress)\b', re.IGNORECASE)
CONFERENCE_NOISE_RE = re.compile(
    r'\b\d{1,3}(st|nd|rd|th)\b|\b(19|20)\d{2}\b|\bproceedings\s+of\s+(the\s+)?\b|\bthe\b',
    re.IGNORECASE)

REQUEST_DELAY_SECONDS = 1.0


def is_junk_name(name):
    return bool(name) and bool(_JUNK_NAME_COMPILED.search(name))


def is_preprint_platform_name(name):
    return bool(name) and bool(PREPRINT_PLATFORM_RE.search(name))


def normalize_issn(issn):
    if not issn:
        return None
    n = re.sub(r'(?i)^issn[\s-]*', '', str(issn).strip())
    n = ''.join(c for c in n.upper() if c.isalnum())
    return n if len(n) == 8 else None


def is_conference_like(name, resolved_type=None):
    if resolved_type and 'conference' in str(resolved_type).lower():
        return True
    return bool(name) and bool(CONFERENCE_WORD_RE.search(name))


def conference_key(name):
    if not name:
        return None
    stripped = CONFERENCE_NOISE_RE.sub(' ', name)
    return normalize_journal_name(stripped) or None


def conference_variant_match(current_name, resolved_name, resolved_type):
    """True if both names look like conference proceedings AND their
    noise-stripped (ordinals/years/"proceedings of the") normalized names
    share most of their tokens -- the same series under a different exact
    title/edition."""
    if not (is_conference_like(current_name) and is_conference_like(resolved_name, resolved_type)):
        return False
    key_a, key_b = conference_key(current_name), conference_key(resolved_name)
    if not key_a or not key_b:
        return False
    tokens_a, tokens_b = set(key_a.split()), set(key_b.split())
    if not tokens_a or not tokens_b:
        return False
    overlap = len(tokens_a & tokens_b) / min(len(tokens_a), len(tokens_b))
    return overlap >= 0.6


def classify_paper(current_journal_id, current_name, current_issns, resolved_issns,
                    resolved_name, resolved_type, method, row_is_junk, row_is_consistent):
    """Pure (no I/O) per-paper verdict. row_is_junk/row_is_consistent are
    precomputed per-JournalID (see row_consistency()) -- every paper on a
    junk-named row gets RENAME_IN_PLACE or MIXED_ROW regardless of its own
    ISSN, since the row-level naming problem is what matters there."""
    if method == 'unresolved':
        return 'UNRESOLVED'
    if current_journal_id is None:
        return 'NO_LINK'
    if row_is_junk:
        return 'RENAME_IN_PLACE' if row_is_consistent else 'MIXED_ROW'
    if current_issns & resolved_issns:
        return 'OK'
    if not current_issns and not resolved_issns and current_name and resolved_name:
        if normalize_journal_name(current_name) == normalize_journal_name(resolved_name):
            return 'OK'
    if conference_variant_match(current_name, resolved_name, resolved_type):
        return 'CONFERENCE_VARIANT'
    return 'TRUE_MISLINK'


def row_consistency(resolved_keys):
    """resolved_keys: the per-paper key (see paper_key()) for every
    RESOLVED paper (method != 'unresolved') under one junk-named Journals
    row. Returns (is_consistent, dominant_key). Never called with an empty
    list from classify_and_write() (a row with zero resolved papers never
    reaches the RENAME_IN_PLACE/MIXED_ROW branch -- every paper on it
    would itself be UNRESOLVED)."""
    if not resolved_keys:
        return True, None
    counts = Counter(resolved_keys)
    dominant_key, _ = counts.most_common(1)[0]
    return len(counts) <= 1, dominant_key


def classify_ranking_suspect(journal_name, ranking_issn_norm, ranking_name_norm,
                              journal_own_issn_norm, majority_issn_norm, majority_name_norm):
    """Pure (no I/O). Reasons a JournalRankings row is suspect: the
    Journals row is named for a preprint platform (a preprint server
    should never carry a journal quartile), or the ranking's own identity
    (Issn, falling back to the Journals row's own ISSN, falling back to
    NormalizedName when no ISSN exists on either side) disagrees with the
    MAJORITY resolved venue of the row's linked, resolvable papers."""
    reasons = []
    if is_preprint_platform_name(journal_name):
        reasons.append('preprint_server_name')
    compare_issn = ranking_issn_norm or journal_own_issn_norm
    if compare_issn and majority_issn_norm:
        if compare_issn != majority_issn_norm:
            reasons.append('issn_mismatch')
    elif not compare_issn and ranking_name_norm and majority_name_norm:
        if ranking_name_norm != majority_name_norm:
            reasons.append('name_mismatch')
    return reasons


def build_issn_index(journals_by_id):
    """{normalized_issn: [{'JournalID', 'JournalName'}, ...]} over EVERY
    Journals row (junk or clean) -- a relink target may land on a
    junk-named row too, as long as that row is the one actually holding
    the rankings."""
    idx = {}
    for jid, j in journals_by_id.items():
        for col in ('ISSN_Print', 'ISSN_Online'):
            n = normalize_issn(j.get(col))
            if n:
                idx.setdefault(n, []).append({'JournalID': jid, 'JournalName': j.get('JournalName')})
    return idx


def find_target_journal(resolved_issns_normalized, issn_index, ranked_journal_ids):
    """The existing Journals row (junk or clean) for the same ISSN-L that
    actually holds JournalRankings; else any existing row with that ISSN;
    else None (propose NEW/unranked)."""
    candidates, seen = [], set()
    for n in resolved_issns_normalized:
        for c in issn_index.get(n, []):
            if c['JournalID'] not in seen:
                seen.add(c['JournalID'])
                candidates.append(c)
    if not candidates:
        return None
    ranked = [c for c in candidates if c['JournalID'] in ranked_journal_ids]
    pool = sorted(ranked or candidates, key=lambda c: c['JournalID'])
    return pool[0]


def paper_key(resolved):
    """Grouping key for one paper's resolution: normalized ISSN-L/ISSN
    when available, else normalized resolved venue name (conference papers
    often have no ISSN at all). None if unresolved or nothing usable."""
    if resolved['method'] == 'unresolved':
        return None
    n = normalize_issn(resolved['issn_l']) if resolved['issn_l'] else None
    if not n:
        for cand in resolved['issns']:
            n = normalize_issn(cand)
            if n:
                break
    if n:
        return n
    return normalize_journal_name(resolved['display_name']) if resolved['display_name'] else None


def build_quartile_index(all_rankings):
    """{JournalID: quartile} for EVERY journal, computed once in memory
    from the already-fetched all_rankings list -- replaces the old
    fetch_quartile(conn, journal_id) query-per-JournalID (the exact call
    that crashed on a dead connection after the network phase). Reproduces
    that query's ordering (latest RankingYear, NULLs last, Source
    ascending as the tie-break) in Python instead of SQL."""
    by_journal = {}
    for r in all_rankings:
        jid = r['JournalID']
        if jid is not None:
            by_journal.setdefault(jid, []).append(r)
    index = {}
    for jid, rows in by_journal.items():
        best = sorted(rows, key=lambda r: (
            r['RankingYear'] is None,
            -(r['RankingYear'] or 0),
            r['Source'] or '',
        ))[0]
        index[jid] = best['Quartile'] or 'unranked'
    return index


def quartile_of(quartile_index, journal_id):
    if journal_id is None:
        return 'unranked'
    return quartile_index.get(journal_id, 'unranked')


# ---------------------------------------------------------------------------
# DB reads -- ALL called from load_db_snapshot(), nowhere else, so the
# connection never needs to stay open past Phase 1.
# ---------------------------------------------------------------------------

def fetch_audit_candidates(conn):
    sql = '''
        SELECT
            rp."PaperID", rp."DOI", rp."Title", rp."AffiliationVerified",
            rp."JournalID", j."JournalName", j."ISSN_Print", j."ISSN_Online"
        FROM "ResearchPaper" rp
        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        WHERE rp."ExcludedReason" IS NULL
          AND rp."DOI" IS NOT NULL AND TRIM(rp."DOI") <> ''
        ORDER BY rp."PaperID"
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        return cur.fetchall()


def count_no_doi_papers(conn):
    with conn.cursor() as cur:
        cur.execute('''
            SELECT COUNT(*) FROM "ResearchPaper"
            WHERE "ExcludedReason" IS NULL AND ("DOI" IS NULL OR TRIM("DOI") = '')
        ''')
        return cur.fetchone()[0]


def fetch_all_journals(conn):
    sql = 'SELECT "JournalID", "JournalName", "ISSN_Print", "ISSN_Online" FROM "Journals"'
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        return {row['JournalID']: row for row in cur.fetchall()}


def fetch_ranked_journal_ids(conn):
    with conn.cursor() as cur:
        cur.execute('SELECT DISTINCT "JournalID" FROM "JournalRankings" WHERE "JournalID" IS NOT NULL')
        return {row[0] for row in cur.fetchall()}


def fetch_all_rankings(conn):
    sql = '''
        SELECT "RankingID", "JournalID", "RankingYear", "Source", "Quartile",
               "Issn", "Category", "NormalizedName"
        FROM "JournalRankings"
        ORDER BY "JournalID", "RankingYear" DESC
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        return cur.fetchall()


def fetch_department_for_paper_ids(conn, paper_ids):
    if not paper_ids:
        return []
    sql = '''
        SELECT rp."PaperID",
               d."DepartmentID" AS department_id, d."DepartmentName" AS department_name
        FROM "Works_In" w
        JOIN "Authors" a ON a."UserID" = w."UserID"
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        JOIN "Department" d ON d."DepartmentID" = department_for_paper(w."DepartmentID", rp."PubYear")
        WHERE w."IsCurrentPosition" = true AND rp."PaperID" = ANY(%s)
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (list(paper_ids),))
        return cur.fetchall()


def load_db_snapshot(conn):
    """Every DB read this script needs, in ONE place, called exactly
    once. The caller MUST close `conn` right after this returns and never
    pass it (or any other connection) into resolve_all_dois() or
    classify_and_write() -- neither function takes a connection parameter
    at all, which is what makes "no DB access after the network phase" a
    structural guarantee rather than a convention to remember. Department
    rows are fetched for EVERY audit candidate here (not just the ones
    that turn out "affected" -- that can only be known after resolving
    every DOI, which is the whole point of moving this up front)."""
    no_doi_count = count_no_doi_papers(conn)
    papers = fetch_audit_candidates(conn)
    journals_by_id = fetch_all_journals(conn)
    ranked_journal_ids = fetch_ranked_journal_ids(conn)
    all_rankings = fetch_all_rankings(conn)
    dept_rows = fetch_department_for_paper_ids(conn, [p['PaperID'] for p in papers])
    return {
        'no_doi_count': no_doi_count,
        'papers': papers,
        'journals_by_id': journals_by_id,
        'issn_index': build_issn_index(journals_by_id),
        'ranked_journal_ids': ranked_journal_ids,
        'all_rankings': all_rankings,
        'quartile_index': build_quartile_index(all_rankings),
        'dept_rows': dept_rows,
    }


# ---------------------------------------------------------------------------
# OpenAlex / Crossref resolution + disk cache -- NO DB access anywhere below.
# ---------------------------------------------------------------------------

def openalex_mailto_param():
    email = os.environ.get('LITRIX_CONTACT_EMAIL')
    return f'?mailto={urllib.parse.quote(email)}' if email else ''


def fetch_openalex_source(doi):
    if not doi:
        return None
    try:
        safe_doi = urllib.parse.quote(doi, safe='/:')
        resp = requests.get(
            f'https://api.openalex.org/works/doi:{safe_doi}{openalex_mailto_param()}',
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        data = resp.json() or {}
    except Exception:
        return None
    source = (data.get('primary_location') or {}).get('source')
    if not source:
        return None
    return {
        'display_name': source.get('display_name'),
        'issn_l': source.get('issn_l'),
        'issn': source.get('issn') or [],
        'type': source.get('type'),
    }


def fetch_crossref_venue(doi):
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
    return (containers[0] if containers else None), (item.get('ISSN') or [])


def resolve_venue(doi):
    """(display_name, issn_l, all_issns, source_type, method). Uses
    OpenAlex whenever it returned ANY usable source (a display name OR an
    ISSN) -- many legitimate conference proceedings have no ISSN at all in
    OpenAlex, and discarding a correctly-identified conference source just
    because it lacks an ISSN would have broken CONFERENCE_VARIANT
    detection. Crossref is a fallback only when OpenAlex gave nothing."""
    oa = fetch_openalex_source(doi)
    if oa and (oa['display_name'] or oa['issn_l'] or oa['issn']):
        return oa['display_name'], oa['issn_l'], oa['issn'], oa['type'], 'openalex'
    container_title, issns = fetch_crossref_venue(doi)
    if container_title or issns:
        return container_title, None, issns, None, 'crossref-fallback'
    return None, None, [], None, 'unresolved'


def resolution_cache_path(doi, cache_dir=CACHE_DIR):
    """Filesystem-safe, round-trippable cache filename for `doi` -- quote()
    escapes '/' and every other character a Windows/POSIX filename can't
    hold, so collisions only happen for DOIs that were already identical."""
    return os.path.join(cache_dir, f'{urllib.parse.quote(doi, safe="")}.json')


def load_cached_resolution(doi, cache_dir=CACHE_DIR):
    path = resolution_cache_path(doi, cache_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def save_cached_resolution(doi, resolved, cache_dir=CACHE_DIR):
    """Atomic write (temp file + os.replace) so a crash mid-write can
    never leave a corrupt, half-written cache entry behind."""
    os.makedirs(cache_dir, exist_ok=True)
    path = resolution_cache_path(doi, cache_dir)
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(resolved, f, ensure_ascii=False)
    os.replace(tmp_path, path)


def resolve_all_dois(papers, refresh=False, cache_dir=CACHE_DIR):
    """The entire network phase. Deliberately takes NO connection
    parameter -- see load_db_snapshot()'s docstring. Reuses a cached
    resolution (including a cached 'unresolved' result) unless `refresh`
    is set; always writes back a fresh cache entry after a real fetch."""
    resolved = {}
    total = len(papers)
    for i, p in enumerate(papers, 1):
        doi = p['DOI']
        cached = None if refresh else load_cached_resolution(doi, cache_dir)
        if cached is not None:
            print(f'[{i}/{total}] PaperID {p["PaperID"]}: cached')
            resolved[p['PaperID']] = cached
            continue
        print(f'[{i}/{total}] PaperID {p["PaperID"]}: resolving DOI {doi}...')
        display_name, issn_l, issns, source_type, method = resolve_venue(doi)
        time.sleep(REQUEST_DELAY_SECONDS)
        r = {
            'display_name': display_name, 'issn_l': issn_l, 'issns': issns,
            'type': source_type, 'method': method,
        }
        resolved[p['PaperID']] = r
        save_cached_resolution(doi, r, cache_dir)
    return resolved


# ---------------------------------------------------------------------------
# Classification + output -- Phase 3. NO DB, NO network, anywhere below.
# ---------------------------------------------------------------------------

def quartile_breakdown(rows, key):
    out = {'Q1': 0, 'Q2': 0, 'Q3': 0, 'Q4': 0, 'unranked': 0, 'other': 0}
    for r in rows:
        v = r[key]
        out[v if v in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked') else 'other'] += 1
    return out


def classify_and_write(snapshot, resolved, output_dir=OUTPUT_DIR):
    """Pure given `snapshot` (from load_db_snapshot()) and `resolved`
    (from resolve_all_dois()) -- no DB, no network. Writes all 5 output
    files under `output_dir`; per_paper.csv is written incrementally (one
    row + flush() at a time) so a crash partway through this phase still
    leaves every row computed so far on disk. Returns the summary dict
    (also written to summary.json)."""
    papers = snapshot['papers']
    journals_by_id = snapshot['journals_by_id']
    issn_index = snapshot['issn_index']
    ranked_journal_ids = snapshot['ranked_journal_ids']
    all_rankings = snapshot['all_rankings']
    quartile_index = snapshot['quartile_index']
    dept_rows = snapshot['dept_rows']
    no_doi_count = snapshot['no_doi_count']

    os.makedirs(output_dir, exist_ok=True)

    # ---- per-JournalID row-level grouping (junk-row consistency + majority venue) ----
    by_journal = {}
    for p in papers:
        if p['JournalID'] is not None:
            by_journal.setdefault(p['JournalID'], []).append(p)

    row_consistency_by_jid = {}      # jid -> (is_consistent, dominant_key)
    row_majority_issn_by_jid = {}    # jid -> normalized ISSN or None
    row_majority_name_by_jid = {}    # jid -> normalized name or None
    for jid, plist in by_journal.items():
        keys, issn_keys, name_keys = [], [], []
        for p in plist:
            r = resolved[p['PaperID']]
            k = paper_key(r)
            if k:
                keys.append(k)
            if r['method'] == 'unresolved':
                continue
            n = normalize_issn(r['issn_l']) if r['issn_l'] else None
            if not n:
                for cand in r['issns']:
                    n = normalize_issn(cand)
                    if n:
                        break
            if n:
                issn_keys.append(n)
            if r['display_name']:
                nm = normalize_journal_name(r['display_name'])
                if nm:
                    name_keys.append(nm)
        row_consistency_by_jid[jid] = row_consistency(keys)
        row_majority_issn_by_jid[jid] = Counter(issn_keys).most_common(1)[0][0] if issn_keys else None
        row_majority_name_by_jid[jid] = Counter(name_keys).most_common(1)[0][0] if name_keys else None

    # ---- rename_proposals.csv / mixed_row_splits.csv ----
    rename_proposals, mixed_row_splits = [], []
    for jid, plist in by_journal.items():
        jname = journals_by_id.get(jid, {}).get('JournalName')
        if not is_junk_name(jname):
            continue
        is_consistent, dominant = row_consistency_by_jid[jid]
        if is_consistent:
            if dominant is None:
                continue
            for p in plist:
                r = resolved[p['PaperID']]
                if paper_key(r) == dominant:
                    rename_proposals.append({
                        'JournalID': jid, 'CurrentName': jname or '',
                        'ProposedName': r['display_name'] or '',
                        'ProposedIssnL': r['issn_l'] or '',
                        'LinkedPaperCount': len(plist),
                    })
                    break
        else:
            groups = {}
            for p in plist:
                r = resolved[p['PaperID']]
                k = paper_key(r)
                if not k:
                    continue
                groups.setdefault(k, {'paper_ids': [], 'name': r['display_name']})
                groups[k]['paper_ids'].append(p['PaperID'])
            for k, g in groups.items():
                mixed_row_splits.append({
                    'JournalID': jid, 'JournalName': jname or '', 'GroupKey': k,
                    'ResolvedVenueName': g['name'] or '', 'PaperCount': len(g['paper_ids']),
                    'SamplePaperIDs': '; '.join(str(x) for x in g['paper_ids'][:10]),
                })

    # ---- rankings_suspect.csv ----
    rankings_suspect, suspect_journal_ids = [], set()
    for r in all_rankings:
        jid = r['JournalID']
        jinfo = journals_by_id.get(jid, {})
        jname = jinfo.get('JournalName')
        journal_own_issn = normalize_issn(jinfo.get('ISSN_Print')) or normalize_issn(jinfo.get('ISSN_Online'))
        ranking_issn = normalize_issn(r['Issn'])
        ranking_name = normalize_journal_name(r['NormalizedName']) if r['NormalizedName'] else None
        reasons = classify_ranking_suspect(
            jname, ranking_issn, ranking_name, journal_own_issn,
            row_majority_issn_by_jid.get(jid), row_majority_name_by_jid.get(jid))
        if reasons:
            suspect_journal_ids.add(jid)
            rankings_suspect.append({
                'RankingID': r['RankingID'], 'JournalID': jid or '', 'JournalName': jname or '',
                'RankingYear': r['RankingYear'], 'Source': r['Source'], 'Quartile': r['Quartile'],
                'RankingIssn': r['Issn'] or '',
                'JournalOwnIssn': jinfo.get('ISSN_Print') or jinfo.get('ISSN_Online') or '',
                'MajorityResolvedIssn': row_majority_issn_by_jid.get(jid) or '',
                'MajorityResolvedName': row_majority_name_by_jid.get(jid) or '',
                'Reason': '+'.join(reasons),
            })

    # ---- per-paper verdict + quartile impact, written incrementally ----
    fieldnames = ['PaperID', 'DOI', 'Title', 'CurrentJournalID', 'CurrentJournalName',
                  'ResolvedVenueName', 'ResolvedIssnL', 'ResolvedIssns', 'ResolutionMethod',
                  'Verdict', 'AffiliationVerified', 'CurrentQuartile',
                  'ProposedTargetJournalID', 'ProposedTargetJournalName', 'ProposedQuartile',
                  'QuartileChangeReason']
    per_paper, verdict_counts = [], {}
    per_paper_path = os.path.join(output_dir, 'per_paper.csv')
    with open(per_paper_path, 'w', newline='', encoding='utf-8') as per_paper_f:
        writer = csv.DictWriter(per_paper_f, fieldnames=fieldnames)
        writer.writeheader()
        per_paper_f.flush()

        for p in papers:
            r = resolved[p['PaperID']]
            jid, jname = p['JournalID'], p['JournalName']

            current_issns = {normalize_issn(p['ISSN_Print']), normalize_issn(p['ISSN_Online'])}
            current_issns.discard(None)
            resolved_issns = {normalize_issn(r['issn_l'])} if r['issn_l'] else set()
            resolved_issns.update(normalize_issn(x) for x in r['issns'])
            resolved_issns.discard(None)

            row_is_junk = jid is not None and is_junk_name(jname)
            row_is_consistent, dominant_key = (
                row_consistency_by_jid.get(jid, (True, None)) if jid is not None else (True, None))

            verdict = classify_paper(
                current_journal_id=jid, current_name=jname, current_issns=current_issns,
                resolved_issns=resolved_issns, resolved_name=r['display_name'], resolved_type=r['type'],
                method=r['method'], row_is_junk=row_is_junk, row_is_consistent=row_is_consistent,
            )
            verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1

            current_q = quartile_of(quartile_index, jid)
            reason, target = None, None
            this_key = paper_key(r)
            if verdict in ('NO_LINK', 'TRUE_MISLINK'):
                reason = verdict
                target = find_target_journal(resolved_issns, issn_index, ranked_journal_ids)
            elif verdict == 'MIXED_ROW' and this_key != dominant_key:
                reason = 'TRUE_MISLINK'
                target = find_target_journal(resolved_issns, issn_index, ranked_journal_ids)
            elif jid is not None and jid in suspect_journal_ids:
                reason = 'RANKING_SUSPECT'
                target = find_target_journal(resolved_issns, issn_index, ranked_journal_ids)

            proposed_q = (quartile_of(quartile_index, target['JournalID']) if target else 'unranked') if reason else current_q

            row = {
                'PaperID': p['PaperID'], 'DOI': p['DOI'], 'Title': p['Title'],
                'CurrentJournalID': jid or '', 'CurrentJournalName': jname or '',
                'ResolvedVenueName': r['display_name'] or '', 'ResolvedIssnL': r['issn_l'] or '',
                'ResolvedIssns': '; '.join(r['issns']), 'ResolutionMethod': r['method'],
                'Verdict': verdict,
                'AffiliationVerified': p['AffiliationVerified'],
                'CurrentQuartile': current_q,
                'ProposedTargetJournalID': target['JournalID'] if target else '',
                'ProposedTargetJournalName': (target['JournalName'] or '') if target else '',
                'ProposedQuartile': proposed_q,
                'QuartileChangeReason': reason or '',
            }
            per_paper.append(row)
            writer.writerow(row)
            per_paper_f.flush()

    with open(os.path.join(output_dir, 'rename_proposals.csv'), 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['JournalID', 'CurrentName', 'ProposedName', 'ProposedIssnL', 'LinkedPaperCount'])
        w.writeheader()
        w.writerows(rename_proposals)

    with open(os.path.join(output_dir, 'mixed_row_splits.csv'), 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['JournalID', 'JournalName', 'GroupKey', 'ResolvedVenueName', 'PaperCount', 'SamplePaperIDs'])
        w.writeheader()
        w.writerows(mixed_row_splits)

    with open(os.path.join(output_dir, 'rankings_suspect.csv'), 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['RankingID', 'JournalID', 'JournalName', 'RankingYear', 'Source',
                                          'Quartile', 'RankingIssn', 'JournalOwnIssn', 'MajorityResolvedIssn',
                                          'MajorityResolvedName', 'Reason'])
        w.writeheader()
        w.writerows(rankings_suspect)

    # ---- quartile impact (AffiliationVerified=TRUE set) + quartile_changes.csv ----
    counted_rows = [r for r in per_paper if r['AffiliationVerified']]
    affected_rows = [r for r in counted_rows if r['CurrentQuartile'] != r['ProposedQuartile']]
    impact_by_paper = {r['PaperID']: r for r in affected_rows}
    by_department = {}
    for dr in dept_rows:
        imp = impact_by_paper.get(dr['PaperID'])
        if not imp:
            continue
        bucket = by_department.setdefault(dr['department_name'], {
            'before': {'Q1': 0, 'Q2': 0, 'Q3': 0, 'Q4': 0, 'unranked': 0, 'other': 0},
            'after': {'Q1': 0, 'Q2': 0, 'Q3': 0, 'Q4': 0, 'unranked': 0, 'other': 0},
        })
        bv = imp['CurrentQuartile'] if imp['CurrentQuartile'] in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked') else 'other'
        av = imp['ProposedQuartile'] if imp['ProposedQuartile'] in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked') else 'other'
        bucket['before'][bv] += 1
        bucket['after'][av] += 1

    reason_counts = {}
    for r in affected_rows:
        reason_counts[r['QuartileChangeReason']] = reason_counts.get(r['QuartileChangeReason'], 0) + 1

    with open(os.path.join(output_dir, 'quartile_changes.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames2 = ['PaperID', 'DOI', 'Title', 'CurrentJournalID', 'CurrentJournalName',
                       'CurrentQuartile', 'ProposedTargetJournalID', 'ProposedTargetJournalName',
                       'ProposedQuartile', 'QuartileChangeReason']
        w = csv.DictWriter(f, fieldnames=fieldnames2, extrasaction='ignore')
        w.writeheader()
        w.writerows(affected_rows)

    summary = {
        'papers_audited': len(papers),
        'papers_without_doi_counted_only': no_doi_count,
        'verdict_counts': verdict_counts,
        'rows_rename_in_place': len(rename_proposals),
        'rows_mixed': len({x['JournalID'] for x in mixed_row_splits}),
        'rankings_suspect_count': len(rankings_suspect),
        'quartile_impact': {
            'affiliation_verified_counted_set': {
                'papers_in_set': len(counted_rows),
                'papers_with_quartile_change': len(affected_rows),
                'before': quartile_breakdown(counted_rows, 'CurrentQuartile'),
                'after': quartile_breakdown(counted_rows, 'ProposedQuartile'),
                'change_reason_counts': reason_counts,
                'by_department': by_department,
            },
        },
    }
    with open(os.path.join(output_dir, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'\nper_paper.csv: {len(per_paper)} rows')
    print(f'rename_proposals.csv: {len(rename_proposals)} rows')
    print(f'mixed_row_splits.csv: {len(mixed_row_splits)} rows')
    print(f'rankings_suspect.csv: {len(rankings_suspect)} rows')
    print(f'quartile_changes.csv: {len(affected_rows)} rows')
    print(f'summary.json: {json.dumps(summary, indent=2, ensure_ascii=False, default=str)}')
    print(f'\nAll written under {output_dir}/')
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--refresh', action='store_true',
                         help='Ignore the on-disk OpenAlex/Crossref cache and re-fetch every DOI.')
    args = parser.parse_args()

    _load_dotenv_once()
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('ERROR: DATABASE_URL must be set (read-only; never falls back to Django settings).')
        sys.exit(1)
    guard_host(resolve_host(database_url))

    try:
        conn = psycopg2.connect(dsn=database_url, connect_timeout=15, **_KEEPALIVE)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    # ---- Phase 1: every DB read, then close the connection for good ----
    snapshot = load_db_snapshot(conn)
    conn.close()
    print(f'DB connection closed. Papers to audit (DOI present, not excluded): '
          f'{len(snapshot["papers"])}  |  no-DOI (counted only): {snapshot["no_doi_count"]}')
    print('Network phase starting -- no DB access from here until the run finishes.')

    # ---- Phase 2: network resolution (cached, no DB) ----
    resolved = resolve_all_dois(snapshot['papers'], refresh=args.refresh)

    # ---- Phase 3: pure classification + incremental output (no DB, no network) ----
    classify_and_write(snapshot, resolved)


if __name__ == '__main__':
    main()
