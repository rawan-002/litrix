"""Shared DOI-identity matching rule (2026-12-07) -- the ONE function all
three sites decide against: affiliation_verifier.py::resolve_doi_by_title()
(deciding whether to WRITE a recovered DOI), paper_submission_service.
detect_doi_identity_conflict() (deciding whether an EXISTING paper's DOI
still looks right against fresh provider metadata), and
audit_doi_identity_network.py (the same question, read-only, against live
OpenAlex data for DOIs already stored).

A DOI is confirmed to belong to a paper only if ALL of:
  1. title_token_jaccard(our_title, candidate_title) >= TITLE_JACCARD_MIN.
  2. both years present and |diff| <= YEAR_DIFF_MAX.
  3. co-author overlap on the WHOLE author list (author_lists_overlap()
     below), not just one member.
Any missing evidence on any leg means NO MATCH -- never default to
agreement. PaperID 5973 (one garbled, unsplit AuthorNameRaw string
containing "Ghaly") must fail leg 3 against the real DOI's
Shahraki/Abbasi/Taherkordi/Jurcut authorships: 0 of 4 names overlap.

Pure (no I/O), like the rest of doi_pipeline.
"""
from __future__ import annotations

import re
from typing import Optional, Sequence

try:
    from .normalize import normalize_author, title_token_jaccard
except ImportError:  # pragma: no cover -- direct script/top-level import
    # (e.g. tests/test_identity_match.py, which puts this file's own
    # directory on sys.path and imports it as a bare top-level module,
    # same convention as resolver.py's own fallback import.)
    from normalize import normalize_author, title_token_jaccard  # type: ignore[no-redef]

TITLE_JACCARD_MIN = 0.9
YEAR_DIFF_MAX = 1

# A short, fixed honorific list -- stripped so e.g. "1Dr. D. Haripriya"
# (real PaperID 5973 data) doesn't have its given-name initial mistaken
# for "D" (from "Dr") when a genuine initial token follows it. Not an
# attempt at exhaustive title-handling -- just enough that a common
# scraped-data prefix never corrupts the initial extracted below.
_HONORIFIC_RE = re.compile(r'^(dr|prof|mr|mrs|ms|mx)$', re.IGNORECASE)

# A bare truncation marker piece ("...", "et al.") -- not a real author;
# dropped entirely rather than parsed into a (garbage) name.
_TRUNCATION_RE = re.compile(r'^\.{2,}$|^et\s*al\.?$', re.IGNORECASE)

# A leading ordinal/numbering prefix on a Scholar-style unsplit author
# piece -- "1", "2Mahmoud" -> "Mahmoud", "1Dr." -> "Dr." (the digit is
# fused to the next word with no space in real data; \s* after the digit
# run handles both the fused and spaced forms).
_LEADING_NUMBERING_RE = re.compile(r'^\s*\d+\s*')

# A trailing truncation ellipsis fused onto the last piece with no
# separating comma ("...Jane Doe...").
_TRAILING_ELLIPSIS_RE = re.compile(r'\.{2,}\s*$')

# A given-name-INITIALS blob, as opposed to a surname -- "M.", "AB", "MI",
# "A.B." -- used only to detect a "Surname, Initials" pair that the
# blanket comma-split in split_author_list() would otherwise break into
# two bogus half-names (2026-12-08 hotfix). Deliberately narrow: <=3
# letters AND (a trailing period OR all-uppercase in the ORIGINAL,
# pre-lowercased text) -- a real surname is virtually never written that
# way, while a short mixed-case surname (e.g. "Li", "Wu", "Ng") never
# matches this and is correctly left alone.
def _looks_like_initials_blob(token: str) -> bool:
    core = token.replace('.', '').strip()
    if not core or not core.isalpha() or len(core) > 3:
        return False
    return token.rstrip().endswith('.') or core.isupper()


# Tokenizer used ONLY by parse_name() -- unlike doi_pipeline.normalize's
# own name_tokens()/author_surname() (which require >=2 chars per token,
# by design, for the UNRELATED find_missing_dois.py/resolver.py pipeline
# this module must not change the behavior of), this one keeps
# single-letter tokens: a bare initial ("M", "A") IS the given-name
# evidence parse_name() needs, and dropping it was the root cause of the
# 2026-12-08 production hotfix (Scholar's "M Krichen"/"A Alghamdi"-style
# initial-style names were losing their initial entirely, becoming
# ('', surname) -- which can never match OpenAlex's ('m', 'krichen')).
_ALL_NAME_TOKEN_RE = re.compile(r'[A-Za-zÀ-ɏ]+')


def split_author_list(raw: Optional[str]) -> list:
    """Split a combined, possibly-unsplit raw author-list string (comma-
    or pipe-separated -- e.g. Authors.AuthorNameRaw straight off the
    Scholar scraper, or several such strings concatenated) into per-
    author pieces: strips a leading ordinal/numbering prefix, strips a
    trailing truncation ellipsis, drops a bare truncation marker entirely
    (not a real author -- the overlap rule only ever judges the names it
    actually has, never assumes the list would have been longer or
    shorter than what's present), and re-merges a "Surname, Initials"
    pair (e.g. "Krichen, M.") that the blanket comma-split would
    otherwise break into a bogus bare-surname piece and a bogus
    bare-initials piece -- see _looks_like_initials_blob()."""
    if not raw:
        return []
    cleaned = []
    for piece in re.split(r'[,|]', raw):
        p = piece.strip()
        if not p or _TRUNCATION_RE.match(p):
            continue
        p = _LEADING_NUMBERING_RE.sub('', p)
        p = _TRAILING_ELLIPSIS_RE.sub('', p).strip()
        if p:
            cleaned.append(p)

    out = []
    i = 0
    while i < len(cleaned):
        cur = cleaned[i]
        nxt = cleaned[i + 1] if i + 1 < len(cleaned) else None
        if nxt is not None and _looks_like_initials_blob(nxt) and not _looks_like_initials_blob(cur):
            out.append(f'{nxt} {cur}')  # normalize to "Initials Surname" order
            i += 2
        else:
            out.append(cur)
            i += 1
    return out


def parse_name(piece: str):
    """(first_initial, surname) for one author-name piece, both possibly
    '' when unparseable. Tokenizes via _ALL_NAME_TOKEN_RE (keeps
    single-letter tokens -- see its own comment), drops a leading
    honorific token so it's never mistaken for a given-name initial,
    takes the LAST remaining token as the surname, and the first LETTER
    of the FIRST remaining token as the first initial -- this also
    covers a compressed multi-initials blob ("AB Hassanat" -> initial
    'a', "MI Krichen" -> initial 'm'), since only its first letter is
    ever used. '' when only one usable token remains (a bare surname, no
    given-name evidence at all to form an initial from)."""
    toks = [t for t in _ALL_NAME_TOKEN_RE.findall(normalize_author(piece))
            if not _HONORIFIC_RE.match(t)]
    if not toks:
        return '', ''
    if len(toks) == 1:
        return '', toks[0]
    surname = toks[-1]
    first_initial = toks[0][0]
    return first_initial, surname


def _dedup_preserve_order(items) -> list:
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def author_lists_overlap(our_raw: Optional[str], their_names: Sequence[str]) -> bool:
    """Rule 3 of the shared DOI-identity match: co-author overlap on the
    WHOLE author list, not just one member. `our_raw` is a combined raw
    author-list string (see split_author_list()); `their_names` is a
    sequence of full name strings from the DOI's real authorships.

    A match between one of our names and one of theirs requires the SAME
    normalized surname AND the SAME first initial (a name with no
    parseable initial on either side only matches another name that also
    has none -- it never silently matches a name that DOES carry a real
    initial, which would ignore genuine given-name evidence).

    Each side is deduplicated by (initial, surname) BEFORE the overlap
    and list-length math below (2026-12-08 hotfix): `our_raw` routinely
    combines more than one evidence source for the SAME real author
    (e.g. their Scholar-credited AuthorNameRaw string AND their linked
    Users profile name) -- without dedup, that one real person inflates
    `len(ours)`, pushing the required-overlap threshold up without adding
    any genuine signal.

    Overlap required: >= 50% of the SHORTER (deduplicated) list AND >= 2
    matches -- UNLESS the shorter list has exactly one name, in which
    case that one name must itself match (>= 1 match), since ">= 2
    matches" is structurally unreachable with only one name on that side.

    Missing evidence on either side (empty/unparseable list) is NO
    MATCH, never agreement."""
    ours = _dedup_preserve_order(
        t for t in (parse_name(p) for p in split_author_list(our_raw)) if t[1])
    theirs = _dedup_preserve_order(
        t for t in (parse_name(n) for n in (their_names or []) if n) if t[1])
    if not ours or not theirs:
        return False

    overlap = len(set(ours) & set(theirs))
    shorter_len = min(len(ours), len(theirs))
    if shorter_len == 1:
        return overlap >= 1
    return overlap >= 2 and (overlap / shorter_len) >= 0.5


def doi_identity_match(our_title: Optional[str], our_year, our_authors_raw: Optional[str],
                        candidate_title: Optional[str], candidate_year,
                        candidate_names: Sequence[str]) -> bool:
    """The single shared "does this DOI genuinely belong to this paper"
    decision -- ALL THREE legs (title, year, author overlap) must pass.
    `our_year`/`candidate_year` may be an int or a numeric string; either
    being None/unparseable fails the year leg (never treated as
    agreement). `candidate_names` is a sequence of full name strings
    (e.g. OpenAlex authorships' display_name, or Crossref's "given
    family" joined) -- NOT just surnames, since author_lists_overlap()
    needs the given-name initial too."""
    if title_token_jaccard(our_title, candidate_title) < TITLE_JACCARD_MIN:
        return False
    try:
        if our_year is None or candidate_year is None:
            return False
        if abs(int(our_year) - int(candidate_year)) > YEAR_DIFF_MAX:
            return False
    except (TypeError, ValueError):
        return False
    return author_lists_overlap(our_authors_raw, candidate_names)
