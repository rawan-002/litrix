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
    from .normalize import name_tokens, title_token_jaccard
except ImportError:  # pragma: no cover -- direct script/top-level import
    # (e.g. tests/test_identity_match.py, which puts this file's own
    # directory on sys.path and imports it as a bare top-level module,
    # same convention as resolver.py's own fallback import.)
    from normalize import name_tokens, title_token_jaccard  # type: ignore[no-redef]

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


def split_author_list(raw: Optional[str]) -> list:
    """Split a combined, possibly-unsplit raw author-list string (comma-
    or pipe-separated -- e.g. Authors.AuthorNameRaw straight off the
    Scholar scraper, or several such strings concatenated) into per-
    author pieces: strips a leading ordinal/numbering prefix, strips a
    trailing truncation ellipsis, and drops a bare truncation marker
    entirely -- it is not a real author, and the overlap rule below only
    ever judges the names it actually has (never assumes the list would
    have been longer, or shorter, than what's present)."""
    if not raw:
        return []
    out = []
    for piece in re.split(r'[,|]', raw):
        p = piece.strip()
        if not p or _TRUNCATION_RE.match(p):
            continue
        p = _LEADING_NUMBERING_RE.sub('', p)
        p = _TRAILING_ELLIPSIS_RE.sub('', p).strip()
        if p:
            out.append(p)
    return out


def parse_name(piece: str):
    """(first_initial, surname) for one author-name piece, both possibly
    '' when unparseable. Tokenizes via name_tokens() (the same
    alphabetic-run rule author_surname() uses), drops a leading honorific
    token so it's never mistaken for a given-name initial, takes the
    LAST remaining token as the surname, and the first LETTER of the
    FIRST remaining token as the first initial -- '' when only one usable
    token remains (a bare surname, no given-name evidence to form an
    initial from -- e.g. a Scholar piece truncated to a single initial
    too short for name_tokens()'s own >=2-char token rule)."""
    toks = [t for t in name_tokens(piece) if not _HONORIFIC_RE.match(t)]
    if not toks:
        return '', ''
    surname = toks[-1]
    first_initial = toks[0][0] if len(toks) >= 2 else ''
    return first_initial, surname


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

    Overlap required: >= 50% of the SHORTER list (by author count) AND
    >= 2 matches -- UNLESS the shorter list has exactly one name, in
    which case that one name must itself match (>= 1 match), since ">= 2
    matches" is structurally unreachable with only one name on that side.

    Missing evidence on either side (empty/unparseable list) is NO
    MATCH, never agreement."""
    ours = [t for t in (parse_name(p) for p in split_author_list(our_raw)) if t[1]]
    theirs = [t for t in (parse_name(n) for n in (their_names or []) if n) if t[1]]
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
