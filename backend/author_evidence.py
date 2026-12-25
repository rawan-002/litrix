"""What counts as evidence that a member wrote a paper: the one rule.

OpenAlex mixes people who share a name, so the ORCID and the author ID on an
OpenAlex author PROFILE are hints, not proof. Only an ORCID printed on the
paper itself (OpenAlex `raw_orcid`, or the ORCID in Crossref) is identifier
evidence.

    What the paper shows                                       Result
    ---------------------------------------------------------  -------
    printed ORCID is the member's, and the name agrees         strong
    printed ORCID is the member's, the name does not           weak
    printed ORCID is not the member's                          weak
    profile ORCID / OpenAlex ID + name + own printed Al-Baha
      address that names no other college, campus or hospital  strong
    the same, but the address names one, or is not Al-Baha     weak
    profile ORCID / OpenAlex ID, the name does not agree       weak
    name only, or nobody with this name                        weak
    no author list, or no printed address to compare           no_data

Only `strong` may be linked without a human. `weak` and `no_data` both go to
review; they are kept apart because `no_data` says nothing against the link.

Printed means printed: the name is `raw_author_name`, the address is
`raw_affiliation_strings`. OpenAlex's own `institutions[]` guess is never
used. Older stored records have no `raw_orcid` key at all; for those the
printed ORCID is unknown and the profile ORCID stays a hint.

Pure: no network, no DB. author_linking.py turns the result into a link, a
review item or a report line; nothing else may create a link from it.
Callers must run author_affiliation.ensure_albaha_detector() first; without
it every address reads as "not Al-Baha", which is never `strong`.
"""
from __future__ import annotations

import re

from author_affiliation import (
    _ANY_UNIVERSITY_RE, _OTHER_COLLEGE_RE, _OUR_COLLEGE_RE, _name_key, _raw_strings, main_orcid, near_miss,
)
from author_identity_check import CONFIRMED, _COMPUTING_RE, _entry_status, _names_other_unit, _normalized
from department_attribution import matcher

EVIDENCE_VERSION = 2  # 1 = profile and printed ORCID merged into one field

STRONG, WEAK, NO_DATA = 'strong', 'weak', 'no_data'

# Address of one author, from the printed text only.
MISSING, NOT_ALBAHA, OTHER_UNIT, ALBAHA = 'missing', 'not_albaha', 'other_unit', 'albaha'

# author_identity_check accepts "Computer Science, Faculty of Science and
# Arts" and a branch campus, because it only sends papers to review when they
# clearly are not ours. Linking on a hint needs the stricter reading below.
_HEALTH_RE = re.compile(
    r'\bhospitals?\b|\bclinics?\b|\b(?:medical|health|healthcare) (?:city|cent(?:er|re)s?|complex|cluster)\b'
    r'|\b(?:college|collage|faculty|school) of (?:[\w&]+ ){0,3}(?:medic\w*|dent\w*|nurs\w*|pharm\w*)'
    r'|مستشف[ىي]|مدين[ةه] \w+ الطبي[ةه]|مركز صحي')
# Al-Aqiq is not here: it is where the main campus is.
_BRANCH_TOWN_RE = re.compile(
    r'\bbal[a-z]{0,3}rashi?y?\b|\b(?:al)?mand[ae]q\b|\b(?:al)?m[aiu]kh?wah?\b|\bq[aei]lwah?\b'
    r'|(?:ال)?بلجرشي|المندق|المخوا[ةه]|قلو[ةه]')
_TOWN_RE = re.compile(r'\b(?:al)?bahah?\b|الباح[ةه]')
_CAMPUS_RE = re.compile(r'\b(\w+) (?:campus|branch)\b|\bفرع (\w+)')
_MAIN_CAMPUS_WORDS = frozenset('main university baha bahah albaha albahah aqiq alaqiq the female male girls boys '
                               'women men الباحة الباحه العقيق'.split())


# ---------------------------------------------------------------------------
# Author records: printed and profile fields kept apart
# ---------------------------------------------------------------------------

def openalex_authors(authorships, source='openalex'):
    """`position` is the author's 1-based place in the source's own list."""
    authors = []
    for position, a in enumerate(authorships or [], 1):
        profile = a.get('author') or {}
        printed = (a.get('raw_author_name') or '').strip()
        if not printed and not profile.get('display_name'):
            continue
        orcid = matcher._normalize_orcid(a.get('raw_orcid'))
        authors.append({
            'name': printed or profile['display_name'],
            'printed_orcids': {orcid} - {''},
            'printed_orcid_known': 'raw_orcid' in a,
            'profile_orcid': matcher._normalize_orcid(profile.get('orcid')),
            'openalex_id': matcher._normalize_openalex_author_id(profile.get('id')),
            'affiliations': _raw_strings(a),
            'position': position,
            'source': source,
        })
    return authors


def crossref_authors(message):
    authors = []
    for position, a in enumerate((message or {}).get('author') or [], 1):
        name = ' '.join(p for p in (a.get('given'), a.get('family')) if p).strip() or a.get('name') or ''
        if not name:
            continue
        authors.append({
            'name': name,
            'printed_orcids': {matcher._normalize_orcid(a.get('ORCID'))} - {''},
            'printed_orcid_known': True,
            'profile_orcid': '',
            'openalex_id': '',
            'affiliations': [x['name'].strip() for x in a.get('affiliation') or [] if (x.get('name') or '').strip()],
            'position': position,
            'source': 'crossref',
        })
    return authors


def _same_name(a, b):
    return near_miss(_name_key(a['name']), _name_key(b['name']))


def merge_authors(openalex, crossref):
    """One list from both sources. Two records are joined only when they are
    surely the same author: same position in lists of equal length with
    agreeing names, or the only pair of agreeing names. A Crossref author
    who cannot be paired is kept as a separate record, so a printed ORCID is
    never lost and never lands on a co-author."""
    if not openalex or not crossref:
        return list(openalex or crossref or [])
    aligned = len(openalex) == len(crossref)
    pairs = {}
    for i, o in enumerate(openalex):
        if aligned and _same_name(o, crossref[i]):
            pairs[i] = i
    for i, o in enumerate(openalex):
        if i in pairs:
            continue
        theirs = [j for j, c in enumerate(crossref) if _same_name(o, c)]
        if len(theirs) == 1 and theirs[0] not in pairs.values() and \
                sum(_same_name(x, crossref[theirs[0]]) for x in openalex) == 1:
            pairs[i] = theirs[0]
    merged = []
    for i, o in enumerate(openalex):
        c = crossref[pairs[i]] if i in pairs else None
        if c:
            o = {**o, 'printed_orcids': o['printed_orcids'] | c['printed_orcids'], 'printed_orcid_known': True,
                 'affiliations': o['affiliations'] or c['affiliations'], 'source': f"{o['source']}+crossref"}
        merged.append(o)
    return merged + [c for j, c in enumerate(crossref) if j not in pairs.values()]


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

def member_orcid(user):
    """The member's one ORCID, see author_affiliation.main_orcid()."""
    return main_orcid(user)


def _names_other_place(part):
    t = _normalized(part)
    if _BRANCH_TOWN_RE.search(t):
        return True
    if any(next(w for w in m.groups() if w) not in _MAIN_CAMPUS_WORDS for m in _CAMPUS_RE.finditer(t)):
        return True
    without_ours = _OUR_COLLEGE_RE.sub(' ', matcher._mask_faculty_names(t))
    return bool(_OTHER_COLLEGE_RE.search(without_ours))


def _is_split_off_unit(text):
    """OpenAlex sometimes cuts one address in two: "Al Baha University" and
    "Biology Department, Faculty of Sciences, Al-Baha". The second half names
    the town but no university, and it says which unit this is."""
    t = _normalized(text)
    if not _TOWN_RE.search(t) or _ANY_UNIVERSITY_RE.search(t):
        return False
    return _names_other_place(text) or (not _COMPUTING_RE.search(t) and _names_other_unit(text))


def address_status(affiliations, patterns):
    """missing / not_albaha / other_unit / albaha for one author's own
    printed address. `patterns`: the tenant's department patterns."""
    if not affiliations:
        return MISSING
    parts = [p for s in affiliations for p in s.split(';') if matcher._is_albaha_segment(p)]
    if not parts and not matcher.split_into_albaha_segments(affiliations):
        return NOT_ALBAHA
    if _entry_status({'raw_affiliation_strings': affiliations}, patterns) != CONFIRMED:
        return OTHER_UNIT
    # A second address at a hospital or medical college is how a same-named
    # physician looks, so that check reads every address, not only ours.
    if any(_HEALTH_RE.search(_normalized(s)) or _is_split_off_unit(s) for s in affiliations) \
            or any(_names_other_place(p) for p in parts):
        return OTHER_UNIT
    return ALBAHA


def _hints(author, user, orcid):
    openalex_id = matcher._normalize_openalex_author_id(user.get('OpenAlex_AuthorID'))
    return [name for name, hit in (('profile_orcid', orcid and author['profile_orcid'] == orcid),
                                   ('openalex_id', openalex_id and author['openalex_id'] == openalex_id)) if hit]


def _judge(author, user, orcid, patterns):
    """(rank, status, reason) for one author, or None when nothing connects
    them to the member. Lowest rank decides."""
    keys = _name_key(author['name'])
    name = any(near_miss(keys, k) for k in user['name_keys'])
    printed = author['printed_orcids']
    if orcid and orcid in printed:
        if not name:
            return 1, WEAK, 'printed_orcid_other_name'
        return (0, STRONG, 'printed_orcid') if len(printed) == 1 else (1, WEAK, 'printed_orcid_conflict')
    hinted = bool(_hints(author, user, orcid))
    if not name:
        return (6, WEAK, 'hint_other_name') if hinted else None
    if orcid and printed:
        return 5, WEAK, 'printed_orcid_differs'
    address = address_status(author['affiliations'], patterns)
    if hinted:
        return {ALBAHA: (2, STRONG, 'hint_name_address'), OTHER_UNIT: (3, WEAK, 'hint_other_unit'),
                NOT_ALBAHA: (3, WEAK, 'hint_not_albaha'), MISSING: (4, NO_DATA, 'no_address')}[address]
    if address == MISSING:
        return 8, NO_DATA, 'no_address'
    return 7, WEAK, 'name_only'


def assess(authors, user, patterns):
    """Evidence that `user` (a fetch_users() row) is one of `authors`.

    {'status', 'reason', 'hints', 'address', 'author'}: `author` is the
    record that decided, None when there is none; `hints` are the profile
    identifiers on it that are the member's."""
    result = {'status': NO_DATA, 'reason': 'no_author_list', 'hints': [], 'address': None, 'author': None}
    if not authors:
        return result
    if not user['name_keys']:
        return {**result, 'reason': 'member_has_no_name'}
    orcid = member_orcid(user)
    judged = [(verdict, i) for i, a in enumerate(authors) for verdict in [_judge(a, user, orcid, patterns)] if verdict]
    if not judged:
        return {**result, 'status': WEAK, 'reason': 'nobody_with_this_name'}
    (_, status, reason), i = min(judged, key=lambda j: (j[0][0], j[1]))
    author = authors[i]
    return {'status': status, 'reason': reason, 'hints': _hints(author, user, orcid),
            'address': address_status(author['affiliations'], patterns), 'author': author}


def may_link(assessment):
    """True only when the link needs no human."""
    return assessment['status'] == STRONG
