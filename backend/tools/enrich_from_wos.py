"""Add publication dates, Web of Science records and printed addresses from Web of
Science "Full Record" exports (2026-12-23).

Writes only:
  ResearchPaper."PubDate" / "PubDatePrecision" / "PubDateSource"
  PaperWosRecord (record number, indexes, document type, linked members' printed
  names and addresses)
It never writes "PubYear", "Indexing", "AffiliationVerified", "Authors" or a
department.

Members (match_members): Users."WosResearcherID" first, then an ORCID printed in the
export, then the name. A name alone only confirms a member who is already linked to
the paper. Identifiers are compared with every member of the tenant, and these go to
the member CSV instead of being used:
  link_candidate            an identifier finds a member who is not linked to the paper
  identifier_conflict       identifiers point to two members, or to two authors
  identifier_name_mismatch  the author with the member's identifier has another name
  different_researcher_id   same name, but another ResearcherID. This does not mean
                            another person: one person can have two ResearcherIDs.
Stored addresses are never removed or changed. When this run finds something else for
that member, the stored value stays and the difference is reported (addresses_kept).

Matching papers (wos_export.match_records): normalized DOI, then normalized title with
the year within 1. Anything ambiguous is reported, never guessed.

Dates (publication_date.py):
  - WoS "Publication Date" + "Publication Year" first. Crossref adds detail when
    WoS has no day, and is the source for papers that are not in WoS.
  - A date is written only when its year equals "PubYear". Papers without a
    "PubYear", and papers whose year differs, go to the review CSV unchanged.
  - Crossref is asked only about papers that are official or undecided.
  - A re-run replaces the dates this tool wrote. If Crossref did not answer this
    time, only with a more precise date. A paper whose stored WoS record is not in
    the files keeps its date. A date with any other source, such as 'manual', is
    never touched.

Excluded papers get nothing.

Safety: dry run by default in a read-only session; --apply writes in ONE
transaction. Every Crossref lookup is finished and cached (reports/crossref_dates/)
before the write transaction opens. Safe to run twice.

Output:
  reports/wos_enrichment_{dryrun,apply}_<UTC>.csv   one row per match or change
  reports/wos_date_review_<UTC>.csv                 papers that need a decision
  reports/wos_member_review_<UTC>.csv               members that need a decision

Needs migrations/20261225_wos_researcher_id.sql.

Usage (run from backend/):
    python tools/enrich_from_wos.py --tenant-slug <slug> --input <xls> [<xls> ...]
        [--apply] [--refresh] [--local]
--refresh asks Crossref again instead of using the cache. --local is required
whenever DATABASE_URL is empty. A non-local DATABASE_URL is refused unless
LITRIX_ALLOW_PROD=1 is set (litrix_db.guard_host()); this script never sets that.
LITRIX_CONTACT_EMAIL, when set, is sent to Crossref for its polite pool.
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.parse
from collections import Counter
from datetime import date, datetime, timezone

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import requests  # noqa: E402
from psycopg2.extras import Json  # noqa: E402

import publication_date as pd  # noqa: E402
from author_affiliation import fetch_linked_authors, fetch_users  # noqa: E402
from author_identity_check import _match_basis, middle_initial_conflict  # noqa: E402
from department_attribution.matcher import _normalize_orcid  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from kpi_report import fetch_tenant_id  # noqa: E402
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402
from wos_export import WosExportError, badge_names, match_records, read_export  # noqa: E402

setup_utf8_stdout()

CACHE_DIR = os.path.join('reports', 'crossref_dates')
CROSSREF_URL = 'https://api.crossref.org/works'
BATCH_SIZE = 40
CROSSREF_FIELDS = ('published-print', 'published-online')

REPORT_FIELDS = ['Action', 'PaperID', 'Title', 'PubYear', 'DOI', 'WosID', 'MatchedBy', 'Indexes', 'OldDate',
                 'NewDate', 'Precision', 'DateSource', 'WosPublicationDate', 'EarlyAccess', 'MembersWithAddress',
                 'Reason']
REVIEW_FIELDS = ['PaperID', 'Title', 'DOI', 'PubYear', 'Reason', 'WosYear', 'WosPublicationDate', 'WosEarlyAccess',
                 'CrossrefPrint', 'CrossrefOnline', 'DocumentType', 'WosID']
MEMBER_FIELDS = ['Issue', 'PaperID', 'Title', 'WosID', 'UserID', 'Member', 'PrintedName', 'MatchedBy', 'Detail']


# ---------------------------------------------------------------------------
# Input files and platform papers (read-only)
# ---------------------------------------------------------------------------

def read_inputs(paths):
    """(records, problems). The same record in two files counts once: the newest
    export wins."""
    by_id, problems = {}, []
    for path in paths:
        try:
            records, bad = read_export(path)
        except (WosExportError, OSError) as e:
            raise SystemExit(f'{path}: {e}')
        problems += [f'{os.path.basename(path)}: {p}' for p in bad]
        for r in records:
            old = by_id.get(r.wos_id)
            if old is None or (r.export_date or date.min) > (old.export_date or date.min):
                by_id[r.wos_id] = r
    return list(by_id.values()), problems


def fetch_papers(cur, tenant_id, lock=False):
    cur.execute('''
        SELECT "PaperID", "Title", "DOI", "PubYear", "AffiliationVerified", "ExcludedReason",
               "PubDate", "PubDatePrecision", "PubDateSource"
        FROM "ResearchPaper" WHERE "TenantID" = %s ORDER BY "PaperID"
    ''' + ('FOR UPDATE' if lock else ''), (tenant_id,))
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, r)) for r in cur.fetchall()]


def fetch_stored_records(cur, tenant_id):
    cur.execute('SELECT "PaperID", "WosID", "IndexNames", "DocumentType", "MemberAddresses", "ExportDate" '
                'FROM "PaperWosRecord" WHERE "TenantID" = %s', (tenant_id,))
    return {r[0]: r[1:] for r in cur.fetchall()}


def fetch_researcher_ids(cur, tenant_id):
    cur.execute('SELECT "UserID", "WosResearcherID" FROM "Users" WHERE "TenantID" = %s AND "WosResearcherID" IS NOT NULL',
                (tenant_id,))
    return dict(cur.fetchall())


def match_all(records, papers):
    """(matches, excluded): records are matched to the active papers first; the
    leftovers are looked up among the excluded ones only to say so in the report."""
    active = [p for p in papers if not p['ExcludedReason']]
    matches = match_records(records, active)
    left = [m.record for m in matches if m.status == 'unmatched']
    hidden = {m.record.wos_id: m for m in match_records(left, [p for p in papers if p['ExcludedReason']])
              if m.status != 'unmatched'}
    return [m for m in matches if m.record.wos_id not in hidden], list(hidden.values())


# ---------------------------------------------------------------------------
# Crossref (no database access)
# ---------------------------------------------------------------------------

def lookup_doi(paper, record):
    return normalize_doi(paper['DOI']) or (record.doi if record else None)


def dois_to_look_up(papers, by_paper):
    """DOIs of official or undecided papers whose date Crossref could add,
    improve, or explain in the review CSV."""
    wanted = set()
    for p in papers:
        if p['ExcludedReason'] or p['AffiliationVerified'] is False:
            continue
        record = by_paper.get(p['PaperID'])
        if record and record.year == p['PubYear'] and record.published.precision == 'day':
            continue
        doi = lookup_doi(p, record)
        if doi:
            wanted.add(doi)
    return sorted(wanted)


class CrossrefDates:
    """{DOI: {'published-print': ..., 'published-online': ...}} with a disk cache.
    A DOI Crossref does not know is cached as {}. A failed request is not cached,
    and get() returns None for it."""

    def __init__(self, cache_dir=CACHE_DIR, refresh=False, delay=1.1, session=None):
        self.cache_dir, self.refresh, self.delay = cache_dir, refresh, delay
        self.session = session or requests.Session()
        contact = os.environ.get('LITRIX_CONTACT_EMAIL')
        self.headers = {'User-Agent': 'Litrix-WosEnrichment/1.0' + (f' (mailto:{contact})' if contact else '')}
        self.found = {}

    def _path(self, doi):
        return os.path.join(self.cache_dir, urllib.parse.quote(doi, safe='') + '.json')

    def _load(self, doi):
        try:
            with open(self._path(doi), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self, doi, item):
        self.found[doi] = item
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(self._path(doi) + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(item, f)
        os.replace(self._path(doi) + '.tmp', self._path(doi))

    def _get(self, url, params=None):
        """(status, message or None). Status None: no answer."""
        for attempt in range(3):
            time.sleep(self.delay * (1 + 4 * attempt))
            try:
                r = self.session.get(url, params=params, headers=self.headers, timeout=60)
                if r.status_code == 200:
                    return 200, r.json()['message']
                if r.status_code != 429 and r.status_code < 500:
                    return r.status_code, None
            except (requests.RequestException, ValueError, KeyError):
                pass
        return None, None

    def _single(self, doi):
        status, message = self._get(f'{CROSSREF_URL}/{urllib.parse.quote(doi, safe="")}')
        if status == 200:
            self._save(doi, {k: message[k] for k in CROSSREF_FIELDS if k in message})
        elif status == 404:
            self._save(doi, {})

    def load(self, dois):
        todo = []
        for doi in dois:
            cached = None if self.refresh else self._load(doi)
            if cached is None:
                todo.append(doi)
            else:
                self.found[doi] = cached
        # A comma separates filters, so such a DOI cannot go in a batch.
        singles = [d for d in todo if ',' in d]
        batched = [d for d in todo if ',' not in d]
        print(f'Crossref: {len(dois)} DOIs, {len(dois) - len(todo)} cached, {len(todo)} to ask')
        for i in range(0, len(batched), BATCH_SIZE):
            batch = batched[i:i + BATCH_SIZE]
            status, message = self._get(CROSSREF_URL, {
                'filter': ','.join(f'doi:{d}' for d in batch), 'rows': BATCH_SIZE * 2,
                'select': ','.join(('DOI',) + CROSSREF_FIELDS)})
            if status == 200:
                items = {item['DOI'].lower(): item for item in message['items']}
                for doi in batch:
                    self._save(doi, {k: v for k, v in items.get(doi, {}).items() if k in CROSSREF_FIELDS})
            elif status is not None:    # one malformed DOI makes Crossref refuse the whole batch
                singles += batch
        for doi in singles:
            self._single(doi)
        failed = [d for d in dois if d not in self.found]
        if failed:
            print(f'Crossref did not answer for {len(failed)} DOIs; their dates keep what is known. Run again later.')

    def get(self, doi):
        """(print date, online date) or None when Crossref could not be asked."""
        item = self.found.get(doi)
        return None if item is None else tuple(pd.parse_crossref_date(item.get(k)) for k in CROSSREF_FIELDS)


# ---------------------------------------------------------------------------
# Decisions (pure)
# ---------------------------------------------------------------------------

def match_members(record, users, linked):
    """({UserID: (PrintedAuthor, basis)}, issues). `users`: every member of the tenant,
    `linked`: the UserIDs already linked to the paper. The rules are in the module
    docstring. Members found by an identifier are returned whether linked or not."""
    authors, by_id = record.authors, {u['UserID']: u for u in users}
    claims, owners, issues = {}, {}, []     # UserID -> {author index: basis}, author index -> {UserID}
    for i, author in enumerate(authors):
        orcids = {_normalize_orcid(o) for o in author.orcids}
        for user in users:
            basis = ('researcher_id' if user.get('WosResearcherID') in author.researcher_ids
                     else 'orcid' if orcids & user['orcids'] else None)
            if basis:
                claims.setdefault(user['UserID'], {})[i] = basis
                owners.setdefault(i, set()).add(user['UserID'])

    def issue(kind, uid, indexes, basis, detail):
        issues.append({'Issue': kind, 'UserID': uid, 'MatchedBy': basis, 'Detail': detail,
                       'PrintedName': '; '.join(authors[i].name for i in indexes)})

    found = {}
    for uid, hits in sorted(claims.items()):
        indexes = sorted(hits)
        basis = ', '.join(sorted({hits[i] for i in indexes}, reverse=True))
        others = sorted(set().union(*(owners[i] for i in indexes)) - {uid})
        if others:
            issue('identifier_conflict', uid, indexes, basis,
                  f'this author also carries an identifier of UserID {", ".join(map(str, others))}')
        elif len(indexes) > 1:
            issue('identifier_conflict', uid, indexes, basis, "the member's identifiers are on several authors")
        elif not _has_name_of(authors[indexes[0]], by_id[uid]):
            issue('identifier_name_mismatch', uid, indexes, basis,
                  "the author carries the member's identifier but has another name")
        else:
            found[uid] = (authors[indexes[0]], hits[indexes[0]])
            if uid not in linked:
                differs = middle_initial_conflict(authors[indexes[0]].name, by_id[uid])
                issue('link_candidate', uid, indexes, basis,
                      'the member is not linked to this paper' + ('; the middle initials differ' if differs else ''))

    for uid in sorted(set(linked) & by_id.keys() - claims.keys()):
        user = by_id[uid]
        hits = [i for i, author in enumerate(authors) if _has_name_of(author, user)]
        if len(hits) != 1:
            continue                        # nobody, or two possible authors
        author, own = authors[hits[0]], user.get('WosResearcherID')
        if hits[0] in owners:
            issue('identifier_conflict', uid, hits, 'name', 'same name, but this author carries an identifier of '
                  f'UserID {", ".join(map(str, sorted(owners[hits[0]])))}')
        elif own and author.researcher_ids:
            issue('different_researcher_id', uid, hits, 'name',
                  f'same name, but Web of Science lists ResearcherID {", ".join(author.researcher_ids)} and the member '
                  f'has {own}. One person can have two ResearcherIDs: please check')
        else:
            found[uid] = (author, 'name')
    return found, issues


def _has_name_of(author, user):
    entry = {'author': {'display_name': author.name}, 'raw_author_name': author.name}
    return _match_basis(entry, user) == 'name'


def merge_addresses(stored, found):
    """(value to store, issues). `found`: the entries of this run. What is stored for a
    member always wins; only members without a stored entry are added."""
    new, issues = {m['user_id']: m for m in found}, []
    for old in stored:
        now = new.pop(old['user_id'], None)
        if now != old:
            issues.append({
                'Issue': 'addresses_kept', 'UserID': old['user_id'], 'PrintedName': old['printed_name'],
                'Detail': 'the stored addresses were kept; this run found ' + (
                    f'{now["printed_name"]}: {" | ".join(now["addresses"])}' if now else 'no address for this member')})
    return list(stored) + [new[uid] for uid in sorted(new)], issues


def decide_date(paper, record, crossref, has_stored_record):
    """(new (PublicationDate, source) or None, review reason or None).
    `crossref`: (print, online), or None when it was not or could not be asked."""
    year = paper['PubYear']
    if year is None:
        return None, 'the paper has no PubYear'
    if has_stored_record and not record:
        # Its WoS record is not in these files, so what WoS says is unknown here. A
        # Crossref date could even settle a year conflict that a person must decide.
        return None, None
    if record and record.year != year:
        return None, f'WoS year {record.year} differs from PubYear {year}'
    chosen = pd.choose_crossref(*crossref, year) if crossref else None
    if record:
        new = pd.refine(record.published, chosen)
    elif chosen:
        new = chosen
    elif crossref and any(crossref):
        years = ' and '.join(str(y) for y in sorted({d.value.year for d in crossref if d}))
        return None, f'Crossref year {years} differs from PubYear {year}'
    else:
        return None, None

    old, old_precision, source = paper['PubDate'], paper['PubDatePrecision'], paper['PubDateSource']
    if source is not None and source not in pd.TOOL_SOURCES:
        return None, None               # entered by a person
    if (old, old_precision, source) == (new[0].value, new[0].precision, new[1]):
        return None, None
    if old is not None and old.year == year:
        needs_crossref = not (record and record.published.precision == 'day')
        rank = ('year', 'month', 'day').index
        if needs_crossref and crossref is None and rank(new[0].precision) <= rank(old_precision):
            return None, None
    return new, None


def date_text(d):
    """2025-12-08, 2025-12 or 2025: only what the source says."""
    return '' if d is None else d.value.isoformat()[:{'year': 4, 'month': 7, 'day': 10}[d.precision]]


# ---------------------------------------------------------------------------
# Plan and write
# ---------------------------------------------------------------------------

def plan(papers, matches, excluded, stored, linked, users, crossref):
    """Everything the run would do, worked out without writing."""
    by_id = {p['PaperID']: p for p in papers}
    owner = {rec[0]: pid for pid, rec in stored.items()}
    report, review, records, dates, member_review = [], [], [], [], []

    def line(action, record, paper=None, **extra):
        paper = paper or {}
        report.append({
            'Action': action, 'PaperID': paper.get('PaperID'), 'PubYear': paper.get('PubYear'),
            'Title': paper.get('Title') or (record.title if record else ''),
            'DOI': paper.get('DOI') or (record.doi if record else ''), 'WosID': record.wos_id if record else '',
            'Indexes': ', '.join(record.indexes) if record else '',
            'WosPublicationDate': record.published_text if record else '',
            'EarlyAccess': record.early_access if record else '', **extra})

    for m in matches:
        if m.status in ('ambiguous', 'doi_conflict'):
            line(m.status, m.record, MatchedBy=m.matched_by,
                 Reason=f'{m.reason}; PaperIDs {", ".join(map(str, m.paper_ids))}')
        elif m.status == 'unmatched':
            line('unmatched', m.record)
    for m in excluded:
        reasons = sorted({by_id[i]['ExcludedReason'] for i in m.paper_ids})
        line('excluded', m.record, by_id[m.paper_ids[0]] if len(m.paper_ids) == 1 else None, MatchedBy=m.matched_by,
             Reason=f'excluded paper ({", ".join(reasons)}): nothing written')

    matched = {m.paper_ids[0]: m for m in matches if m.status == 'matched'}
    for paper in papers:
        pid = paper['PaperID']
        if paper['ExcludedReason']:
            continue
        m = matched.get(pid)
        record = m.record if m else None
        have = stored.get(pid)
        action, members, reason = '', [], ''
        if record:
            if have and have[0] != record.wos_id:
                action, reason = 'record_conflict', f'the paper already has record {have[0]}'
            elif owner.get(record.wos_id, pid) != pid:
                action, reason = 'record_conflict', f'the record already belongs to PaperID {owner[record.wos_id]}'
            else:
                on_paper = linked.get(pid, {})
                found, issues = match_members(record, list(users.values()), on_paper)
                members, kept = merge_addresses(have[3] if have else [], [
                    {'user_id': uid, 'printed_name': author.name, 'addresses': list(author.addresses)}
                    for uid, (author, _) in sorted(found.items()) if uid in on_paper and author.addresses])
                member_review += [{
                    'PaperID': pid, 'Title': paper['Title'], 'WosID': record.wos_id, **i,
                    'Member': users[i['UserID']]['display'] if i['UserID'] in users else ''} for i in issues + kept]
                row = (record.wos_id, list(record.indexes), record.document_type or None, members, record.export_date)
                action = 'record_unchanged' if have == row else 'record_update' if have else 'record_add'
                if have != row:
                    records.append((pid, row))
            if action == 'record_conflict':
                record = None           # not proven to be this paper's record: no date from it either

        doi = lookup_doi(paper, record)
        asked = crossref.get(doi) if doi and paper['AffiliationVerified'] is not False else ()
        cross = asked if asked != () else (None, None)
        new, review_reason = decide_date(paper, record, cross, have is not None)
        if review_reason:
            printed, online = cross or (None, None)
            review.append({
                'PaperID': pid, 'Title': paper['Title'], 'DOI': paper['DOI'], 'PubYear': paper['PubYear'],
                'Reason': review_reason, 'WosYear': record.year if record else '',
                'WosPublicationDate': record.published_text if record else '',
                'WosEarlyAccess': record.early_access if record else '',
                'CrossrefPrint': date_text(printed), 'CrossrefOnline': date_text(online),
                'DocumentType': record.document_type if record else '', 'WosID': record.wos_id if record else ''})
        if new:
            dates.append((pid, new))
        if m or new:
            line('; '.join(filter(None, (action, 'date' if new else ''))), m.record if m else None, paper,
                 MatchedBy=m.matched_by if m else '', OldDate=paper['PubDate'] or '',
                 NewDate=date_text(new[0]) if new else '', Precision=new[0].precision if new else '',
                 DateSource=new[1] if new else '', MembersWithAddress='; '.join(str(x['user_id']) for x in members),
                 Reason='; '.join(filter(None, (reason, review_reason))))
    return {'report': report, 'review': review, 'records': records, 'dates': dates,
            'member_review': member_review, 'matched': len(matched)}


def load_state(conn, tenant_id, records, lock=False):
    with conn.cursor() as cur:
        papers = fetch_papers(cur, tenant_id, lock)
        stored = fetch_stored_records(cur, tenant_id)
        researcher_ids = fetch_researcher_ids(cur, tenant_id)
    matches, excluded = match_all(records, papers)
    paper_ids = [m.paper_ids[0] for m in matches if m.status == 'matched']
    return {'papers': papers, 'stored': stored, 'matches': matches, 'excluded': excluded,
            'linked': fetch_linked_authors(conn, tenant_id, paper_ids),
            'users': {u['UserID']: {**u, 'WosResearcherID': researcher_ids.get(u['UserID'])}
                      for u in fetch_users(conn, tenant_id)}}


def write(cur, tenant_id, result):
    for pid, (wos_id, indexes, document_type, members, export_date) in result['records']:
        cur.execute('''
            INSERT INTO "PaperWosRecord" ("TenantID", "PaperID", "WosID", "IndexNames", "DocumentType",
                "MemberAddresses", "ExportDate")
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT ("TenantID", "PaperID") DO UPDATE SET
                "IndexNames" = EXCLUDED."IndexNames", "DocumentType" = EXCLUDED."DocumentType",
                "MemberAddresses" = EXCLUDED."MemberAddresses", "ExportDate" = EXCLUDED."ExportDate",
                "ImportDate" = CURRENT_DATE
        ''', (tenant_id, pid, wos_id, indexes, document_type, Json(members), export_date))
    for pid, (new, source) in result['dates']:
        cur.execute('''
            UPDATE "ResearchPaper" SET "PubDate" = %s, "PubDatePrecision" = %s, "PubDateSource" = %s
            WHERE "PaperID" = %s AND "TenantID" = %s AND "PubYear" = %s
              AND ("PubDateSource" IS NULL OR "PubDateSource" = ANY(%s))
        ''', (new.value, new.precision, source, pid, tenant_id, new.value.year, list(pd.TOOL_SOURCES)))
        if cur.rowcount != 1:
            raise RuntimeError(f'PaperID {pid}: the date was not written, rolling back')


def print_summary(records, result):
    actions = Counter(r['Action'].split(';')[0] for r in result['report'])
    print(f'WoS records read: {len(records)}')
    print(f'  matched: {result["matched"]}   unmatched: {actions["unmatched"]}   ambiguous: {actions["ambiguous"]}   '
          f'DOI conflict: {actions["doi_conflict"]}   excluded paper: {actions["excluded"]}')
    print(f'Records: {actions["record_add"]} new, {actions["record_update"]} changed, '
          f'{actions["record_unchanged"]} unchanged, {actions["record_conflict"]} conflicts')
    print(f'Dates to write: {len(result["dates"])}')
    for (source, precision), n in sorted(Counter((s, d.precision) for _, (d, s) in result['dates']).items()):
        print(f'  {source:<16} {precision:<6} {n}')
    print('Papers per index (all matched papers):')
    per_index = Counter(name for r in result['report'] if r['PaperID'] and r['Action'].startswith('record_')
                        and not r['Action'].startswith('record_conflict')
                        for name in badge_names(r['Indexes'].split(', ')))
    for name, n in per_index.most_common():
        print(f'  {name:<5} {n}')
    conflicts = sum('differs from PubYear' in r['Reason'] for r in result['review'])
    print(f'Review CSV: {len(result["review"])} papers ({conflicts} year conflicts, '
          f'{len(result["review"]) - conflicts} without PubYear)')
    issues = Counter(i['Issue'] for i in result['member_review'])
    print(f'Member CSV: {len(result["member_review"])} rows' + ''.join(f'\n  {k:<25} {n}' for k, n in issues.most_common()))


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator='\n', restval='')
        writer.writeheader()
        writer.writerows(rows)
    return path


def connect(tenant_slug, readonly):
    conn = db()
    try:
        conn.set_session(readonly=readonly)
        return conn, fetch_tenant_id(conn, tenant_slug)
    except BaseException:
        conn.close()
        raise


def main(argv=None, crossref=None, output_dir='reports'):
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to enrich.')
    parser.add_argument('--input', required=True, nargs='+', help='WoS Full Record exports (.xls).')
    parser.add_argument('--apply', action='store_true', help='Write. Default: dry run.')
    parser.add_argument('--refresh', action='store_true', help='Ask Crossref again instead of using the cache.')
    parser.add_argument('--local', action='store_true',
                        help='Confirm running against local Postgres (DATABASE_URL empty).')
    args = parser.parse_args(argv)

    require_explicit_local(args.local)
    records, problems = read_inputs(args.input)
    for p in problems:
        print(f'Skipped {p}')
    print(f'Mode: {"APPLY" if args.apply else "DRY RUN"}')

    conn, tenant_id = connect(args.tenant_slug, readonly=True)
    try:
        state = load_state(conn, tenant_id, records)
    finally:
        conn.close()                    # nothing stays open during the lookups
    by_paper = {m.paper_ids[0]: m.record for m in state['matches'] if m.status == 'matched'}
    crossref = crossref or CrossrefDates(refresh=args.refresh)
    crossref.load(dois_to_look_up(state['papers'], by_paper))

    if args.apply:
        conn, tenant_id = connect(args.tenant_slug, readonly=False)
        try:
            # Read again under a lock: the lookups took time.
            result = plan(**load_state(conn, tenant_id, records, lock=True), crossref=crossref)
            with conn.cursor() as cur:
                write(cur, tenant_id, result)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        print('Committed.')
    else:
        result = plan(**state, crossref=crossref)

    print_summary(records, result)
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%S%fZ')
    mode = 'apply' if args.apply else 'dryrun'
    report = write_csv(os.path.join(output_dir, f'wos_enrichment_{mode}_{stamp}.csv'), REPORT_FIELDS, result['report'])
    review = write_csv(os.path.join(output_dir, f'wos_date_review_{stamp}.csv'), REVIEW_FIELDS, result['review'])
    members = write_csv(os.path.join(output_dir, f'wos_member_review_{stamp}.csv'), MEMBER_FIELDS, result['member_review'])
    print(f'Report: {report}\nReview: {review}\nMembers: {members}')
    return result


if __name__ == '__main__':
    main()
