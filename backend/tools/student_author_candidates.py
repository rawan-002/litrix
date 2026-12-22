"""Read-only candidate list for KPI-PG-12 (2026-12-22): Al-Baha-affiliated
co-authors of the tenant's official papers in --year who match no Users row.

The output is a list of CANDIDATES FOR HUMAN REVIEW and nothing more. An
Al-Baha co-author we have no account for may be a student, a colleague from
another college, a former or new faculty member, a lab technician, or a
faculty member whose name is spelled differently. No column, file or console
line of this script states or implies which of these a person is.

NO DATABASE WRITES anywhere (read-only session, closed before any network
call). The only files written are the two CSVs and a disk cache of fetched
author lists, all under reports/.

Population: "ResearchPaper" rows of the tenant with AffiliationVerified =
TRUE, ExcludedReason IS NULL, PubYear = --year.

Author data per paper, first source that has affiliation text wins:
  1. RawData_Log->'authorships' (stored OpenAlex data, no network)
  2. the newest reports/openalex_albaha_works_*.json, the cache written by
     affiliation_institution_crosscheck.py (no network)
  3. this script's own cache, reports/student_candidates_cache/
  4. OpenAlex by DOI, else by OpenAlexWorkID (citations/openalex_client.py;
     free single-entity lookups, never the paid title search)
  5. Crossref by DOI (book_part_exclusion.fetch_crossref_work()) -- also
     used to fill in authors OpenAlex lists without affiliation text.

An author is kept when BOTH hold:
  - their OWN affiliation text passes affiliation_verifier.
    detect_albaha_in_text() -- never a co-author's, never the paper's;
  - they match no Users row of the tenant, via department_attribution.
    matcher.find_our_authorship() (ORCID, OpenAlex author ID, strict name).
    One tightening: a name-only match is not accepted when both sides carry
    an ORCID and the two differ -- those are two people, and the author
    stays on the list with the namesake shown in PossibleFacultyMatch.

CollegeMatch (from the author's own Al-Baha affiliation text):
  yes     -- names our college (current or old name) or one of its
             departments (DepartmentAlias + Department names)
  no      -- names another Al-Baha college
  unclear -- university only; or the text cannot settle it: a department
             that is not ours with no college named, one of our department
             names under a different college ("Department of Computer
             Science, Faculty of Science and Arts in Baljurashi"), or a
             single string that also names another university
Across several papers of one author: yes beats no beats unclear.

PossibleFacultyMatch: Users whose name is a near miss (transliteration,
initials, dropped middle/family name, reversed order). A HINT for the
reviewer only -- it never removes a row and is never used for attribution.
It is deliberately generous; common surnames will produce false hints.

Output (reports/student_candidates_<year>/):
    candidates.csv -- one row per author. Authors are merged across papers
        by ORCID / OpenAlex author ID; by exact normalized name only when a
        record has neither ID, so one person can appear on two rows.
    papers_no_author_data.csv -- papers this list says nothing (or not
        everything) about: Reason = no_identifier, no_author_data,
        no_affiliation_text, or partial_affiliation_text.

Usage (run from backend/):
    python tools/student_author_candidates.py --tenant-slug <slug> [--year 2026]
        [--local] [--offline] [--refresh]
CONTACT_EMAIL (or LITRIX_CONTACT_EMAIL) must be set in the environment for
the OpenAlex lookups; there is no hardcoded default. --offline skips every
network call and needs no email. --local is required whenever DATABASE_URL
is empty (litrix_db.require_explicit_local()). A non-local DATABASE_URL is
refused unless LITRIX_ALLOW_PROD=1 is set (litrix_db.guard_host()) -- this
script never sets that itself.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
from datetime import datetime
from difflib import SequenceMatcher

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'citations'), os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Deliberately NOT imported: audit_paper_venue_links / audit_unranked_no_issn
# (home of a similar DOI cache). They pull in classification.classify, which
# calls load_dotenv() at import time -- that would fill DATABASE_URL from
# .env before require_explicit_local() gets to look at it.
from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
from book_part_exclusion import fetch_crossref_work  # noqa: E402
from department_attribution import matcher  # noqa: E402
from doi_pipeline.identity_match import parse_name_candidates  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from kpi_report import display_name, fetch_tenant_id  # noqa: E402

setup_utf8_stdout()

REQUEST_DELAY_SECONDS = 0.1
# OpenAlex list endpoints cut authorships at 100; only the single-work
# lookup returns the full list.
OPENALEX_LIST_AUTHOR_CAP = 100
WORKS_CACHE_GLOB = os.path.join('reports', 'openalex_albaha_works_*.json')
CACHE_DIR = os.path.join('reports', 'student_candidates_cache')

CANDIDATE_FIELDS = [
    'Name', 'Affiliation', 'CollegeMatch', 'PossibleFacultyMatch', 'PaperCount',
    'PaperIDs', 'FacultyCoAuthors', 'ORCID', 'OpenAlexAuthorID',
]
NO_DATA_FIELDS = ['PaperID', 'Title', 'DOI', 'PubYear', 'Reason', 'AuthorsFound', 'AuthorsWithAffiliation']


# ---------------------------------------------------------------------------
# DB reads (read-only)
# ---------------------------------------------------------------------------

def _rows(conn, sql, params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        columns = [c.name for c in cur.description]
        return [dict(zip(columns, r)) for r in cur.fetchall()]


def fetch_papers(conn, tenant_id, year):
    return _rows(conn, '''
        SELECT "PaperID", "Title", "DOI", "PubYear", "OpenAlexWorkID",
               "RawData_Log"->'authorships' AS authorships
        FROM "ResearchPaper"
        WHERE "TenantID" = %s AND "PubYear" = %s
          AND "AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL
        ORDER BY "PaperID"
    ''', [tenant_id, year])


def fetch_users(conn, tenant_id):
    """Every Users row of the tenant, active or not and whatever the
    UserType: someone we already have an account for is not an unknown
    author. Adds display name, identifiers and name variants."""
    users = _rows(conn, '''
        SELECT u."UserID", u."FirstName", u."MiddleName", u."LastName", u."FullName_Ar",
               u."ScholarDisplayName", u."Email", u."Orcid_ID", u."ORCID", r."ORCID_ID", r."OpenAlex_AuthorID"
        FROM "Users" u LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE u."TenantID" = %s ORDER BY u."UserID"
    ''', [tenant_id])
    for u in users:
        parts = [(u[k] or '').strip() for k in ('FirstName', 'MiddleName', 'LastName')]
        short, full = f'{parts[0]} {parts[2]}'.strip(), ' '.join(p for p in parts if p)
        u['names'] = {n for n in (short, full, u['FullName_Ar'], u['ScholarDisplayName']) if n}
        # English in the output; FullName_Ar above is for matching only.
        u['display'] = display_name(u['UserID'], u['ScholarDisplayName'], u['FirstName'], u['LastName'], u['Email'])
        u['orcids'] = {matcher._normalize_orcid(u[k]) for k in ('ORCID_ID', 'Orcid_ID', 'ORCID')} - {''}
        u['name_keys'] = [k for k in (_name_key(n) for n in u['names']) if k]
    return users


def fetch_linked_authors(conn, tenant_id, paper_ids):
    """{PaperID: {UserID: AuthorNameRaw}} for authors already linked to a
    Users row of this tenant."""
    linked = {}
    for r in _rows(conn, '''
        SELECT a."PaperID", a."UserID", a."AuthorNameRaw"
        FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
        WHERE u."TenantID" = %s AND a."PaperID" = ANY(%s)
    ''', [tenant_id, paper_ids]):
        linked.setdefault(r['PaperID'], {})[r['UserID']] = r['AuthorNameRaw']
    return linked


def fetch_department_patterns(conn, tenant_id):
    """(DepartmentID, Pattern) pairs for matcher.match_departments(): the
    curated DepartmentAlias rows, plus the two plain English forms of each
    current department name. Always a full marker phrase, never the bare
    name (see match_departments()'s own docstring for why)."""
    patterns = [(r['DepartmentID'], r['Pattern']) for r in _rows(
        conn, 'SELECT "DepartmentID", "Pattern" FROM "DepartmentAlias" WHERE "TenantID" = %s '
              'ORDER BY "AliasID"', [tenant_id])]
    for r in _rows(conn, 'SELECT "DepartmentID", "DepartmentName" FROM "Department" WHERE "TenantID" = %s '
                         'ORDER BY "DepartmentID"', [tenant_id]):
        name = (r['DepartmentName'] or '').strip()
        if name:
            patterns += [(r['DepartmentID'], f'Department of {name}'), (r['DepartmentID'], f'{name} Department')]
    return patterns


# ---------------------------------------------------------------------------
# Author data per paper (files + network) -- NO DB access
# ---------------------------------------------------------------------------

def _raw_strings(authorship):
    raw = authorship.get('raw_affiliation_strings') or []
    return [s.strip() for s in ([raw] if isinstance(raw, str) else raw) if s and s.strip()]


def openalex_entries(authorships):
    """Trim OpenAlex authorships[] to the fields used here, keeping the
    shape matcher.find_our_authorship() expects."""
    entries = []
    for a in authorships or []:
        author = a.get('author') or {}
        name = author.get('display_name') or a.get('raw_author_name') or ''
        if not name:
            continue
        entries.append({
            'author': {'id': author.get('id') or '', 'display_name': name,
                       'orcid': author.get('orcid') or a.get('raw_orcid') or ''},
            'raw_author_name': a.get('raw_author_name') or '',
            'raw_affiliation_strings': _raw_strings(a),
        })
    return entries


def crossref_entries(message):
    """Crossref author[] in the same shape."""
    entries = []
    for a in (message or {}).get('author') or []:
        name = ' '.join(p for p in (a.get('given'), a.get('family')) if p).strip() or a.get('name') or ''
        if not name:
            continue
        entries.append({
            'author': {'id': '', 'display_name': name, 'orcid': a.get('ORCID') or ''},
            'raw_author_name': '',
            'raw_affiliation_strings': [x['name'].strip() for x in (a.get('affiliation') or [])
                                        if (x.get('name') or '').strip()],
        })
    return entries


def with_affiliation(entries):
    return sum(1 for e in entries if e['raw_affiliation_strings'])


def fill_affiliation_gaps(entries, other):
    """Copy affiliation text from `other` into entries that have none, only
    when both lists have the same length and the names at the same position
    agree -- otherwise a co-author's affiliation could land on the wrong
    person."""
    if len(entries) != len(other):
        return entries
    return [
        {**e, 'raw_affiliation_strings': o['raw_affiliation_strings']}
        if not e['raw_affiliation_strings'] and parse_name_candidates(e['author']['display_name'])
        & parse_name_candidates(o['author']['display_name']) else e
        for e, o in zip(entries, other)
    ]


def load_works_cache(pattern=WORKS_CACHE_GLOB):
    """{normalized DOI or W-id: authorships} from the newest crosscheck
    cache file; {} when there is none."""
    paths = sorted(glob.glob(pattern))
    if not paths:
        return {}
    with open(paths[-1], encoding='utf-8') as f:
        works = json.load(f)
    index = {}
    for w in works:
        for key in (normalize_doi(w.get('doi')), _work_id(w.get('id'))):
            if key:
                index[key] = w.get('authorships') or []
    print(f'Author cache: {paths[-1]} ({len(works)} works)')
    return index


def _work_id(value):
    m = re.search(r'W\d+$', (value or '').strip().upper())
    return m.group(0) if m else None


def _cache_path(key, cache_dir):
    return os.path.join(cache_dir, urllib.parse.quote(key, safe='') + '.json')


def _read_cache(key, cache_dir):
    try:
        with open(_cache_path(key, cache_dir), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_cache(key, entries, cache_dir):
    os.makedirs(cache_dir, exist_ok=True)
    path = _cache_path(key, cache_dir)
    with open(path + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(entries, f, ensure_ascii=False)
    os.replace(path + '.tmp', path)


def resolve_authors(paper, works_cache, client, cache_dir, refresh=False):
    """Author entries for one paper; [] when no source has any. `client` is
    an OpenAlexClient, or None for --offline."""
    doi, work_id = normalize_doi(paper['DOI']), _work_id(paper['OpenAlexWorkID'])
    key = doi or work_id

    local = [paper['authorships'], works_cache.get(doi), works_cache.get(work_id)]
    best, truncated = [], False
    for authorships in local:
        entries = openalex_entries(authorships)
        if with_affiliation(entries) > with_affiliation(best) or not best:
            best, truncated = entries, len(entries) == OPENALEX_LIST_AUTHOR_CAP
    if best and not truncated and with_affiliation(best) == len(best):
        return best
    if not key:
        return best

    cached = None if refresh else _read_cache(key, cache_dir)
    if cached:
        return cached
    if client is None:
        return best

    if truncated or not with_affiliation(best):
        work = client.lookup_by_doi(doi) if doi else client.request(f'works/{work_id}')
        time.sleep(REQUEST_DELAY_SECONDS)
        fresh = openalex_entries((work or {}).get('authorships'))
        if len(fresh) >= len(best):
            best = fresh
    if doi and with_affiliation(best) < max(len(best), 1):
        other = crossref_entries(fetch_crossref_work(doi))
        time.sleep(REQUEST_DELAY_SECONDS)
        best = fill_affiliation_gaps(best, other)
        if not best or (with_affiliation(other) and not with_affiliation(best)):
            best = other
    # An empty answer may be a temporary failure (the client returns None
    # for both), so it is never cached.
    if with_affiliation(best):
        _write_cache(key, best, cache_dir)
    return best


# ---------------------------------------------------------------------------
# CollegeMatch (pure)
# ---------------------------------------------------------------------------

# All patterns run on matcher.normalize_affiliation_text() output.
_COLLEGE_WORD = r'(?:college|collage|coll\.?|faculty|school)'
# Our college by any wording seen in real records: "Faculty of Computing and
# Information", "College of CS & IT", "FCSIT", "School of Computer Science
# ...", "Computer Science College", and the Arabic names.
_OUR_COLLEGE_RE = re.compile(
    rf'\b{_COLLEGE_WORD} of (?:comput\w*|cs|csit|information tech\w*|i\.?t)\b'
    r'|\bcomput\w*(?: (?:\w+|&)){0,5} (?:college|faculty)\b(?! of)'
    r'|\b[cf]?csit\b'
    r'|\bكلي[ةه] (?:علوم )?(?:و)?(?:ال)?(?:حاسب\w*|حوسبة|تقنية المعلومات)'
)
# The old college name without a college word. On its own that is ours; under
# another college's name it is not decisive.
_OUR_BARE_NAME_RE = re.compile(r'\bcomputer sciences? (?:and|&) (?:information tech\w*|i\.?t\b)')
_OTHER_COLLEGE_RE = re.compile(
    rf'\b{_COLLEGE_WORD} (?:of|for) \w'
    r'|\b(?:applied|arts|business|community|dental|dentistry|education|engineering|medical|medicine|nursing'
    r'|pharmacy|sciences?) (?:college|faculty)\b'
    r'|\bكلي[ةه] \w'
)
_ANY_UNIVERSITY_RE = re.compile(r'\buniv|جامع[ةه]')


def _albaha_university_re():
    from affiliation_verifier import ALBAHA_NAME_PATTERNS
    return re.compile('|'.join(rf'(?:{p})\w*' for p in ALBAHA_NAME_PATTERNS if 'univ' in p or p.startswith('جامع')))


def _classify_text(text, patterns):
    t = matcher.normalize_affiliation_text(text)
    if _ANY_UNIVERSITY_RE.search(_albaha_university_re().sub(' ', t)):
        return 'unclear'  # another university in the same string: whose college is it?
    masks = [m.group(0) for m in matcher._FACULTY_NAME_MASK_RE.finditer(t)]
    if _OUR_COLLEGE_RE.search(t) or any(re.match(_COLLEGE_WORD, m) for m in masks):
        return 'yes'
    other = _OTHER_COLLEGE_RE.search(t)
    if masks or _OUR_BARE_NAME_RE.search(t) or matcher.match_departments(t, patterns):
        return 'unclear' if other else 'yes'
    return 'no' if other else 'unclear'


def best_college_match(values):
    return next((v for v in ('yes', 'no') if v in values), 'unclear')


def college_match(albaha_strings, patterns):
    """yes / no / unclear for one author's own Al-Baha affiliation strings
    -- see the module docstring."""
    results = set()
    for text in albaha_strings:
        # One raw string can hold two affiliations joined by ';' -- judge
        # only the Al-Baha one. "Faculty of X; Al-Baha University" is a
        # single affiliation, so fall back to the whole string.
        parts = [p for p in text.split(';') if matcher._is_albaha_segment(p)]
        found = best_college_match({_classify_text(p, patterns) for p in parts})
        results.add(found if found != 'unclear' else _classify_text(text, patterns))
    return best_college_match(results)


# ---------------------------------------------------------------------------
# PossibleFacultyMatch (pure) -- a review hint, never attribution
# ---------------------------------------------------------------------------

_HONORIFICS = {'dr', 'prof', 'professor', 'mr', 'mrs', 'ms', 'eng', 'phd', 'د'}


def _name_key(name):
    """Lowercase tokens in written order, accents/hamza folded, the article
    (al-/el-/ال) removed so 'Al-Ghamdi', 'Al Ghamdi' and 'Alghamdi' agree."""
    if name and name.count(',') == 1:
        family, given = name.split(',')
        name = f'{given} {family}'
    t = ''.join(c for c in unicodedata.normalize('NFKD', name or '') if not unicodedata.combining(c)).lower()
    t = t.replace('ى', 'ي').replace('ة', 'ه').replace("'", '').replace('’', '')
    tokens = []
    for w in re.findall(r'[^\W\d_]+', t):
        if w in _HONORIFICS or w in ('al', 'el', 'ال'):
            continue
        if re.match(r'(?:al|el|ال)', w) and len(w) >= 6:
            w = w[2:]
        tokens.append(w)
    return tokens


def _skeleton(token):
    """Consonant skeleton for transliteration variants: Mohammed / Muhammad
    / Mohamad, Alghamdi / Algamdi, Alqahtani / Alkahtani."""
    for a, b in (('gh', 'g'), ('kh', 'k'), ('dh', 'd'), ('th', 't'), ('ph', 'f'), ('q', 'k')):
        token = token.replace(a, b)
    first = 'a' if token[0] in 'aeiou' else ''
    return first + re.sub(r'(.)\1+', r'\1', re.sub(r'[aeiouyw]', '', token))


def _similar(a, b):
    if a == b:
        return True
    if min(len(a), len(b)) < 3:
        return False
    if SequenceMatcher(None, a, b).ratio() >= 0.85:
        return True
    sa, sb = _skeleton(a), _skeleton(b)
    return len(sa) >= 3 and sa == sb


def near_miss(a, b):
    """True when two _name_key() token lists could be one person's name."""
    if len(a) < 2 or len(b) < 2:
        return False
    for x in (a, [a[-1]] + a[:-1], a[1:] + [a[0]]):  # as written, or family name first
        given = (x[0][0] == b[0][0]) if 1 in (len(x[0]), len(b[0])) else _similar(x[0], b[0])
        if given and _similar(x[-1], b[-1]):
            return True
    # Dropped name: every part of the shorter name (2+ full words) occurs in the longer.
    short, long_ = sorted((a, b), key=len)
    rest = list(long_)
    for token in short:
        hit = next((r for r in rest if len(token) > 1 and _similar(token, r)), None)
        if hit is None:
            return False
        rest.remove(hit)
    return True


# ---------------------------------------------------------------------------
# Matching + aggregation (pure)
# ---------------------------------------------------------------------------

def matched_users(entries, users, linked_names):
    """{index into `entries`: UserID} for entries that ARE a Users row, via
    matcher.find_our_authorship(). `entries` are one paper's Al-Baha
    authors; `linked_names` is {UserID: AuthorNameRaw} of that paper."""
    indexed = [{**e, '_i': i} for i, e in enumerate(entries)]
    # Second view for the name rule: the name as printed on the paper,
    # which can differ from OpenAlex's profile name.
    printed = [{**e, 'author': {**e['author'], 'display_name': e['raw_author_name']}} for e in indexed]
    found = {}
    for user in users:
        # find_our_authorship() returns only its best hit, so ask once per
        # identifier: a person can be listed twice on one paper.
        hits = [matcher.find_our_authorship(indexed, orcid=o) for o in sorted(user['orcids'])]
        hits.append(matcher.find_our_authorship(indexed, openalex_author_id=user['OpenAlex_AuthorID']))
        if not any(hits):
            names = user['names'] | {n for n in [linked_names.get(user['UserID'])] if n}
            for view in (indexed, printed):
                hit = matcher.find_our_authorship(view, candidate_names=names)
                theirs = hit and matcher._normalize_orcid(hit['author']['orcid'])
                if theirs and user['orcids']:
                    continue  # same name, different ORCID: two people
                hits.append(hit)
        for hit in hits:
            if hit:
                found.setdefault(hit['_i'], user['UserID'])
    return found


def collect(papers, authors_by_paper, users, linked, patterns):
    """Returns (candidate rows, no-author-data rows)."""
    shown = {u['UserID']: u['display'] for u in users}
    people = []      # each: {'ids': set, 'names', 'affiliations', 'college', 'papers', 'faculty'}
    no_data = []

    for p in papers:
        entries = authors_by_paper.get(p['PaperID']) or []
        n_aff = with_affiliation(entries)
        if n_aff < len(entries) or not entries:
            if entries:
                reason = 'partial_affiliation_text' if n_aff else 'no_affiliation_text'
            else:
                reason = 'no_author_data' if normalize_doi(p['DOI']) or _work_id(p['OpenAlexWorkID']) \
                    else 'no_identifier'
            no_data.append({**{k: p[k] for k in ('PaperID', 'Title', 'DOI', 'PubYear')}, 'Reason': reason,
                            'AuthorsFound': len(entries), 'AuthorsWithAffiliation': n_aff})

        ours = []
        for e in entries:
            segments = matcher.split_into_albaha_segments(e['raw_affiliation_strings'])
            if segments:
                ours.append({**e, 'albaha': segments})
        paper_links = linked.get(p['PaperID'], {})
        known = matched_users(ours, users, paper_links)
        faculty = set(paper_links) | set(known.values())

        for i, e in enumerate(ours):
            if i in known:
                continue
            author = e['author']
            orcid = matcher._normalize_orcid(author['orcid'])
            oa_id = matcher._normalize_openalex_author_id(author['id'])
            ids = {x for x in (orcid, oa_id) if x} or {'name:' + ' '.join(_name_key(author['display_name']))}
            person = {'ids': ids, 'orcids': {orcid} - {''}, 'oa_ids': {oa_id} - {''},
                      'names': [author['display_name']], 'raw_names': {e['raw_author_name']} - {''},
                      'affiliations': list(e['albaha']), 'college': {college_match(e['albaha'], patterns)},
                      'papers': {p['PaperID']}, 'faculty': set(faculty)}
            # Merge with everyone sharing an ID (a record can bridge two).
            for q in [q for q in people if q['ids'] & ids]:
                people.remove(q)
                for k in ('names', 'affiliations'):
                    person[k] = q[k] + [v for v in person[k] if v not in q[k]]
                for k in ('ids', 'orcids', 'oa_ids', 'raw_names', 'college', 'papers', 'faculty'):
                    person[k] |= q[k]
            people.append(person)

    rows = []
    for person in people:
        keys = [_name_key(n) for n in set(person['names']) | person['raw_names']]
        hints = [f"{u['display']} (UserID {u['UserID']})" for u in users
                 if any(near_miss(a, b) for a in keys for b in u['name_keys'])]
        rows.append({
            'Name': ' | '.join(person['names']),
            'Affiliation': ' | '.join(person['affiliations']),
            'CollegeMatch': best_college_match(person['college']),
            'PossibleFacultyMatch': '; '.join(hints),
            'PaperCount': len(person['papers']),
            'PaperIDs': '; '.join(str(x) for x in sorted(person['papers'])),
            'FacultyCoAuthors': '; '.join(sorted(shown[uid] for uid in person['faculty'])),
            'ORCID': '; '.join(sorted(person['orcids'])),
            'OpenAlexAuthorID': '; '.join(sorted(person['oa_ids'])),
        })
    order = {'yes': 0, 'unclear': 1, 'no': 2}
    rows.sort(key=lambda r: (order[r['CollegeMatch']], -r['PaperCount'], r['Name']))
    return rows, no_data


# ---------------------------------------------------------------------------
# Orchestration + output
# ---------------------------------------------------------------------------

def write_outputs(candidates, no_data, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    for name, fields, rows in (('candidates.csv', CANDIDATE_FIELDS, candidates),
                               ('papers_no_author_data.csv', NO_DATA_FIELDS, no_data)):
        path = os.path.join(output_dir, name)
        with open(path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        print(f'{name}: {len(rows)} rows -> {path}')


def ensure_albaha_detector():
    """matcher treats every text as "not Al-Baha" when affiliation_verifier
    cannot be imported -- here that would silently produce an empty list, so
    import it up front and stop if it fails. That module reads its own DB
    config at import and falls back to Django settings when DATABASE_URL is
    empty (--local); nothing here uses that config, so give it a placeholder
    instead of loading settings."""
    placeholder = not os.environ.get('DATABASE_URL')
    if placeholder:
        os.environ['DATABASE_URL'] = 'postgresql://localhost/unused'
    try:
        import affiliation_verifier  # noqa: F401
    finally:
        if placeholder:
            del os.environ['DATABASE_URL']
    if not matcher._is_albaha_segment('Al-Baha University'):
        raise SystemExit('Al-Baha text detection is unavailable; refusing to write an empty candidate list.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to report on.')
    parser.add_argument('--year', type=int, default=datetime.now().year, help='Publication year.')
    parser.add_argument('--local', action='store_true',
                        help='Confirm running against local Postgres (DATABASE_URL empty).')
    parser.add_argument('--offline', action='store_true',
                        help='No network calls: use only stored author data and caches.')
    parser.add_argument('--refresh', action='store_true', help="Ignore this script's own author cache.")
    args = parser.parse_args()

    require_explicit_local(args.local)

    client = None
    if not args.offline:
        contact = os.environ.get('CONTACT_EMAIL') or os.environ.get('LITRIX_CONTACT_EMAIL')
        if not contact:
            raise SystemExit('Set CONTACT_EMAIL (OpenAlex asks for a contact address), or pass --offline.')
        from openalex_client import OpenAlexClient
        client = OpenAlexClient(contact_email=contact, api_key=os.environ.get('OPENALEX_API_KEY'))

    conn = db()
    conn.set_session(readonly=True)
    try:
        tenant_id = fetch_tenant_id(conn, args.tenant_slug)
        papers = fetch_papers(conn, tenant_id, args.year)
        users = fetch_users(conn, tenant_id)
        linked = fetch_linked_authors(conn, tenant_id, [p['PaperID'] for p in papers])
        patterns = fetch_department_patterns(conn, tenant_id)
    finally:
        conn.close()
    print(f'DB connection closed. {len(papers)} official papers in {args.year}, {len(users)} Users rows.')

    ensure_albaha_detector()
    works_cache = load_works_cache()
    authors_by_paper = {}
    for i, p in enumerate(papers, 1):
        authors_by_paper[p['PaperID']] = resolve_authors(p, works_cache, client, CACHE_DIR, args.refresh)
        if i % 50 == 0:
            print(f'  [{i}/{len(papers)}] papers resolved', flush=True)

    candidates, no_data = collect(papers, authors_by_paper, users, linked, patterns)
    write_outputs(candidates, no_data, os.path.join('reports', f'student_candidates_{args.year}'))
    counts = {v: sum(1 for r in candidates if r['CollegeMatch'] == v) for v in ('yes', 'unclear', 'no')}
    print(f'CollegeMatch: {counts}. With a PossibleFacultyMatch: '
          f"{sum(1 for r in candidates if r['PossibleFacultyMatch'])}.")
    print('These are candidates for human review, not a list of students.')


if __name__ == '__main__':
    main()
