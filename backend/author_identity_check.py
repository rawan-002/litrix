"""Is the Al-Baha author on a paper really our linked faculty member?

The affiliation verifier answers "does ANY author of this paper belong to
Al-Baha University?". Google Scholar adds namesakes' papers to our members'
profiles, so a paper by a same-named physician at the Al-Baha Faculty of
Medicine passes that test while being linked to a computing faculty member.
This module compares each linked member with the author on the paper who
carries their name, and with that author's OWN affiliation.

Pure: no network, no DB. Input is one paper's author entries (see
author_affiliation.resolve_authors()) and its linked Users (see
author_affiliation.fetch_users()).

One status per linked member:
    confirmed   name matches; own affiliation is Al-Baha and names our
                college, one of our departments or a computing field, or
                names nothing beyond the university
    other_unit  own affiliation is Al-Baha but names another college or unit
    not_albaha  name matches; own affiliation is somewhere else
    no_match    nobody on the paper carries the member's name
    no_data     author list, or this author's affiliation text, is missing

When several authors carry the member's name, the best outcome wins, in the
order above: we cannot tell which one is the member, so a possible match with
our college is never reported as a problem. The paper takes the best status
of its members in the same order: confirmed if at least one member is.

A mismatch is a reason to ask a human, never proof: OpenAlex sometimes shifts
affiliations between the authors of one paper. `possible_shift` marks the
papers where some other author carries our college. A conflicting middle
initial is reported as weak evidence and never decides anything.
"""
from __future__ import annotations

import re
import unicodedata

from author_affiliation import (
    OPENALEX_LIST_AUTHOR_CAP, _albaha_university_re, _name_key, college_match, main_orcid, near_miss,
)
from department_attribution import matcher

CONFIRMED, OTHER_UNIT, NOT_ALBAHA, NO_MATCH, NO_DATA = STATUSES = (
    'confirmed', 'other_unit', 'not_albaha', 'no_match', 'no_data')
# Statuses that need a human before the paper may count as official.
NEEDS_REVIEW = frozenset({OTHER_UNIT, NOT_ALBAHA, NO_MATCH})

_MAX_AFFILIATION_CHARS = 600

# college_match() answers "unclear" for text that names no college. These
# patterns settle it: a computing field is ours ("Computer Science, Al-Baha
# University"), any other named unit is not ("Internal Medicine, Al-Baha
# University"), and with neither the text names only the university.
_COMPUTING_RE = re.compile(
    r'\bcomput\w*|\bcomp\. ?sc|\binformation (?:systems?|tech\w*|sciences?|security)\b|\bsoftware\b'
    r'|\bcyber\s?-?security\b|\bdata science\b|\bartificial intelligence\b|\b(?:cs|csit|it)\b'
    r'|\b(?:ال)?(?:حاسب|حاسبات|حاسوب|حوسب[ةه])\b|(?:تقني[ةه]|نظم|أمن|علوم) المعلومات|سيبراني')
_UNIT_RE = re.compile(
    r'\b(?:department|division|unit|section|hospital|clinics?|college|collage|faculty|school|deanship)\b'
    r'|قسم|كلي[ةه]|عماد[ةه]')
_OTHER_FIELD_RE = re.compile(
    r'\b(?:medic\w*|surg\w*|nurs\w*|pharma\w*|dent\w*|pediatric\w*|paediatric\w*|physio\w*'
    r'|psychiatr\w*|(?!techn)\w+olog(?:y|ies|ical|ist)|\w*odont\w*|obstetric\w*|orthop\w*|biochem\w*'
    r'|chemi\w*|physics|mathematics|statistics|public health|nutrition|education\w*|english'
    r'|linguistics|islamic|law|sharia|accounting|finance|business|management|economics|architecture'
    r'|(?:civil|mechanical|electrical|industrial|chemical|architectural) eng\w*)\b')
_EMAIL_RE = re.compile(r'\S+@\S+')
# Words around the university's name that do not name a unit.
_NEUTRAL_WORDS = frozenset('''
    al el the of in at and for a an p o po box postal zip code city region province town south southern west western
    baha bahah albaha albahah aqiq alaqiq baljurashi mandaq almandaq makhwah mikhwah qilwah
    saudi arabia arabian ksa sa sau kingdom university universities univ main campus department college faculty
    electronic address email e mail corresponding author authors current present affiliation
    member staff professor prof assistant associate assoc asst full lecturer researcher dr doctor phd
    جامعة الباحة المملكة العربية السعودية السعوديه عضو هيئة تدريس كلية قسم
'''.split())


def _normalized(text):
    # Persian letter forms are common in Arabic records, and footnote marks
    # stick to the next word ("4College of ..."); both defeat matching.
    return re.sub(r'\d', ' ', matcher.normalize_affiliation_text(text)).replace('ک', 'ك').replace('ی', 'ي')


def _names_other_unit(text):
    t = _albaha_university_re().sub(' ', _EMAIL_RE.sub(' ', _normalized(text)))
    if _OTHER_FIELD_RE.search(t):
        return True
    return bool(_UNIT_RE.search(t)) and any(w not in _NEUTRAL_WORDS for w in re.findall(r'[^\W\d_]{2,}', t))


def _entry_status(entry, patterns):
    strings = entry['raw_affiliation_strings']
    if not strings:
        return NO_DATA
    albaha = matcher.split_into_albaha_segments(strings)
    if not albaha:
        if not entry.get('albaha_institution'):
            return NOT_ALBAHA
        albaha = strings  # misspelled university that OpenAlex still recognised
    found = college_match(albaha, patterns)
    if found != 'unclear':
        return CONFIRMED if found == 'yes' else OTHER_UNIT
    # Only the Al-Baha part of a ';'-joined string, as college_match() does.
    parts = [p for s in albaha for p in s.split(';') if matcher._is_albaha_segment(p)] or albaha
    if any(_COMPUTING_RE.search(_normalized(p)) for p in parts):
        return CONFIRMED
    return OTHER_UNIT if any(_names_other_unit(p) for p in parts) else CONFIRMED


def _printed_name(entry):
    return entry.get('raw_author_name') or entry['author']['display_name']


def _match_basis(entry, user):
    author, mine = entry['author'], main_orcid(user)
    hint_allowed = True
    if mine:
        printed = matcher._normalize_orcid(entry.get('raw_orcid'))
        if mine in (printed, '' if printed else matcher._normalize_orcid(author.get('orcid'))):
            return 'orcid'
        hint_allowed = not printed  # somebody else's printed ORCID outweighs the profile
    oa_id = matcher._normalize_openalex_author_id(author.get('id'))
    if hint_allowed and oa_id and oa_id == matcher._normalize_openalex_author_id(user['OpenAlex_AuthorID']):
        return 'openalex_id'
    keys = [_name_key(n) for n in {author['display_name'], entry.get('raw_author_name')} if n]
    return 'name' if any(near_miss(a, b) for a in keys for b in user['name_keys']) else None


def _middle_initials(name_key):
    """{(script, initial)} of the middle names, e.g. {('LATIN', 'i')}."""
    return {(unicodedata.name(t[0], '?').split()[0], t[0]) for t in name_key[1:-1]}


def middle_initial_conflict(printed_name, user):
    """True when both sides have a middle name in the same script and no
    initial agrees; None when there is nothing to compare. An Arabic initial
    says nothing about a Latin one: "Y." can be يحيى. Weak evidence: reported,
    never decisive."""
    theirs = _middle_initials(_name_key(printed_name))
    ours = {i for key in user['name_keys'] for i in _middle_initials(key)}
    if not {script for script, _ in theirs} & {script for script, _ in ours}:
        return None
    return not theirs & ours


def _message(status, name, printed, reason):
    if status == CONFIRMED:
        return f'{name}: the author printed as "{printed}" matches our college or the university.'
    if status == OTHER_UNIT:
        return f'{name}: the author printed as "{printed}" belongs to another Al-Baha college or unit.'
    if status == NOT_ALBAHA:
        return f'{name}: the author printed as "{printed}" lists an affiliation outside Al-Baha University.'
    if status == NO_MATCH:
        return f'{name}: no author on this paper has this name.'
    return f'{name}: could not be checked ({reason.replace("_", " ")}).'


def check_member(entries, user, patterns):
    """One linked member's result. `user` is a fetch_users() row, `patterns`
    the department patterns of that member's tenant."""
    result = {'user_id': user['UserID'], 'member': user['display'], 'printed_name': None, 'affiliation': None,
              'source': None, 'matched_by': None, 'middle_initial_conflict': None}
    reason = None
    hits = [(e, basis) for e in entries for basis in [_match_basis(e, user)] if basis]
    if hits:
        status, entry, basis = min(((_entry_status(e, patterns), e, b) for e, b in hits),
                                   key=lambda h: STATUSES.index(h[0]))
        printed = _printed_name(entry)
        result.update(printed_name=printed, matched_by=basis, source=entry.get('source'),
                      affiliation=' | '.join(entry['raw_affiliation_strings'])[:_MAX_AFFILIATION_CHARS] or None,
                      middle_initial_conflict=middle_initial_conflict(printed, user))
        if status == NO_DATA:
            reason = 'no_affiliation_text'
    elif not entries:
        status, reason = NO_DATA, 'no_author_list'
    elif not user['name_keys']:
        status, reason = NO_DATA, 'member_has_no_name'
    elif len(entries) == OPENALEX_LIST_AUTHOR_CAP:
        status, reason = NO_DATA, 'author_list_cut_short'
    else:
        status = NO_MATCH
    if reason:
        result['reason'] = reason
    return {**result, 'status': status, 'message': _message(status, user['display'], result['printed_name'], reason)}


def check_paper(entries, users, patterns_by_tenant):
    """{'status', 'possible_shift', 'members': [...]} for one paper. `users`
    are its linked members; status is None when there are none."""
    members = [check_member(entries, u, patterns_by_tenant.get(u['TenantID'], [])) for u in users]
    status = min((m['status'] for m in members), key=STATUSES.index, default=None)
    shift = False
    if status in NEEDS_REVIEW:
        patterns = [p for u in users for p in patterns_by_tenant.get(u['TenantID'], [])]
        shift = any(college_match(matcher.split_into_albaha_segments(e['raw_affiliation_strings']), patterns) == 'yes'
                    for e in entries)
    return {'status': status, 'possible_shift': shift, 'members': members}
