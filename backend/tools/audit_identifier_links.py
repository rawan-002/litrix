"""Read-only list of the member links that were created from an ORCID or an
OpenAlex author ID, with the evidence the paper itself gives for each one.

Those links came from OpenAlex author PROFILES, which mix people who share a
name. This tool judges every one of them with the rule in author_evidence.py
and lists the weak ones first.

NO DB WRITES. The session is read-only and is closed before any network
call. Nothing is unlinked and "AffiliationVerified" is never changed: the
lists are for a person to read.

Links checked: "Authors" rows of the tenant's members whose MappingCriteria is
one of CRITERIA, on papers that are not excluded. With --scholar, the links
that came from a Google Scholar profile (SCHOLAR_CRITERIA) are checked instead.

Author data is asked for fresh, one free lookup per paper from OpenAlex and,
when the paper has a DOI, one from Crossref. The lookup uses the DOI, or the
stored OpenAlex work ID when there is no DOI or OpenAlex does not know it. The
authors stored on the paper are used only when neither source has any
(Source = stored).

Answers are kept in reports/identifier_links_cache_v2/. The older caches merged
the printed and the profile ORCID, so they are neither read nor changed.
Nothing is reported until every answer is in. When a source reports its
request limit the tool stops, says so, and exits with code 2; run the same
command again later and it continues where it stopped. Delete the cache folder
to ask for everything again.

Output, in reports/identifier_links_<date>/ (a run with --user or --limit gets
its own folder, so it never replaces the full list; --scholar adds _scholar at
the end of the name):
    links.csv    one row per link. Official papers first; in each group weak
                 links to the paper's last member, other weak links, links
                 without data, then strong ones.
        Evidence     strong / weak / no_data
        Reason       see REASONS in author_linking.py
        LastMember   yes: this is the paper's only linked member, so an
                     official paper would leave the KPI and department totals
        NoMemberLeftIfWeakRemoved
                     yes: every linked member of the paper is weak
        ScholarImport  yes: a recorded Google Scholar import brought this
                     paper for this member. Blank means not recorded, not no.
        WosPrintedName / WosAddresses   from the stored Web of Science record
    members.csv  one row per member, most official weak links first. Many weak
                 links for one member usually mean the stored ORCID or
                 OpenAlex ID belongs to someone else.
    summary.json the counts

With --scholar, weak does not mean wrong: a member's earlier papers carry
another address, and a member without a stored ORCID or OpenAlex ID can never
be strong. links.csv then has the journal or venue (Venue), which shows a paper
from another field at a glance, and leaves out NoMemberLeftIfWeakRemoved.

Usage (run from backend/):
    python tools/audit_identifier_links.py --tenant-slug <slug>
        [--user <UserID>] [--limit <papers>] [--accept-missing] [--local] [--scholar]
OPENALEX_API_KEY and CONTACT_EMAIL (or LITRIX_CONTACT_EMAIL) are used when they
are set in the environment. --local is required whenever DATABASE_URL is empty
(litrix_db.require_explicit_local()). A non-local DATABASE_URL is refused
unless LITRIX_ALLOW_PROD=1 is set (litrix_db.guard_host()); this script never
sets that itself.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.parse
from collections import Counter
from datetime import date, datetime, timezone

import requests

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
from author_affiliation import (  # noqa: E402
    _read_cache, _rows, _work_id, _write_cache, ensure_albaha_detector, fetch_department_patterns, fetch_users,
)
from author_evidence import (  # noqa: E402
    EVIDENCE_VERSION, NO_DATA, STRONG, WEAK, assess, crossref_authors, member_orcid, merge_authors, openalex_authors,
)
from author_linking import REASONS, SCHOLAR  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from kpi_report import fetch_tenant_id  # noqa: E402

setup_utf8_stdout()

CACHE_DIR = os.path.join('reports', 'identifier_links_cache_v2')
CRITERIA = ['orcid_lookup', 'openalex_author_id', 'scopus_lookup', 'orcid_match', 'openalex_match']
SCHOLAR_CRITERIA = [SCHOLAR]
LINK_FIELDS = [
    'PaperID', 'Title', 'DOI', 'PubYear', 'Verdict', 'UserID', 'Member', 'Evidence', 'Reason', 'ReasonText',
    'LastMember', 'NoMemberLeftIfWeakRemoved', 'OtherMembers', 'PrintedName', 'PrintedAddress', 'AddressStatus',
    'PrintedORCID', 'MemberORCID', 'ProfileORCID', 'ProfileOpenAlexID', 'MemberOpenAlexID', 'MatchedHints',
    'Source', 'ScholarImport', 'WosPrintedName', 'WosAddresses', 'LinkCriteria', 'LinkedName', 'PaperSource',
    'VerificationSource',
]
SCHOLAR_LINK_FIELDS = [f for f in LINK_FIELDS if f != 'NoMemberLeftIfWeakRemoved']
SCHOLAR_LINK_FIELDS.insert(SCHOLAR_LINK_FIELDS.index('PubYear') + 1, 'Venue')
MEMBER_FIELDS = [
    'UserID', 'Member', 'MemberORCID', 'OtherStoredORCIDs', 'MemberOpenAlexID', 'Links', 'OfficialWeak',
    'OfficialWeakLastMember', 'Weak', 'NoData', 'Strong', 'WeakOtherName', 'WeakNotAlBaha', 'WeakOtherUnit',
    'WeakOtherPrintedORCID', 'WeakNameOnly',
]
_WEAK_COLUMNS = {
    'WeakOtherName': {'printed_orcid_other_name', 'hint_other_name', 'nobody_with_this_name'},
    'WeakNotAlBaha': {'hint_not_albaha'}, 'WeakOtherUnit': {'hint_other_unit'},
    'WeakOtherPrintedORCID': {'printed_orcid_differs', 'printed_orcid_conflict'}, 'WeakNameOnly': {'name_only'},
}


# ---------------------------------------------------------------------------
# DB reads (read-only)
# ---------------------------------------------------------------------------

def fetch_links(conn, tenant_id, user_id=None, limit=None, criteria=CRITERIA):
    """Every link of these criteria on the selected papers. --user and --limit pick
    PAPERS, so all such links of a picked paper are always judged
    together and NoMemberLeftIfWeakRemoved stays right."""
    return _rows(conn, '''
        WITH link AS (
            SELECT a."PaperID", a."UserID", a."MappingCriteria", a."AuthorNameRaw"
            FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
            WHERE u."TenantID" = %(tenant)s AND a."MappingCriteria" = ANY(%(criteria)s)
        ), picked AS (
            SELECT rp."PaperID" FROM "ResearchPaper" rp
            WHERE rp."ExcludedReason" IS NULL
              AND EXISTS (SELECT 1 FROM link l WHERE l."PaperID" = rp."PaperID"
                          AND (%(user)s::int IS NULL OR l."UserID" = %(user)s))
            ORDER BY (rp."AffiliationVerified" IS TRUE) DESC, rp."PaperID"
            LIMIT %(limit)s
        )
        SELECT l.*, rp."Title", rp."DOI", rp."PubYear", rp."OpenAlexWorkID", rp."AffiliationVerified",
               rp."VerificationSource", rp."Source", rp."RawData_Log"->'authorships' AS authorships,
               COALESCE(NULLIF(j."JournalName", ''), rp."RawData_Log"->>'publication') AS venue,
               ARRAY(SELECT DISTINCT o."UserID" FROM "Authors" o JOIN "Users" ou ON ou."UserID" = o."UserID"
                     WHERE o."PaperID" = rp."PaperID" AND ou."TenantID" = %(tenant)s
                       AND o."UserID" <> l."UserID") AS other_members,
               EXISTS (SELECT 1 FROM "PaperImportRecord" r JOIN "ImportRun" i ON i."ImportRunID" = r."ImportRunID"
                       WHERE r."PaperID" = rp."PaperID" AND r."ResearcherID" = l."UserID"
                         AND r."TenantID" = %(tenant)s AND i."ImportType" = 'SCHOLAR'
                         AND r."OperationType" IN ('CREATED', 'UPDATED', 'SKIPPED')) AS scholar,
               (SELECT w."MemberAddresses" FROM "PaperWosRecord" w
                WHERE w."PaperID" = rp."PaperID" AND w."TenantID" = %(tenant)s) AS wos
        FROM link l JOIN picked USING ("PaperID") JOIN "ResearchPaper" rp USING ("PaperID")
        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        ORDER BY l."PaperID", l."UserID"
    ''', {'tenant': tenant_id, 'criteria': criteria, 'user': user_id, 'limit': limit})


def fetch_official_counts(conn, tenant_id):
    """(official papers, those with no linked member of the tenant)."""
    row, = _rows(conn, '''
        SELECT count(*) AS official, count(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
                   WHERE a."PaperID" = rp."PaperID" AND u."TenantID" = rp."TenantID")) AS unlinked
        FROM "ResearchPaper" rp
        WHERE rp."TenantID" = %s AND rp."AffiliationVerified" IS TRUE AND rp."ExcludedReason" IS NULL
    ''', [tenant_id])
    return row['official'], row['unlinked']


# ---------------------------------------------------------------------------
# Fresh answers (network + v2 cache) -- NO DB access
# ---------------------------------------------------------------------------

class SourceStopped(Exception):
    """The source refuses more requests for now."""


class LookupFailed(Exception):
    """This one lookup did not get an answer."""


REQUEST_DELAY_SECONDS = 0.1
MAX_WAIT_SECONDS = 60       # a longer Retry-After is a used-up daily limit
ATTEMPTS = 4
MAX_FAILURES_IN_A_ROW = 5
_NO_SUCH_WORK = {400, 404, 410, 422}


def _get(url, params):
    """Parsed JSON, or None when the source has no such work. Never logs the
    URL parameters: they can hold the API key."""
    problem = ''
    for attempt in range(ATTEMPTS):
        wait = 2 ** attempt
        try:
            r = requests.get(url, params=params, timeout=30, headers={'User-Agent': 'author-evidence-audit/1.0'})
        except requests.RequestException as e:
            problem = type(e).__name__
        else:
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    problem = 'unreadable answer'
            elif r.status_code in _NO_SUCH_WORK:
                return None
            elif r.status_code in (401, 403):
                raise SourceStopped(f'refused the request (HTTP {r.status_code})')
            elif r.status_code == 429:
                problem = 'request limit reached (HTTP 429)'
                try:
                    wait = max(wait, int(r.headers.get('Retry-After') or 0))
                except ValueError:
                    pass
                if wait > MAX_WAIT_SECONDS or attempt == ATTEMPTS - 1:
                    raise SourceStopped(problem)
            else:
                problem = f'HTTP {r.status_code}'
        if attempt < ATTEMPTS - 1:
            time.sleep(wait)
    raise LookupFailed(problem)


def _params(**values):
    return {k: v for k, v in values.items() if v}


def _contact():
    return os.environ.get('CONTACT_EMAIL') or os.environ.get('LITRIX_CONTACT_EMAIL')


def fetch_openalex(paper):
    params = _params(mailto=_contact(), api_key=os.environ.get('OPENALEX_API_KEY'))
    doi, work_id = normalize_doi(paper['DOI']), _work_id(paper['OpenAlexWorkID'])
    paths = [f"doi:{urllib.parse.quote(doi, safe='/')}"] if doi else []
    for path in paths + ([work_id] if work_id else []):
        work = _get(f'https://api.openalex.org/works/{path}', params)
        if work:
            # Only what the rule reads. raw_orcid keeps "absent" apart from null.
            return [{
                'author': {k: (a.get('author') or {}).get(k) for k in ('id', 'display_name', 'orcid')},
                'raw_affiliation_strings': a.get('raw_affiliation_strings') or [],
                **{k: a[k] for k in ('raw_author_name', 'raw_orcid') if k in a},
            } for a in work.get('authorships') or []]
    return []


def fetch_crossref(paper):
    doi = urllib.parse.quote(normalize_doi(paper['DOI']), safe='/')
    answer = _get(f'https://api.crossref.org/works/{doi}', _params(mailto=_contact()))
    authors = ((answer or {}).get('message') or {}).get('author') or []
    return [{k: a[k] for k in ('given', 'family', 'name', 'ORCID', 'affiliation') if k in a} for a in authors]


def _paper_key(paper):
    return normalize_doi(paper['DOI']) or _work_id(paper['OpenAlexWorkID'])


def _cached(source, key):
    """The stored authors, [] when the source had none, None when not asked."""
    found = _read_cache(f'{source}:{key}', CACHE_DIR)
    return found['authors'] if found and found.get('version') == EVIDENCE_VERSION else None


def collect(papers):
    """Ask both sources for every paper not in the cache yet. Returns the
    list of (source, message) problems; empty means every answer is in."""
    problems = []
    for source, fetch, wanted in (('openalex', fetch_openalex, _paper_key),
                                  ('crossref', fetch_crossref, lambda p: normalize_doi(p['DOI']))):
        todo = {wanted(p): p for p in papers if wanted(p) and _cached(source, wanted(p)) is None}
        print(f'{source}: {len(todo)} lookups to do.', flush=True)
        failed = in_a_row = 0
        for i, (key, paper) in enumerate(todo.items(), 1):
            try:
                authors = fetch(paper)
            except SourceStopped as e:
                problems.append((source, f'{e}. {i - 1 - failed} of {len(todo)} lookups done in this run'))
                break
            except LookupFailed as e:
                failed += 1
                in_a_row += 1
                print(f'  {source} {key}: {e}')
                if in_a_row == MAX_FAILURES_IN_A_ROW:
                    problems.append((source, f'{in_a_row} lookups in a row failed, last one: {e}'))
                    break
                continue
            in_a_row = 0
            _write_cache(f'{source}:{key}', {
                'version': EVIDENCE_VERSION, 'authors': authors,
                'fetched_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}, CACHE_DIR)
            if i % 50 == 0:
                print(f'  [{i}/{len(todo)}]', flush=True)
            time.sleep(REQUEST_DELAY_SECONDS)
        else:
            if failed:
                problems.append((source, f'{failed} lookups failed'))
    return problems


def paper_authors(paper):
    """(authors, True when a source never answered)."""
    key, doi = _paper_key(paper), normalize_doi(paper['DOI'])
    openalex = _cached('openalex', key) if key else []
    crossref = _cached('crossref', doi) if doi else []
    authors = merge_authors(openalex_authors(openalex), crossref_authors({'author': crossref or []}))
    return authors or openalex_authors(paper['authorships'], 'stored'), openalex is None or crossref is None


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _yes(value):
    return 'yes' if value else 'no'


def build_rows(links, users, patterns):
    authors, rows = {}, []
    for link in links:
        pid, user = link['PaperID'], users[link['UserID']]
        if pid not in authors:
            authors[pid] = paper_authors(link)
        entries, incomplete = authors[pid]
        found = assess(entries, user, patterns)
        # Only a printed ORCID stands without the other source: that one could
        # still show a different printed ORCID, or the missing address.
        if incomplete and found['reason'] != 'printed_orcid':
            found = {**found, 'status': NO_DATA, 'reason': 'lookup_failed'}
        a = found['author'] or {}
        wos = [m for m in link['wos'] or [] if m.get('user_id') == link['UserID']]
        rows.append({
            **{k: link[k] for k in ('PaperID', 'Title', 'DOI', 'PubYear', 'UserID', 'VerificationSource')},
            'Venue': link['venue'],
            'Verdict': {True: 'official', False: 'not_albaha'}.get(link['AffiliationVerified'], 'undecided'),
            'Member': user['display'], 'Evidence': found['status'], 'Reason': found['reason'],
            'ReasonText': REASONS[found['reason']],
            'LastMember': _yes(not link['other_members']), 'OtherMembers': len(link['other_members']),
            '_others': set(link['other_members']),
            'PrintedName': a.get('name'), 'PrintedAddress': ' | '.join(a.get('affiliations', [])),
            'AddressStatus': found['address'], 'PrintedORCID': ' | '.join(sorted(a.get('printed_orcids', []))),
            'MemberORCID': member_orcid(user), 'ProfileORCID': a.get('profile_orcid'),
            'ProfileOpenAlexID': a.get('openalex_id'), 'MemberOpenAlexID': user['OpenAlex_AuthorID'],
            'MatchedHints': ' | '.join(found['hints']), 'Source': a.get('source'),
            'ScholarImport': 'yes' if link['scholar'] else '',
            'WosPrintedName': ' | '.join(m.get('printed_name') or '' for m in wos),
            'WosAddresses': ' | '.join(x for m in wos for x in m.get('addresses') or []),
            'LinkCriteria': link['MappingCriteria'], 'LinkedName': link['AuthorNameRaw'], 'PaperSource': link['Source'],
        })
    weak = {(r['PaperID'], r['UserID']) for r in rows if r['Evidence'] == WEAK}
    for r in rows:
        members = r.pop('_others') | {r['UserID']}
        r['NoMemberLeftIfWeakRemoved'] = _yes(all((r['PaperID'], uid) in weak for uid in members))
    verdicts, evidence = ('official', 'undecided', 'not_albaha'), (WEAK, NO_DATA, STRONG)
    return sorted(rows, key=lambda r: (
        verdicts.index(r['Verdict']), evidence.index(r['Evidence']), r['NoMemberLeftIfWeakRemoved'] == 'no',
        r['LastMember'] == 'no', r['PaperID'], r['UserID']))


def member_rows(rows, users):
    out = []
    for uid in {r['UserID'] for r in rows}:
        user, mine = users[uid], [r for r in rows if r['UserID'] == uid]
        count = Counter(r['Evidence'] for r in mine)
        weak = [r for r in mine if r['Evidence'] == WEAK]
        official = [r for r in weak if r['Verdict'] == 'official']
        out.append({
            'UserID': uid, 'Member': user['display'], 'MemberORCID': member_orcid(user),
            'OtherStoredORCIDs': ' | '.join(sorted(user['orcids'] - {member_orcid(user)})),
            'MemberOpenAlexID': user['OpenAlex_AuthorID'], 'Links': len(mine), 'OfficialWeak': len(official),
            'OfficialWeakLastMember': sum(r['LastMember'] == 'yes' for r in official),
            'Weak': count[WEAK], 'NoData': count[NO_DATA], 'Strong': count[STRONG],
            **{column: sum(r['Reason'] in reasons for r in weak) for column, reasons in _WEAK_COLUMNS.items()},
        })
    return sorted(out, key=lambda m: (-m['OfficialWeak'], -m['Weak'], -m['NoData'], m['UserID']))


def summarize(rows, official, unlinked):
    out = {'official_papers': official, 'official_papers_without_linked_member': unlinked, 'links': len(rows),
           'papers': len({r['PaperID'] for r in rows})}
    for verdict in ('official', 'undecided', 'not_albaha'):
        mine = [r for r in rows if r['Verdict'] == verdict]
        weak = [r for r in mine if r['Evidence'] == WEAK]
        out[verdict] = {
            **{e: sum(r['Evidence'] == e for r in mine) for e in (WEAK, NO_DATA, STRONG)},
            'weak_last_member': sum(r['LastMember'] == 'yes' for r in weak),
            'papers_with_no_member_left_if_weak_removed': len(
                {r['PaperID'] for r in weak if r['NoMemberLeftIfWeakRemoved'] == 'yes'}),
            'reasons': dict(Counter(r['Reason'] for r in mine).most_common())}
    return out


def write_csv(path, fields, rows):
    # utf-8-sig: Excel shows Arabic names correctly only with the BOM.
    with open(path, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore', lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)
    print(f'{len(rows)} rows -> {path}')


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError('must be 1 or more')
    return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to audit.')
    parser.add_argument('--user', type=positive_int, help='Only the links of this UserID.')
    parser.add_argument('--limit', type=positive_int, help='Only the first N papers, official ones first.')
    parser.add_argument('--accept-missing', action='store_true',
                        help='Report even when some lookups got no answer; those links are listed as no_data.')
    parser.add_argument('--local', action='store_true',
                        help='Confirm running against local Postgres (DATABASE_URL empty).')
    parser.add_argument('--scholar', action='store_true',
                        help='Check the links that came from Google Scholar profiles instead.')
    args = parser.parse_args()

    require_explicit_local(args.local)

    conn = db()
    conn.set_session(readonly=True)
    try:
        tenant_id = fetch_tenant_id(conn, args.tenant_slug)
        links = fetch_links(conn, tenant_id, args.user, args.limit, SCHOLAR_CRITERIA if args.scholar else CRITERIA)
        users = {u['UserID']: u for u in fetch_users(conn, tenant_id)}
        patterns = fetch_department_patterns(conn, tenant_id)
        official, unlinked = fetch_official_counts(conn, tenant_id)
    finally:
        conn.close()
    papers = list({l['PaperID']: l for l in links}.values())
    print(f'DB connection closed. {len(links)} {'Google Scholar' if args.scholar else 'identifier'} links on {len(papers)} papers.')
    print(f'Official papers: {official}. Official papers with no linked member: {unlinked}.')

    ensure_albaha_detector()
    problems = collect(papers)
    if problems:
        for source, message in problems:
            print(f'{source}: {message}.')
        if not args.accept_missing:
            print('Not finished, so nothing was reported. The answers so far are saved: '
                  'run the same command again to continue.')
            raise SystemExit(2)

    rows = build_rows(links, users, patterns)
    if args.user:
        rows = [r for r in rows if r['UserID'] == args.user]
    summary = summarize(rows, official, unlinked)
    if args.scholar:  # a list to read, not a plan to unlink
        for verdict in ('official', 'undecided', 'not_albaha'):
            del summary[verdict]['papers_with_no_member_left_if_weak_removed']
    name = f'identifier_links_{date.today().isoformat()}'
    name += (f'_user{args.user}' if args.user else '') + (f'_limit{args.limit}' if args.limit else '')
    name += '_scholar' if args.scholar else ''
    folder = os.path.join('reports', name)
    os.makedirs(folder, exist_ok=True)
    write_csv(os.path.join(folder, 'links.csv'), SCHOLAR_LINK_FIELDS if args.scholar else LINK_FIELDS, rows)
    write_csv(os.path.join(folder, 'members.csv'), MEMBER_FIELDS, member_rows(rows, users))
    with open(os.path.join(folder, 'summary.json'), 'w', encoding='utf-8', newline='\n') as f:
        json.dump(summary, f, indent=2)
    for verdict in ('official', 'undecided', 'not_albaha'):
        s = summary[verdict]
        print(f"{verdict}: weak {s['weak']} (last member {s['weak_last_member']}), "
              f"no data {s['no_data']}, strong {s['strong']}")
    if args.scholar:
        print('For a Google Scholar link, weak only means the paper does not prove it. It does not mean wrong.')
    print('Weak is a reason to look at the paper, not a verdict. Nothing was changed.')


if __name__ == '__main__':
    main()
