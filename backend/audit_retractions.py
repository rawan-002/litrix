"""Read-only retraction audit (2026-12-14). NO writes anywhere.

The official set (AffiliationVerified=TRUE AND ExcludedReason IS NULL)
includes retracted articles and their retraction notices as separate,
still-counted rows -- known examples: PaperID 4752 ("RETRACTED ARTICLE:
Toward support-vector...") and 6072 ("RETRACTED ARTICLE: Fake opinion
detection...") are the retracted ORIGINALS; 4781 and 6050 ("Retraction
Note: ...") are the NOTICES; 7855 (10.1155/2022/3941049, no retraction
text in its own title at all) is retracted per Crossref's own relation
metadata, with 5769 (10.1155/2023/9896070, "Retracted: Facial Features
Detection...") as its notice.

Two independent kinds of evidence are checked for every non-excluded
paper (ExcludedReason IS NULL, ANY AffiliationVerified value -- the task
asks for "every non-excluded paper with a DOI" for the Crossref leg,
a broader population than the official set; the official-set IMPACT in
summary.json is still restricted to AffiliationVerified=TRUE):

  1. Crossref's own update-relation metadata (network, disk-cached --
     see CACHE_DIR), fetched for every row with a usable normalized DOI:
       - message["updated-by"]: present on the ORIGINAL article being
         retracted/withdrawn -- each entry names the notice's DOI, a
         `type` (retraction/withdrawal/expression_of_concern/partial_
         retraction/removal), and a `source` ('publisher' or
         'retraction-watch' -- the latter IS the "Retraction Watch data"
         the task asks to check for).
       - message["update-to"]: present on the NOTICE record itself,
         pointing back at the DOI it updates. Same `type`/`source` shape.
     Verified against the real 7855/5769 pair above (2026-12-14, live
     Crossref lookup) before writing this: 7855's "updated-by" lists
     5769's DOI with type "retraction", source "retraction-watch" AND
     "publisher"; 5769's "update-to" lists 7855's DOI, same shape.

  2. Title-prefix signals (regex, case-insensitive, anchored to the
     start -- never a bare mid-title mention):
       - "RETRACTED ARTICLE", "RETRACTED:" -> this row IS the retracted
         ORIGINAL. (2026-12-14 correction: "Retracted:" was originally
         classified as a notice-only signal based on the 5769 example
         below, but real production data (PaperID 7869, "RETRACTED:
         Enhancing security...", Elsevier) proved that wrong -- "RETRACTED:"
         is the publisher's own convention for marking the ORIGINAL
         article's title, same as "RETRACTED ARTICLE:". Per explicit
         decision: "RETRACTED:" as a title prefix maps to 'retracted'
         only, never 'retraction_notice'.)
       - "Retraction Note", "[retracted]", "Withdrawn" -> this row IS
         the notice.
     This signal exists because Crossref relation data is sometimes
     thin/missing (the 7855 case above has NO retraction text in its
     title at all -- title signals alone would miss it) while some
     papers' titles DO carry the signal even when Crossref's own
     metadata doesn't register the relation cleanly.

KNOWN TENSION, deliberately not silently resolved: PaperID 5769's own
title is "Retracted: Facial Features Detection..." -- under the corrected
rule above, the TITLE signal alone would call this 'retracted' (an
original), but Crossref's own relation data (its "update-to" entry,
confirmed live) says it IS the notice for 7855. Because classify_paper()
unions every signal's roles rather than picking one, 5769 ends up tagged
BOTH 'retracted' (from title) AND 'retraction_notice' (from Crossref) --
it appears in both retracted.csv and notices.csv, each row showing which
evidence produced which role, for a human to resolve. This is the
intended behavior when two trustworthy signals disagree, not a bug:
"RETRACTED:"/"Retracted:" genuinely means different things at different
publishers (Elsevier: the original; this Hindawi-style record: the
notice), and this audit does not try to decide between them from title
text alone -- the relation evidence is the tiebreaker a human should
trust when the two disagree.

A paper can carry EITHER role, or (as above) both if title and Crossref
evidence disagree -- reported as both, left for a human to resolve, not
silently picked one way.

Why didn't production's own NOT_RETRACTED_SQL (analytics/public_views.py)
already catch these? Two independent reasons, both real:
  (a) NOT_RETRACTED_SQL is a SQL-string constant that must be manually
      embedded into each query that wants it -- it is NOT a persisted
      ExcludedReason value. It protects only the ~10 query sites in
      public_views.py (the public, no-login dashboard) that reference
      it; it is absent from analytics/views.py's authenticated endpoints
      and from every standalone audit_*.py/apply_*.py script, including
      this repo's own official-set-counting scripts (audit_duplicate_
      papers.py, audit_venue_relink.py, effective_quartile_audit.py).
  (b) Even where it IS embedded, it is title-pattern-only, with no
      relation-metadata check -- it cannot catch a retracted article
      whose title was never re-scraped with retraction text (PaperID
      7855 above is exactly this shape). Only this audit's Crossref leg
      catches that.
  Minor, secondary gap also noted: NOT_RETRACTED_SQL's 'Withdrawn:%'
  pattern requires a literal trailing colon ("Withdrawn by the author..."
  with no colon would not match it), narrower than this audit's bare
  '^Withdrawn' prefix check.

Scoped to ONE TenantID (default 1, Al-Baha) throughout, same reasoning
as audit_duplicate_papers.py.

Outputs under reports/retraction_audit_2026-12-14/ (or --output-dir):
  retracted.csv  every row classified as a retracted original.
  notices.csv    every row classified as a retraction notice.
  summary.json   official-set impact: how many official papers are
                 retracted/notices, before/after totals, Q1-Q4/unranked
                 quartile breakdown (paper_quartile()) overall and per
                 department (department_for_paper()), proposed
                 ExcludedReason values ('retracted' / 'retraction_notice'
                 -- reusing the existing ExcludedReason convention, same
                 as every other reason string already in use).

Crossref responses are disk-cached (reports/retraction_audit_cache/, one
JSON file per normalized DOI, same resolution_cache_path()/load/save
convention audit_paper_venue_links.py already established) -- re-runs
don't re-hit the API; pass --refresh to force a fresh fetch.

Usage (run from backend/; prints the resolved target host first):
    python audit_retractions.py --tenant-id 1
    python audit_retractions.py --local   # against local DB_* Postgres
    python audit_retractions.py --refresh # ignore the Crossref cache
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.parse
from collections import defaultdict
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402
import requests  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import db, guard_host, require_explicit_local, resolve_host, setup_utf8_stdout  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402

setup_utf8_stdout()

OUTPUT_DIR = os.path.join('reports', 'retraction_audit_2026-12-14')
CACHE_DIR = os.path.join('reports', 'retraction_audit_cache')

QUARTILE_KEYS = ('Q1', 'Q2', 'Q3', 'Q4', 'unranked', 'other')

CROSSREF_REQUEST_TIMEOUT = 15
REQUEST_DELAY_SECONDS = 1.0

# Crossref's own CrossMark update-type vocabulary that counts as a
# retraction-shaped event for this audit (the task names "retraction /
# withdrawal / expression_of_concern" explicitly; partial_retraction and
# removal are the same vocabulary's closest neighbors and are included
# defensively -- a partial retraction or an outright removal is still
# evidence this paper should not count at face value).
RETRACTION_RELATION_TYPES = {
    'retraction', 'withdrawal', 'expression_of_concern',
    'partial_retraction', 'removal',
}

# "RETRACTED ARTICLE" and "RETRACTED:"/"Retracted:" both mark the row as
# the retracted ORIGINAL (2026-12-14 correction, real example PaperID
# 7869 -- see module docstring's "KNOWN TENSION" note for why a title
# that says "Retracted:" can still ALSO pick up 'retraction_notice' from
# Crossref relation evidence, when the two signals genuinely disagree).
_RETRACTED_ORIGINAL_TITLE_RE = re.compile(r'^\s*retracted\s*(?:article\b|:)', re.IGNORECASE)
_RETRACTION_NOTICE_TITLE_RE = re.compile(
    r'^\s*(?:retraction\s+note|\[\s*retracted\s*\]|withdrawn\b)',
    re.IGNORECASE,
)


def crossref_user_agent():
    """Polite User-Agent with a mailto token, read from the environment
    at call time -- never a hardcoded email, same convention as every
    other Crossref-calling script in this repo (e.g. apply_paper_
    relink.py's own crossref_user_agent())."""
    contact_email = os.environ.get('LITRIX_CONTACT_EMAIL')
    if contact_email:
        return f'Litrix-AuditRetractions/1.0 (mailto:{contact_email})'
    return 'Litrix-AuditRetractions/1.0'


# ---------------------------------------------------------------------------
# Pure helpers -- no I/O.
# ---------------------------------------------------------------------------

def quartile_bucket(q):
    if q is None:
        return 'unranked'
    return q if q in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked') else 'other'


def empty_quartile_breakdown():
    return {k: 0 for k in QUARTILE_KEYS}


def title_signal_roles(title):
    """Set of roles (subset of {'retracted', 'retraction_notice'}) plus
    evidence strings, from title-prefix signals alone."""
    roles = set()
    evidence = []
    t = (title or '').strip()
    m0 = _RETRACTED_ORIGINAL_TITLE_RE.match(t)
    if m0:
        roles.add('retracted')
        evidence.append(f"title_pattern:{m0.group(0).strip()!r}")
    m = _RETRACTION_NOTICE_TITLE_RE.match(t)
    if m:
        roles.add('retraction_notice')
        evidence.append(f"title_pattern:{m.group(0).strip()!r}")
    return roles, evidence


def relation_roles(relations):
    """Set of roles plus evidence strings from one paper's Crossref
    relation dict ({'updated_by': [...], 'update_to': [...]}, each entry
    {'doi', 'type', 'source'}) -- already filtered to RETRACTION_
    RELATION_TYPES by fetch_crossref_relations(). None/empty-safe."""
    roles = set()
    evidence = []
    if not relations:
        return roles, evidence
    updated_by = relations.get('updated_by') or []
    if updated_by:
        roles.add('retracted')
        sources = sorted({r['source'] for r in updated_by if r.get('source')})
        types = sorted({r['type'] for r in updated_by})
        evidence.append(f'crossref_updated_by:{"/".join(types)} (source={"/".join(sources) or "unknown"})')
    update_to = relations.get('update_to') or []
    if update_to:
        roles.add('retraction_notice')
        sources = sorted({r['source'] for r in update_to if r.get('source')})
        types = sorted({r['type'] for r in update_to})
        evidence.append(f'crossref_update_to:{"/".join(types)} (source={"/".join(sources) or "unknown"})')
    return roles, evidence


def classify_paper(paper, relations):
    """(roles, evidence) for one paper -- the union of title-signal and
    Crossref-relation evidence. roles is a subset of {'retracted',
    'retraction_notice'}; a paper can legitimately carry both (title and
    Crossref evidence disagreeing, or reporting different sides of a
    multi-notice chain) -- reported as both, never silently resolved."""
    title_roles, title_evidence = title_signal_roles(paper['title'])
    rel_roles, rel_evidence = relation_roles(relations)
    return title_roles | rel_roles, title_evidence + rel_evidence


# ---------------------------------------------------------------------------
# Network I/O -- Crossref, disk-cached. NO DB anywhere below.
# ---------------------------------------------------------------------------

def fetch_crossref_relations(doi):
    """{'updated_by': [...], 'update_to': [...]} for one normalized DOI,
    each list filtered to RETRACTION_RELATION_TYPES entries only, each
    entry {'doi', 'type', 'source'}. Returns {'updated_by': [], 'update_to': []}
    (never None) on any failure/absence -- a network error must never be
    mistaken for "confirmed not retracted"; callers should treat an empty
    result as "no Crossref evidence found", not "clean"."""
    empty = {'updated_by': [], 'update_to': []}
    try:
        resp = requests.get(
            f'https://api.crossref.org/works/{doi}',
            headers={'User-Agent': crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return empty
        message = (resp.json() or {}).get('message') or {}
    except Exception:
        return empty

    def _filter(entries):
        out = []
        for e in (entries or []):
            if (e.get('type') or '').lower() in RETRACTION_RELATION_TYPES:
                out.append({
                    'doi': e.get('DOI'),
                    'type': (e.get('type') or '').lower(),
                    'source': e.get('source'),
                })
        return out

    return {
        'updated_by': _filter(message.get('updated-by')),
        'update_to': _filter(message.get('update-to')),
    }


def resolution_cache_path(doi, cache_dir=CACHE_DIR):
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
    never leave a corrupt, half-written cache entry behind -- same
    convention audit_paper_venue_links.py already established."""
    os.makedirs(cache_dir, exist_ok=True)
    path = resolution_cache_path(doi, cache_dir)
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(resolved, f, ensure_ascii=False)
    os.replace(tmp_path, path)


def resolve_all_relations(papers, refresh=False, cache_dir=CACHE_DIR):
    """PaperID -> relations dict, for every paper with a usable
    normalized DOI. Reuses a cached result (including a cached "no
    evidence" result) unless `refresh` is set; always writes back a
    fresh cache entry after a real fetch. Deliberately takes no DB
    connection -- the whole network phase is separate from DB I/O."""
    resolved = {}
    with_doi = [p for p in papers.values() if p['norm_doi']]
    total = len(with_doi)
    for i, p in enumerate(with_doi, 1):
        doi = p['norm_doi']
        cached = None if refresh else load_cached_resolution(doi, cache_dir)
        if cached is not None:
            print(f'[{i}/{total}] PaperID {p["paper_id"]}: cached')
            resolved[p['paper_id']] = cached
            continue
        print(f'[{i}/{total}] PaperID {p["paper_id"]}: querying Crossref for {doi} ...')
        r = fetch_crossref_relations(doi)
        time.sleep(REQUEST_DELAY_SECONDS)
        resolved[p['paper_id']] = r
        save_cached_resolution(doi, r, cache_dir)
    return resolved


# ---------------------------------------------------------------------------
# DB I/O.
# ---------------------------------------------------------------------------

def fetch_scan_population(conn, tenant_id):
    """Every ExcludedReason IS NULL paper for one tenant -- ANY
    AffiliationVerified value (the task's "every non-excluded paper with
    a DOI" is broader than the official set; the official-set impact in
    summary.json is computed separately, filtered to AffiliationVerified
    =TRUE)."""
    sql = '''
        SELECT rp."PaperID", rp."Title", rp."DOI", rp."PubYear",
               rp."AffiliationVerified", rp."Source", rp."JournalID"
        FROM "ResearchPaper" rp
        WHERE rp."ExcludedReason" IS NULL
          AND rp."TenantID" = %s
        ORDER BY rp."PaperID"
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (tenant_id,))
        rows = cur.fetchall()

    papers = {}
    for r in rows:
        papers[r['PaperID']] = {
            'paper_id': r['PaperID'],
            'title': r['Title'],
            'doi': r['DOI'],
            'norm_doi': normalize_doi(r['DOI']),
            'pub_year': r['PubYear'],
            'affiliation_verified': r['AffiliationVerified'],
            'source': r['Source'],
            'journal_id': r['JournalID'],
            'quartile': None,
        }
    return papers


def fetch_paper_quartiles(conn, papers):
    pairs = sorted({(p['journal_id'], p['pub_year']) for p in papers.values()
                     if p['journal_id'] is not None and p['pub_year'] is not None})
    if not pairs:
        return
    jids = [p[0] for p in pairs]
    years = [p[1] for p in pairs]
    with conn.cursor() as cur:
        cur.execute(
            'SELECT jid, py, paper_quartile(jid, py) '
            'FROM unnest(%s::int[], %s::int[]) AS t(jid, py)',
            (jids, years),
        )
        lookup = {(jid, py): q for jid, py, q in cur.fetchall()}
    for p in papers.values():
        p['quartile'] = lookup.get((p['journal_id'], p['pub_year']))


def fetch_departments_by_paper(conn, tenant_id):
    """PaperID -> set of DepartmentIDs, same Works_In/Authors/
    department_for_paper() join analytics/stats.py's dept_papers CTE and
    audit_duplicate_papers.py's own fetch_departments_by_paper() use."""
    cur = conn.cursor()
    cur.execute(
        '''
        SELECT DISTINCT a."PaperID", department_for_paper(w."DepartmentID", rp."PubYear") AS department_id
        FROM "Works_In" w
        JOIN "Authors" a ON a."UserID" = w."UserID"
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        WHERE w."IsCurrentPosition" = TRUE
          AND rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
          AND rp."TenantID" = %s
        ''',
        (tenant_id,),
    )
    out = {}
    for paper_id, dept_id in cur.fetchall():
        if dept_id is not None:
            out.setdefault(paper_id, set()).add(dept_id)
    cur.close()
    return out


def fetch_department_names(conn):
    cur = conn.cursor()
    cur.execute('SELECT "DepartmentID", "DepartmentName" FROM "Department"')
    out = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()
    return out


# ---------------------------------------------------------------------------
# Summary / output. NO DB, NO network below.
# ---------------------------------------------------------------------------

def find_by_norm_doi(papers, norm_doi):
    """The PaperID (if any) among `papers` whose own normalized DOI
    matches -- used to resolve a Crossref-relation-named notice/original
    DOI back to one of OUR rows, when we happen to hold it too."""
    if not norm_doi:
        return None
    for p in papers.values():
        if p['norm_doi'] == norm_doi:
            return p['paper_id']
    return None


def compute_summary(papers, retracted_ids, notice_ids, departments_by_paper, department_names):
    """Official-set impact, restricted to AffiliationVerified=TRUE (the
    scan population itself is broader -- see fetch_scan_population())."""
    official_ids = {pid for pid, p in papers.items() if p['affiliation_verified']}
    excluded_ids = (retracted_ids | notice_ids) & official_ids

    def breakdown(paper_ids):
        out = empty_quartile_breakdown()
        for pid in paper_ids:
            out[quartile_bucket(papers[pid]['quartile'])] += 1
        return out

    surviving_ids = official_ids - excluded_ids

    by_department = {}
    dept_ids = set()
    for pid in official_ids:
        dept_ids |= departments_by_paper.get(pid, set())
    for dept_id in sorted(dept_ids):
        before_ids = {pid for pid in official_ids if dept_id in departments_by_paper.get(pid, set())}
        after_ids = before_ids - excluded_ids
        by_department[department_names.get(dept_id, f'Department #{dept_id}')] = {
            'before': breakdown(before_ids),
            'after': breakdown(after_ids),
        }

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'scan_population_total': len(papers),
        'official_set_total_before': len(official_ids),
        'retracted_in_official_set': len(retracted_ids & official_ids),
        'retraction_notices_in_official_set': len(notice_ids & official_ids),
        'official_set_total_after': len(surviving_ids),
        'quartile_before': breakdown(official_ids),
        'quartile_after': breakdown(surviving_ids),
        'by_department': by_department,
        'all_retracted_paper_ids': sorted(retracted_ids),
        'all_retraction_notice_paper_ids': sorted(notice_ids),
    }


def write_outputs(papers, retracted_ids, notice_ids, evidence_by_paper,
                   notice_doi_by_paper, original_doi_by_paper, summary, output_dir):
    os.makedirs(output_dir, exist_ok=True)

    def base_row(pid):
        p = papers[pid]
        return {
            'PaperID': p['paper_id'], 'DOI': p['doi'] or '', 'Title': p['title'],
            'PubYear': p['pub_year'], 'AffiliationVerified': p['affiliation_verified'],
            'Source': p['source'] or '', 'Quartile': p['quartile'] or 'unranked',
            'Evidence': '; '.join(evidence_by_paper.get(pid, [])),
        }

    retracted_rows = []
    for pid in sorted(retracted_ids):
        row = base_row(pid)
        notice_doi = notice_doi_by_paper.get(pid, '')
        row['NoticeDOI'] = notice_doi
        row['NoticePaperID'] = find_by_norm_doi(papers, normalize_doi(notice_doi)) or ''
        row['ProposedExcludedReason'] = 'retracted'
        retracted_rows.append(row)

    with open(os.path.join(output_dir, 'retracted.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = ['PaperID', 'DOI', 'Title', 'PubYear', 'AffiliationVerified',
                      'Source', 'Quartile', 'Evidence', 'NoticeDOI', 'NoticePaperID',
                      'ProposedExcludedReason']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(retracted_rows)

    notice_rows = []
    for pid in sorted(notice_ids):
        row = base_row(pid)
        original_doi = original_doi_by_paper.get(pid, '')
        row['OriginalDOI'] = original_doi
        row['OriginalPaperID'] = find_by_norm_doi(papers, normalize_doi(original_doi)) or ''
        row['ProposedExcludedReason'] = 'retraction_notice'
        notice_rows.append(row)

    with open(os.path.join(output_dir, 'notices.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = ['PaperID', 'DOI', 'Title', 'PubYear', 'AffiliationVerified',
                      'Source', 'Quartile', 'Evidence', 'OriginalDOI', 'OriginalPaperID',
                      'ProposedExcludedReason']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(notice_rows)

    with open(os.path.join(output_dir, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'retracted.csv: {len(retracted_rows)} rows')
    print(f'notices.csv: {len(notice_rows)} rows')
    print(f'summary.json: {json.dumps(summary, indent=2, ensure_ascii=False, default=str)}')
    print(f'\nAll written under {output_dir}/')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--tenant-id', type=int, default=1,
                     help='TenantID to audit (default: 1, Al-Baha University).')
    ap.add_argument('--output-dir', default=OUTPUT_DIR,
                     help=f'Where to write retracted.csv/notices.csv/summary.json (default: {OUTPUT_DIR}).')
    ap.add_argument('--cache-dir', default=CACHE_DIR,
                     help=f'Disk cache for Crossref responses (default: {CACHE_DIR}).')
    ap.add_argument('--refresh', action='store_true',
                     help='Ignore the Crossref cache and re-fetch every DOI.')
    ap.add_argument('--local', action='store_true',
                     help='Allow running against local DB_* Postgres when DATABASE_URL is empty.')
    args = ap.parse_args()

    require_explicit_local(args.local)

    database_url = os.environ.get('DATABASE_URL')
    if database_url:
        guard_host(resolve_host(database_url))

    try:
        conn = db() if not database_url else psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    try:
        print(f'Auditing TenantID={args.tenant_id} ...')
        papers = fetch_scan_population(conn, args.tenant_id)
        print(f'Scan population (ExcludedReason IS NULL): {len(papers)} papers')
        fetch_paper_quartiles(conn, papers)
        departments_by_paper = fetch_departments_by_paper(conn, args.tenant_id)
        department_names = fetch_department_names(conn)
    finally:
        conn.close()

    relations_by_paper = resolve_all_relations(papers, refresh=args.refresh, cache_dir=args.cache_dir)

    retracted_ids, notice_ids = set(), set()
    evidence_by_paper = {}
    notice_doi_by_paper, original_doi_by_paper = {}, {}
    for pid, p in papers.items():
        roles, evidence = classify_paper(p, relations_by_paper.get(pid))
        if not roles:
            continue
        evidence_by_paper[pid] = evidence
        rel = relations_by_paper.get(pid) or {}
        if 'retracted' in roles:
            retracted_ids.add(pid)
            if rel.get('updated_by'):
                notice_doi_by_paper[pid] = rel['updated_by'][0]['doi'] or ''
        if 'retraction_notice' in roles:
            notice_ids.add(pid)
            if rel.get('update_to'):
                original_doi_by_paper[pid] = rel['update_to'][0]['doi'] or ''

    print(f'Retracted originals found: {len(retracted_ids)}')
    print(f'Retraction notices found: {len(notice_ids)}')

    summary = compute_summary(papers, retracted_ids, notice_ids, departments_by_paper, department_names)
    write_outputs(papers, retracted_ids, notice_ids, evidence_by_paper,
                  notice_doi_by_paper, original_doi_by_paper,
                  summary, output_dir=args.output_dir)


if __name__ == '__main__':
    main()
