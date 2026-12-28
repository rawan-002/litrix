"""Shared "is this DOI a part of an already-counted AUTHORED book" detector
for ingestion (scrapers/scholar.py, scrapers/orcid.py) and for the read-only
book_split_audit.py review script.

Policy (2026-12-11): an AUTHORED book (monograph) counts ONCE as one
output; its chapters/parts are not separate outputs. Chapters of an EDITED
volume count for their own chapter authors only -- editors get no chapter
credit (see PaperID 5518, reports/manual_review_5518_7627_2026-12-10.md,
and generate_editor_not_author_audit.py). References/Background/
Conclusion/front/back matter never count, authored or edited.

The importers call judge_new_paper() (or apply_to_new_paper()) once, when they
insert a NEW paper; stored papers are never judged again. It decides like the
2026-12-11 audit (book_split_audit.py), with the same classify_book_authorship():

  A part of a stored book        the book is counted (official, not excluded) and
                                 AUTHORED -> 'part_of_counted_book'
                                 EDITED -> the chapter counts
  A whole book or proceedings    the member is in Crossref's editor list and not in
                                 its author list -> 'editor_not_author'
                                 the member wrote the book -> it counts
  Anything the source does not say clearly goes to Author Reconciliation
  (author_linking.BOOK_REASONS): stored, not linked, not official.

Crossref's author field alone is not proof that someone wrote a book: publishers
also put editors there (the parent book of PaperID 5518). So a few chapters are
compared too: different author teams mean an edited book.
"""
import os
import re
from collections import namedtuple

import requests

import crossref_dates
from analytics.display_name import resolve_display_name
from author_linking import BOOK_PART_UNCLEAR, BOOK_ROLE_UNCLEAR
from doi_pipeline.identity_match import author_name_lists_overlap, name_in_list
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


def find_counted_book(cur, doi, tenant_id, parent_doi=None):
    """(book_doi, book_paper_id) of the counted book `doi` is a part of, by the
    shape of the DOI or by Crossref's own link to the book (parent_doi), else
    (None, None). Counted: official and not excluded, so a part never disappears
    for a book that is not in the numbers itself.

    2026-12-11: deliberately does NOT require "VenueType" = 'Book' --
    book_split_audit.py's real-data review found the SCADA Security book
    itself (PaperID 5593) carries no 'Book' VenueType at all. The exact-DOI-
    match requirement is the real safety net, see book_stem_candidates().

    Caller supplies the cursor -- this module never opens its own
    connection, same convention as the rest of the ingestion write path."""
    candidates = book_stem_candidates(doi) + ([parent_doi] if parent_doi else [])
    if not candidates:
        return None, None
    cur.execute('''
        SELECT "DOI", "PaperID" FROM "ResearchPaper"
        WHERE "TenantID" = %s AND "ExcludedReason" IS NULL AND "AffiliationVerified" = TRUE
          AND LOWER("DOI") = ANY(%s)
        ORDER BY "PaperID" LIMIT 1
    ''', (tenant_id, candidates))
    return cur.fetchone() or (None, None)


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


def first_isbn(item):
    """First ISBN string from a Crossref work's 'ISBN' list, normalized
    (digits/letters only, uppercased) -- None if absent/empty."""
    if not item:
        return None
    for isbn in (item.get('ISBN') or []):
        cleaned = ''.join(c for c in str(isbn).upper() if c.isalnum())
        if cleaned:
            return cleaned
    return None


def parent_doi_or_isbn(item):
    """(parent_doi, parent_isbn) via relation.is-part-of / ISBN on a
    chapter's own Crossref record. Either may be None."""
    if not item:
        return None, None
    parent_doi = None
    for rel in (item.get('relation') or {}).get('is-part-of') or []:
        if rel.get('id-type') == 'doi' and rel.get('id'):
            normalized = normalize_doi(rel['id'])
            if normalized:
                parent_doi = normalized
                break
    return parent_doi, first_isbn(item)


def chapter_author_sets_diverge(chapter_author_lists):
    """Pure (no I/O). True iff two or more TRUE CHAPTER parts (never
    filler) have Crossref author lists that do NOT overlap each other
    (author_name_lists_overlap()) -- different chapters written by
    different, unrelated author teams, independent of anything Crossref
    says at the book level. Needs at least 2 non-empty chapter author
    lists to say anything; fewer is never evidence either way. This is
    the PaperID 3936 (IGI Global) shape: chapter 3995's authors
    (Alahmadi/Alwajeeh/Mohanan/Budiarto) share only the common editor
    with chapter 4296's (Alharthi/Alzahrani/Aldmour/Stiawan/Pasha/
    Budiarto) -- clearly two different author teams."""
    non_empty = [names for names in chapter_author_lists if names]
    for i in range(len(non_empty)):
        for j in range(i + 1, len(non_empty)):
            if not author_name_lists_overlap(non_empty[i], non_empty[j]):
                return True
    return False


def classify_book_authorship(book_item, chapter_author_lists):
    """Pure (no I/O). book_item: Crossref work dict for the book-level
    DOI, or None if unresolved. chapter_author_lists: list of Crossref
    author-name lists, one per TRUE CHAPTER part (never filler) whose own
    Crossref lookup succeeded (possibly an empty list when that lookup
    returned no usable author field).

    2026-12-12 fix for PaperID 3936 (IGI Global, 10.4018/978-1-5225-2799-2):
    the prior version returned AUTHORED whenever the book's own Crossref
    'author' field was merely non-empty, WITHOUT checking 'editor' first
    -- 3936 has an 'editor' field (Budiarto) AND a non-empty 'author'
    field, so it reached "has_author -> AUTHORED" without ever being
    classified EDITED, even though Budiarto is only ever an editor.
    Priority now:
      1. Crossref's own 'editor' field non-empty -> EDITED, REGARDLESS of
         'type' or anything else -- an edited volume is never relabeled
         AUTHORED just because its work type is ambiguous (e.g. plain
         'book' instead of 'edited-book').
      2. Two or more TRUE chapters have non-overlapping author sets
         (chapter_author_sets_diverge()) -> EDITED -- strong internal
         evidence of an edited volume even when Crossref's own editor
         field is empty/missing.
      3. 'type' == 'monograph' -> AUTHORED.
      4. No editors (guaranteed by this point) AND every chapter whose
         author list is non-empty overlaps the book's own 'author' field
         -> AUTHORED (vacuously true with zero resolvable chapters, e.g.
         PaperID 5595's standalone-book shape -- Adil Fahad is in the
         book's own author list and there are no chapters to contradict
         it). Requires the book's own 'author' field to be non-empty --
         never guessed when Crossref gave nothing to compare against.
      5. Otherwise -> UNKNOWN."""
    book_editor_names = crossref_names(book_item, 'editor') if book_item else []
    if book_editor_names:
        return 'EDITED'
    if chapter_author_sets_diverge(chapter_author_lists):
        return 'EDITED'
    if book_item and (book_item.get('type') or '').lower() == 'monograph':
        return 'AUTHORED'
    book_author_names = crossref_names(book_item, 'author') if book_item else []
    non_empty_chapters = [names for names in chapter_author_lists if names]
    if book_author_names and all(
            author_name_lists_overlap(names, book_author_names) for names in non_empty_chapters):
        return 'AUTHORED'
    return 'UNKNOWN'


# ---------------------------------------------------------------------------
# The decision for a paper that is being inserted
# ---------------------------------------------------------------------------

PART_OF_COUNTED_BOOK, EDITOR_NOT_AUTHOR = 'part_of_counted_book', 'editor_not_author'
BOOK_TYPES = frozenset({'book', 'edited-book', 'monograph', 'reference-book', 'proceedings', 'book-set'})
EDITED_TYPES = frozenset({'edited-book', 'proceedings'})
SAMPLED_CHAPTERS, MAX_CHAPTER_LOOKUPS = 3, 5

# excluded: the "ExcludedReason" to store. review: a key of author_linking.BOOK_REASONS.
BookVerdict = namedtuple('BookVerdict', 'excluded review', defaults=(None, None))
COUNTS = BookVerdict()


def _authorship(book_item, *chapters, work):
    """AUTHORED, EDITED or UNKNOWN. `chapters`: author lists already known."""
    if crossref_names(book_item, 'editor') or book_item.get('type') in EDITED_TYPES:
        return 'EDITED'
    names, looked_up = [c for c in chapters if c], 0
    for rel in (book_item.get('relation') or {}).get('has-part') or []:
        if len(names) >= SAMPLED_CHAPTERS or looked_up >= MAX_CHAPTER_LOOKUPS:
            break
        if rel.get('id-type') == 'doi' and rel.get('id'):
            looked_up += 1
            found = crossref_names(work(rel['id']), 'author')
            if found:
                names.append(found)
    # The book's own authors are compared too: a chapter by other people is not
    # a part of an authored book, also when Crossref calls the book a monograph.
    return classify_book_authorship(book_item, names + [crossref_names(book_item, 'author')])


def _judge_whole_book(item, name, work):
    is_author = bool(name) and name_in_list(name, crossref_names(item, 'author'))
    is_editor = bool(name) and name_in_list(name, crossref_names(item, 'editor'))
    if is_editor and not is_author:
        return BookVerdict(excluded=EDITOR_NOT_AUTHOR)
    if is_author and _authorship(item, work=work) == 'AUTHORED':
        return COUNTS
    return BookVerdict(review=BOOK_ROLE_UNCLEAR)


def judge_new_paper(cur, doi, user_id, tenant_id, openalex_type=None, work=None):
    """BookVerdict for a paper that is about to be inserted for this member.
    Reads only. openalex_type: used when Crossref has no type for the work.
    work: another source of Crossref-shaped works than Crossref, by DOI."""
    work = work or crossref_dates.work
    doi = normalize_doi(doi)
    item = work(doi) or {}
    kind = item.get('type')
    if kind in BOOK_TYPES or (openalex_type == 'book' and kind in (None, 'other')):
        return _judge_whole_book(item, fetch_researcher_display_name(cur, user_id), work)
    book_doi, book_id = find_counted_book(cur, doi, tenant_id, parent_doi_or_isbn(item)[0])
    if not book_id:
        return COUNTS
    book = work(book_doi)
    if not book:
        # A bare "-1" at the end of a DOI is common outside books too.
        chapter = (kind or openalex_type or '').startswith('book-') or any(
            k != 'generic' for _stem, k in book_stem_candidates_with_kind(doi))
        return BookVerdict(review=BOOK_PART_UNCLEAR) if chapter else COUNTS
    if book.get('type') not in BOOK_TYPES:
        return COUNTS
    authorship = _authorship(book, crossref_names(item, 'author'), work=work)
    if authorship == 'EDITED':
        return COUNTS
    if authorship == 'AUTHORED' and (
            researcher_is_book_author(cur, book_id, user_id)
            or book_authored_by_researcher(book, fetch_researcher_display_name(cur, user_id))):
        return BookVerdict(excluded=PART_OF_COUNTED_BOOK)
    return BookVerdict(review=BOOK_PART_UNCLEAR)


def tell(verdict, title, doi):
    """One line for the run's output, nothing for a paper that counts."""
    if verdict.excluded:
        print(f"  auto-excluded ({verdict.excluded}): {title[:80]!r} (DOI {doi})")
    elif verdict.review:
        print(f"  book, needs review (not auto-excluded): {title[:80]!r} (DOI {doi})")


def apply_to_new_paper(cur, paper_id, user_id, openalex_type=None):
    """For the scripts that know the DOI only after the insert: judge the paper
    and store the exclusion. An exclusion it already has stays. Returns the
    review reason, or None."""
    cur.execute('SELECT "Title", "DOI", "TenantID", "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID" = %s',
                (paper_id,))
    title, doi, tenant_id, excluded = cur.fetchone()
    if excluded:
        return None
    verdict = judge_new_paper(cur, doi, user_id, tenant_id, openalex_type)
    if verdict.excluded:
        cur.execute('UPDATE "ResearchPaper" SET "ExcludedReason" = %s, "ExcludedAt" = NOW() WHERE "PaperID" = %s',
                    (verdict.excluded, paper_id))
    tell(verdict, title, doi)
    return verdict.review
