"""Shared "is this DOI a part of an already-counted AUTHORED book" detector
for ingestion (scrapers/scholar.py, scrapers/orcid.py) and for the read-only
book_split_audit.py review script.

Policy (2026-12-11): an AUTHORED book (monograph) counts ONCE as one
output; its chapters/parts are not separate outputs. Chapters of an EDITED
volume count for their own chapter authors only -- editors get no chapter
credit (see PaperID 5518, reports/manual_review_5518_7627_2026-12-10.md,
and generate_editor_not_author_audit.py). References/Background/
Conclusion/front/back matter never count, authored or edited.

Unlike preprint_filter.py (fully network- and DB-free, because the scraper
already has every fact it needs in hand), this module genuinely needs new
evidence a scraper doesn't already have: whether a sibling book row exists
for this DOI, whether the researcher being ingested is already linked to
it, and Crossref's own opinion on who authored it. Split into three kinds
of helper so each stays as testable as its nature allows:
  - book_stem_candidates()                 -- pure, no I/O.
  - find_counted_book()/researcher_is_book_author()/fetch_researcher_
    display_name() -- DB only (caller supplies the cursor, same pattern
    as the rest of this write path -- this module never opens its own
    connection).
  - fetch_crossref_work()                   -- network.
  - crossref_names()/book_authored_by_researcher() -- pure, given
    already-fetched data.
  - should_auto_exclude_book_part()         -- pure shape re-check.

Ingestion call shape (see scrapers/scholar.py / scrapers/orcid.py for the
actual wiring), ALL of which must hold before stamping:
  1. find_counted_book(cur, doi) finds an existing, non-excluded
     ResearchPaper row whose own DOI is one of doi's book_stem_
     candidates() -- i.e. doi really looks like a chapter/part of it.
     Deliberately does NOT require "VenueType" = 'Book' -- see that
     function's own docstring.
  2. researcher_is_book_author(cur, book_paper_id, user_id) -- the
     researcher this paper is being attributed to is ALREADY a confirmed
     ("Authors"."UserID") author of the book record itself. Deterministic
     linkage only, per the project's "deterministic identifiers only for
     attribution" rule -- never a name match at this step.
  3. book_authored_by_researcher(fetch_crossref_work(book_doi),
     researcher_display_name) -- Crossref's OWN author list for the book
     (not its editor list) also names this researcher. Required in
     addition to step 2, not instead of it: step 2 alone isn't sufficient
     evidence, because a Scholar scrape can mis-attribute a book's
     EDITORS as its "authors" in our own Authors table too (the exact
     5518 shape) -- Crossref's author/editor split is independent
     corroborating evidence, not just a duplicate of our own data.
Only when all three hold does the caller stamp
ExcludedReason='part_of_counted_book'.
"""
import os
import re

import requests

from analytics.display_name import resolve_display_name
from doi_pipeline.identity_match import name_in_list
from doi_pipeline.normalize import normalize_doi

CROSSREF_REQUEST_TIMEOUT = 15


def _crossref_user_agent():
    """Polite User-Agent with a mailto token, read from the environment at
    call time -- NEVER a hardcoded email (same convention
    audit_doi_identity_network.crossref_user_agent() uses; duplicated
    rather than imported since that module is a one-off read-only audit
    script and this one is a production write-path dependency -- the two
    should not be coupled)."""
    contact_email = os.environ.get('LITRIX_CONTACT_EMAIL')
    if contact_email:
        return f'Litrix-BookPartExclusion/1.0 (mailto:{contact_email})'
    return 'Litrix-BookPartExclusion/1.0'

# Trailing chapter/part-suffix shapes recognized on a book-chapter DOI,
# each tagged with its kind. 2026-12-11 addendum added '.fmatter'/
# '.bmatter' (front/back matter) after the SCADA Security regression
# (10.1002/9781119606383 -- book 5593, parts 5599/5602/5603/5606/5607
# numbered chapters, 7880/7882/7883 References/Conclusion/Background)
# showed the original 4 shapes alone weren't enough to catch every part.
# 'chapter'/'generic' are real content chapters; 'references'/
# 'front_matter'/'back_matter' are filler that never counts as its own
# output regardless of whether the book is authored or edited (see
# book_split_audit.py, which is the caller that actually needs this
# authored-vs-filler distinction -- ingestion doesn't).
# A match here is NOT proof on its own -- see book_stem_candidates()'s
# own docstring: the caller must confirm the resulting stem is an
# EXISTING sibling DOI before treating it as a real book relationship.
_PART_SUFFIX_PATTERNS = (
    (re.compile(r'^(?P<stem>.+)\.ch\d+$', re.IGNORECASE), 'chapter'),
    (re.compile(r'^(?P<stem>.+)\.refs$', re.IGNORECASE), 'references'),
    (re.compile(r'^(?P<stem>.+)\.fmatter$', re.IGNORECASE), 'front_matter'),
    (re.compile(r'^(?P<stem>.+)\.bmatter$', re.IGNORECASE), 'back_matter'),
    (re.compile(r'^(?P<stem>.+)_\d+$'), 'generic'),
    (re.compile(r'^(?P<stem>.+)-\d+$'), 'generic'),
)


def book_stem_candidates_with_kind(doi):
    """[(stem, kind), ...] for `doi`'s own trailing chapter/part-suffix
    shape -- kind is 'chapter' | 'references' | 'front_matter' |
    'back_matter' | 'generic' (see _PART_SUFFIX_PATTERNS). Pure string
    matching, no DB/network -- deliberately permissive (a bare trailing
    "_N"/"-N" is common on DOIs that have NOTHING to do with a book)
    because the real safety check is the CALLER's: a candidate only means
    something once it's confirmed to equal another paper's own, already-
    present, full DOI. [] (never None) when `doi` doesn't match any
    recognized suffix shape."""
    normalized = normalize_doi(doi)
    if not normalized:
        return []
    candidates = []
    seen_stems = set()
    for pattern, kind in _PART_SUFFIX_PATTERNS:
        m = pattern.match(normalized)
        if m:
            stem = m.group('stem')
            if stem not in seen_stems:
                seen_stems.add(stem)
                candidates.append((stem, kind))
    return candidates


def book_stem_candidates(doi):
    """Bare stems from book_stem_candidates_with_kind() -- kept for
    callers (ingestion, existing tests) that only need the stem, not
    which suffix shape produced it."""
    return [stem for stem, _kind in book_stem_candidates_with_kind(doi)]


def find_counted_book(cur, doi):
    """(book_doi, book_paper_id) for an existing, non-excluded
    ResearchPaper row whose own DOI equals one of `doi`'s book_stem_
    candidates(); (None, None) if no such row exists.

    2026-12-11: deliberately does NOT require "VenueType" = 'Book' --
    book_split_audit.py's real-data review found the SCADA Security book
    itself (PaperID 5593) carries no 'Book' VenueType at all, so that
    filter would make this ingestion-time check blind to exactly the
    books it most needs to recognize. The exact-DOI-match requirement
    (the stem must equal another row's own, already-present, full DOI)
    is the real safety net, same as book_stem_candidates()'s own
    docstring explains -- not the row's classification.

    Caller supplies the cursor -- this module never opens its own
    connection, same convention as the rest of the ingestion write path."""
    candidates = book_stem_candidates(doi)
    if not candidates:
        return None, None
    cur.execute('''
        SELECT "DOI", "PaperID" FROM "ResearchPaper"
        WHERE "ExcludedReason" IS NULL
          AND "DOI" IS NOT NULL AND LOWER("DOI") = ANY(%s)
        LIMIT 1
    ''', ([c.lower() for c in candidates],))
    row = cur.fetchone()
    return (row[0], row[1]) if row else (None, None)


def researcher_is_book_author(cur, book_paper_id, user_id):
    """Deterministic check: is `user_id` already a linked Author of
    `book_paper_id` in OUR database ("Authors"."UserID")? Never a name
    match -- consistent with the project's "deterministic identifiers
    only for cross-attribution" rule. False for any missing input."""
    if not book_paper_id or not user_id:
        return False
    cur.execute('SELECT 1 FROM "Authors" WHERE "PaperID" = %s AND "UserID" = %s LIMIT 1',
                (book_paper_id, user_id))
    return cur.fetchone() is not None


def fetch_researcher_display_name(cur, user_id):
    """The same ScholarDisplayName -> FirstName+LastName chain used
    everywhere else in the app (analytics.display_name.resolve_display_
    name), for one UserID. None if the user doesn't exist or has no
    usable name."""
    if not user_id:
        return None
    cur.execute('SELECT "ScholarDisplayName", "FirstName", "LastName" FROM "Users" WHERE "UserID" = %s',
                (user_id,))
    row = cur.fetchone()
    if not row:
        return None
    return resolve_display_name(row[0], row[1], row[2])


def fetch_crossref_work(doi):
    """Read-only Crossref lookup BY DOI. Returns the raw 'message' dict,
    or None on any failure (non-200, timeout, malformed JSON, no DOI) --
    same never-crash convention as audit_doi_identity_network.
    fetch_crossref_fallback() / generate_editor_not_author_audit.
    fetch_crossref_work()."""
    if not doi:
        return None
    try:
        resp = requests.get(
            f'https://api.crossref.org/works/{doi}',
            headers={'User-Agent': _crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        return (resp.json() or {}).get('message') or None
    except Exception:
        return None


def crossref_names(item, field='author'):
    """Full "given family" strings from a Crossref work's `field` list
    ('author' or 'editor'). [] when absent/malformed/item is None."""
    if not item:
        return []
    names = []
    for a in (item.get(field) or []):
        full = ' '.join(p for p in (a.get('given'), a.get('family')) if p).strip()
        if full:
            names.append(full)
    return names


def book_authored_by_researcher(book_crossref_item, researcher_display_name):
    """True iff the book's own Crossref 'author' field (NOT 'editor')
    names this researcher. Pure given already-fetched data -- the
    corroborating-evidence leg described in the module docstring; never
    treats editor-only credit as authorship."""
    if not researcher_display_name or not book_crossref_item:
        return False
    return name_in_list(researcher_display_name, crossref_names(book_crossref_item, 'author'))


def should_auto_exclude_book_part(doi, book_doi):
    """Pure shape re-check: does `doi` actually match one of `book_doi`'s
    recognized chapter/part-suffix shapes? Defense-in-depth re-
    verification for a caller that already obtained book_doi from
    find_counted_book() (which performed the same check against the DB) --
    guards against a caller accidentally passing an unrelated book_doi."""
    if not doi or not book_doi:
        return False
    normalized_book_doi = normalize_doi(book_doi)
    return normalized_book_doi is not None and normalized_book_doi in book_stem_candidates(doi)
