"""Shared author-name, affiliation and author-data helpers.

Moved out of tools/student_author_candidates.py (2026-12-23) so that
author_identity_check.py, the affiliation verifier and
tools/audit_author_identity.py use the same code instead of copies.

Importing this module has no side effects: no .env, no stdout wrapping, no
DB connection. The affiliation verifier is imported lazily (see
department_attribution/matcher.py for why).
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
import unicodedata
import urllib.parse
from difflib import SequenceMatcher
from functools import lru_cache

import requests

from analytics.display_name import resolve_display_name_or_placeholder  # pure, no Django
from book_part_exclusion import fetch_crossref_work
from department_attribution import matcher
from doi_pipeline.identity_match import parse_name_candidates
from doi_pipeline.normalize import normalize_doi

REQUEST_DELAY_SECONDS = 0.1
# OpenAlex list endpoints cut authorships at 100; only the single-work
# lookup returns the full list.
OPENALEX_LIST_AUTHOR_CAP = 100
WORKS_CACHE_GLOB = os.path.join('reports', 'openalex_albaha_works_*.json')


# ---------------------------------------------------------------------------
# DB reads (read-only)
# ---------------------------------------------------------------------------

def _rows(conn, sql, params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        columns = [c.name for c in cur.description]
        return [dict(zip(columns, r)) for r in cur.fetchall()]


def main_orcid(user):
    """The member's ORCID: Users."Orcid_ID", the one an admin edits. The two
    older copies are used only when it is empty."""
    return next((o for o in (matcher._normalize_orcid(user.get(k)) for k in ('Orcid_ID', 'ORCID_ID', 'ORCID')) if o),
                '')


def fetch_users(conn, tenant_id=None, user_ids=None):
    """Users rows, active or not and whatever the UserType, of one tenant
    and/or an explicit UserID list. Adds an English display name,
    identifiers and name variants."""
    if tenant_id is None and user_ids is None:
        raise ValueError('fetch_users() needs tenant_id or user_ids')
    users = _rows(conn, '''
        SELECT u."UserID", u."TenantID", u."FirstName", u."MiddleName", u."LastName", u."FullName_Ar",
               u."ScholarDisplayName", u."Email", u."Orcid_ID", u."ORCID", r."ORCID_ID", r."OpenAlex_AuthorID"
        FROM "Users" u LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE (%s::int IS NULL OR u."TenantID" = %s) AND (%s::int[] IS NULL OR u."UserID" = ANY(%s::int[]))
        ORDER BY u."UserID"
    ''', [tenant_id, tenant_id, user_ids, user_ids])
    for u in users:
        parts = [(u[k] or '').strip() for k in ('FirstName', 'MiddleName', 'LastName')]
        short, full = f'{parts[0]} {parts[2]}'.strip(), ' '.join(p for p in parts if p)
        u['names'] = {n for n in (short, full, u['FullName_Ar'], u['ScholarDisplayName']) if n}
        # English in the output; FullName_Ar above is for matching only.
        u['display'] = resolve_display_name_or_placeholder(
            u['ScholarDisplayName'], u['FirstName'], u['LastName'], u['UserID'])
        # Every stored copy, for reports. Matching uses main_orcid(u).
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


def openalex_entries(authorships, source='openalex'):
    """Trim OpenAlex authorships[] to the fields used here, keeping the
    shape matcher.find_our_authorship() expects. `albaha_institution`:
    OpenAlex itself linked this author to Al-Baha University, even when the
    printed text is misspelled. author.orcid is the PROFILE's ORCID, a hint;
    the one printed on the paper is raw_orcid, kept only when the record has
    the key at all (older stored ones do not)."""
    entries = []
    for a in authorships or []:
        author = a.get('author') or {}
        name = author.get('display_name') or a.get('raw_author_name') or ''
        if not name:
            continue
        entries.append({
            'author': {'id': author.get('id') or '', 'display_name': name,
                       'orcid': author.get('orcid') or ''},
            **({'raw_orcid': a['raw_orcid'] or ''} if 'raw_orcid' in a else {}),
            'raw_author_name': a.get('raw_author_name') or '',
            'raw_affiliation_strings': _raw_strings(a),
            'albaha_institution': any(
                matcher._is_albaha_segment(i.get('id')) or matcher._is_albaha_segment(i.get('ror'))
                for i in a.get('institutions') or []),
            'source': source,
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
            'author': {'id': '', 'display_name': name, 'orcid': ''},
            'raw_orcid': a.get('ORCID') or '',  # Crossref's ORCID is a printed one
            'raw_author_name': '',
            'raw_affiliation_strings': [x['name'].strip() for x in (a.get('affiliation') or [])
                                        if (x.get('name') or '').strip()],
            'albaha_institution': False,
            'source': 'crossref',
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
        {**e, 'raw_affiliation_strings': o['raw_affiliation_strings'], 'source': o.get('source')}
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


class SingleWorkClient:
    """OpenAlex single-work lookups (free) for resolve_authors(), one attempt
    each. For the verifier: OpenAlexClient's minutes-long 429 backoff would
    outlast the single-paper verification's time limit. The contact address
    comes from the environment only."""

    def __init__(self, timeout=15):
        self.timeout = timeout

    def request(self, path):
        contact = os.environ.get('CONTACT_EMAIL') or os.environ.get('LITRIX_CONTACT_EMAIL')
        params = {k: v for k, v in (('mailto', contact), ('api_key', os.environ.get('OPENALEX_API_KEY'))) if v}
        try:
            r = requests.get(f'https://api.openalex.org/{path}', params=params, timeout=self.timeout,
                             headers={'User-Agent': 'Litrix-AuthorIdentity/1.0'})
            return r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError):
            return None  # never logged: the URL carries the API key

    def lookup_by_doi(self, doi):
        return self.request(f'works/doi:{doi}')


def resolve_authors(paper, works_cache, client, cache_dir=None, refresh=False):
    """Author entries for one paper; [] when no source has any. `client` is
    an OpenAlexClient (or anything with its lookup_by_doi() and request()),
    or None for no network. cache_dir=None keeps no disk cache."""
    doi, work_id = normalize_doi(paper['DOI']), _work_id(paper['OpenAlexWorkID'])
    key = doi or work_id

    local = [(paper['authorships'], 'stored'), (works_cache.get(doi), 'openalex_cache'),
             (works_cache.get(work_id), 'openalex_cache')]
    best, truncated = [], False
    for authorships, source in local:
        entries = openalex_entries(authorships, source)
        if with_affiliation(entries) > with_affiliation(best) or not best:
            best, truncated = entries, len(entries) == OPENALEX_LIST_AUTHOR_CAP
    if best and not truncated and with_affiliation(best) == len(best):
        return best
    if not key:
        return best

    cached = None if refresh or not cache_dir else _read_cache(key, cache_dir)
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
    if cache_dir and with_affiliation(best):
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
    rf'\b{_COLLEGE_WORD} of (?:comput\w*|comp(?=\.)|cs|csit|information tech\w*|i\.?t)\b'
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
    -- see tools/student_author_candidates.py's docstring for the rules."""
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
# Name comparison (pure) -- near misses, never attribution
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


@lru_cache(maxsize=50_000)
def _skeleton(token):
    """Consonant skeleton for transliteration variants: Mohammed / Muhammad
    / Mohamad, Alghamdi / Algamdi, Alqahtani / Alkahtani."""
    for a, b in (('gh', 'g'), ('kh', 'k'), ('dh', 'd'), ('th', 't'), ('ph', 'f'), ('q', 'k')):
        token = token.replace(a, b)
    first = 'a' if token[0] in 'aeiou' else ''
    return first + re.sub(r'(.)\1+', r'\1', re.sub(r'[aeiouyw]', '', token))


@lru_cache(maxsize=200_000)
def _similar(a, b):
    if a == b:
        return True
    if min(len(a), len(b)) < 3:
        return False
    m = SequenceMatcher(None, a, b)     # the two quick ratios are upper bounds of ratio()
    if m.real_quick_ratio() >= 0.85 and m.quick_ratio() >= 0.85 and m.ratio() >= 0.85:
        return True
    sa, sb = _skeleton(a), _skeleton(b)
    return len(sa) >= 3 and sa == sb


def near_miss(a, b):
    """True when two _name_key() token lists could be one person's name."""
    if len(a) < 2 or len(b) < 2:
        return False
    if ''.join(a) == ''.join(b):  # 'Abou Ghaly' / 'AbouGhaly'
        return True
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
# Startup check
# ---------------------------------------------------------------------------

def ensure_albaha_detector():
    """matcher treats every text as "not Al-Baha" when the affiliation
    verifier cannot be imported -- here that would silently produce wrong
    output, so import it up front and stop if it fails. That module reads
    its own DB config at import and falls back to Django settings when
    DATABASE_URL is empty (--local); nothing here uses that config, so give
    it a placeholder instead of loading settings."""
    placeholder = not os.environ.get('DATABASE_URL')
    if placeholder:
        os.environ['DATABASE_URL'] = 'postgresql://localhost/unused'
    try:
        import affiliation_verifier  # noqa: F401
    finally:
        if placeholder:
            del os.environ['DATABASE_URL']
    if not matcher._is_albaha_segment('Al-Baha University'):
        raise SystemExit('Al-Baha text detection is unavailable; refusing to write misleading output.')
