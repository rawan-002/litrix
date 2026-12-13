"""Read-only book/chapter-split audit, v2 (2026-12-11). NO writes anywhere.

Policy decision: an AUTHORED book (monograph) counts ONCE as one output;
its chapters and parts are not separate outputs. Chapters in EDITED
volumes count for their own chapter authors only (editors get no chapter
credit -- see PaperID 5518, reports/manual_review_5518_7627_2026-12-10.md,
generate_editor_not_author_audit.py). References/Background/Conclusion/
front/back matter never count, authored or edited.

v1 of this script scoped the whole audit to "VenueType" IN ('Book',
'BookChapter') -- wrong: the real SCADA Security book (PaperID 5593,
10.1002/9781119606383) and three of its own parts (7880 REFERENCES, 7882
Conclusion, 7883 Background) carry NEITHER VenueType, so v1 reported
"book record missing" with only 5 of 8 real parts. v2 drops that filter
entirely: every "ResearchPaper" row (ExcludedReason IS NULL, DOI present)
is a candidate, on BOTH sides (as a potential book OR a potential part) --
VenueType is no longer load-bearing for scope, only used afterward as one
of two signals for "this specific row is worth reviewing as a standalone
book" (see STANDALONE BOOK SEEDING below).

Grouping ("parent book"), in order:
  1. DOI-stem match (book_part_exclusion.book_stem_candidates_with_kind()
     -- Wiley's ".chN", ".refs", ".fmatter", ".bmatter", generic trailing
     "_N"/"-N", each tagged with its kind): strip the shape from a
     candidate row's own DOI and check whether the resulting stem is
     ANOTHER row's own, already-present DOI, regardless of either row's
     VenueType. The safety net is exactly that exact-match requirement --
     a coincidental stem collision with an unrelated DOI is vanishingly
     unlikely. Cheap (no network) -- tried for EVERY row whose DOI has
     any recognized suffix shape. This is how the SCADA Security example
     groups fully once the VenueType filter is gone: book 5593's own DOI
     is the stem every one of 5599/5602/5603/5606/5607/7880/7882/7883's
     own DOI strips down to.
  2. Crossref relation.is-part-of / ISBN: for a candidate whose stem-match
     found no sibling in our DB, AND whose matched suffix is a "strong"
     book-shape (.chN/.refs/.fmatter/.bmatter -- NOT a bare generic
     "_N"/"-N", which is common on DOIs that have nothing to do with a
     book and isn't worth a network call on its own), fetch the row's own
     Crossref record and follow relation.is-part-of to the parent DOI (or
     fall back to the row's own ISBN list) -- bucket every such row
     sharing that same resolved parent key together, even with no book
     PaperID backing it ("book record missing" for that group). A
     generic-only match with no local sibling is left alone entirely --
     not even a network call -- rather than guessed at.
  3. Still unresolved (strong-shaped DOI, no sibling, Crossref gave
     nothing usable either) -> its own singleton group, manual review.

NOTE on books already excluded as editor_not_author (3936, 5399, 5526 as
of 2026-12-12): fetch_doid_researchpaper_rows()'s WHERE "ExcludedReason"
IS NULL means an excluded book row simply never enters `by_doi` at all,
so its chapters' stem-match finds no sibling and resolves to "book
record missing" with book_row=None -- the exclusions CSV never fires for
them (its gate requires a present, AffiliationVerified=TRUE book_row).
Their chapters are therefore correctly left alone ("still counted"), not
because of any special-case code, but because an excluded book is
structurally invisible to this audit the same way it would be to any
other paper.

STANDALONE BOOK SEEDING: a row with "VenueType" = 'Book' that never ends
up as anyone's book_row through grouping (meaning it has no parts in our
DB at all) is still added as its own 0-part group -- this is the only
place VenueType is still used, because nothing else points a fully
standalone, un-chaptered book out otherwise (5526/5595/5399 in the
addendum's "Review list" are exactly this shape).

Authorship per group (AUTHORED / EDITED / UNKNOWN), in priority order
(see classify_book_authorship()'s own docstring for the full 2026-12-12
fix history -- PaperID 3936/IGI Global was misclassified AUTHORED
because the prior version checked the book's own 'author' field before
checking 'editor', so an edited volume that ALSO happens to carry a
non-empty 'author' field at the book level slipped through):
  1. Crossref's own 'editor' field for the book-level DOI non-empty ->
     EDITED, REGARDLESS of 'type' or anything else.
  2. Otherwise, two or more TRUE CHAPTER parts (kind 'chapter'/'generic'
     -- filler is always excluded from this, see below) have Crossref
     author lists that do NOT overlap EACH OTHER -> EDITED (different
     chapters, different unrelated author teams -- strong evidence of an
     edited volume even when Crossref's own editor field is empty).
  3. Otherwise, 'type' == 'monograph' -> AUTHORED.
  4. Otherwise, no editors (guaranteed by step 1) AND the book's own
     'author' field is non-empty AND every chapter whose own author list
     is non-empty overlaps it -> AUTHORED (vacuously true with zero
     resolvable chapters, e.g. PaperID 5595's standalone shape).
  5. Otherwise -> UNKNOWN -- never guessed from nothing.
Filler parts (references/front_matter/back_matter) are excluded from
step 2's chapter-vs-chapter comparison on purpose: a References/
Conclusion/Background section's own Crossref author metadata (when it
even exists) says nothing about who wrote the book's actual content.

STANDALONE BOOK EDITOR/AUTHOR REVIEW (item 2's second half): for every
group whose book_row is AffiliationVerified=TRUE, every OUR-DB-linked
researcher ("Authors") on that book PaperID is checked against Crossref's
own 'author' vs 'editor' list for the book. A researcher who appears ONLY
in the editor list (never the author list) is written to a SEPARATE,
NOT-APPLIED candidates CSV (book_editor_not_author_candidates_2026-12-11.
csv, ExcludedReason='editor_not_author') -- the same pattern as PaperID
5518's own fix, just applied at the book-record level instead of a
chapter level.

BOOK VERIFICATION FROM CHAPTERS (the addendum): a book whose own landing
page carries no affiliation data (5593's exact situation -- it stays
AffiliationVerified=PENDING/NULL forever if verified only directly) can
still be proposed for verification when EVERY one of its own TRUE
chapters (never filler) that is ITSELF AffiliationVerified=TRUE shares the
exact SAME, non-empty set of OUR-DB-linked author UserIDs -- i.e. the same
researcher(s) wrote every verified chapter of an AUTHORED book, which is
strong transitive evidence for the book record itself. Proposed only,
written to book_verify_from_chapters_2026-12-11.csv, never applied.

book_part_exclusions.csv (item 2/addendum, gated): every part of a group
where Authorship == 'AUTHORED' AND book_row is present AND book_row's OWN
"AffiliationVerified" is TRUE (the REAL, current flag -- NOT the proposed
verification above, which is a separate, independent proposal the user
reviews on its own). The SCADA group (5593, still PENDING) therefore
produces ZERO exclusion rows until 5593 is actually verified, either
directly or via book_verify_from_chapters's proposal being accepted.

KNOWN GAP (not fixed this round, flagged for a follow-up decision): the
blanket "references/front/back matter never count, authored OR edited"
rule is only enforced here for AUTHORED groups (via the gated exclusions
CSV above) -- an EDITED group's own filler parts are NOT auto-flagged for
exclusion, even though policy says they should never count either. Left
alone pending an explicit ask, since it's a materially different (not yet
requested) exclusion rule from "part_of_counted_book".

Outputs under reports/:
  book_split_audit_2026-12-11.csv -- one row per group.
  book_part_exclusions_2026-12-11.csv -- prepared, NOT applied.
  book_editor_not_author_candidates_2026-12-11.csv -- prepared, NOT applied.
  book_standalone_editor_author_review_2026-12-11.csv -- full review detail
    (every linked researcher x every AffiliationVerified=TRUE book record).
  book_verify_from_chapters_2026-12-11.csv -- proposed, NOT applied.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python book_split_audit.py
"""
import csv
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import setup_utf8_stdout, guard_host, resolve_host, _load_dotenv_once  # noqa: E402
from analytics.display_name import resolve_display_name  # noqa: E402
from doi_pipeline.identity_match import author_name_lists_overlap, name_in_list  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from book_part_exclusion import (  # noqa: E402
    book_stem_candidates_with_kind, crossref_names, fetch_crossref_work,
)

setup_utf8_stdout()

AUDIT_CSV_PATH = os.path.join('reports', 'book_split_audit_2026-12-11.csv')
EXCLUSIONS_CSV_PATH = os.path.join('reports', 'book_part_exclusions_2026-12-11.csv')
EDITOR_NOT_AUTHOR_CSV_PATH = os.path.join('reports', 'book_editor_not_author_candidates_2026-12-11.csv')
STANDALONE_REVIEW_CSV_PATH = os.path.join('reports', 'book_standalone_editor_author_review_2026-12-11.csv')
VERIFY_FROM_CHAPTERS_CSV_PATH = os.path.join('reports', 'book_verify_from_chapters_2026-12-11.csv')
CROSSREF_REQUEST_DELAY_SECONDS = 1.0

FILLER_KINDS = {'references', 'front_matter', 'back_matter'}
TRUE_CHAPTER_KINDS = {'chapter', 'generic'}
STRONG_KINDS = {'chapter', 'references', 'front_matter', 'back_matter'}


def fetch_doid_researchpaper_rows(conn):
    """EVERY ResearchPaper row with a DOI, ExcludedReason IS NULL --
    deliberately NOT scoped to any VenueType (see module docstring)."""
    sql = '''
        SELECT "PaperID", "DOI", "Title", "AffiliationVerified", "VenueType"
        FROM "ResearchPaper"
        WHERE "ExcludedReason" IS NULL
          AND "DOI" IS NOT NULL AND TRIM("DOI") <> ''
        ORDER BY "PaperID"
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        return cur.fetchall()


def count_book_rows_without_doi(conn):
    """FYI diagnostic only -- intentionally still scoped to the
    already-classified VenueType, since "every paper without a DOI" on
    its own says nothing about books specifically."""
    with conn.cursor() as cur:
        cur.execute('''
            SELECT COUNT(*) FROM "ResearchPaper"
            WHERE "ExcludedReason" IS NULL AND "VenueType" IN ('Book', 'BookChapter')
              AND ("DOI" IS NULL OR TRIM("DOI") = '')
        ''')
        return cur.fetchone()[0]


def fetch_authors_with_names(conn, paper_ids):
    """{PaperID: [(UserID, display_name_or_None), ...]} for every
    OUR-DB-linked ("Authors"."UserID") researcher on each of `paper_ids`,
    name resolved via the same ScholarDisplayName -> FirstName+LastName
    chain used everywhere else."""
    if not paper_ids:
        return {}
    sql = '''
        SELECT a."PaperID", a."UserID", u."ScholarDisplayName", u."FirstName", u."LastName"
        FROM "Authors" a
        JOIN "Users" u ON u."UserID" = a."UserID"
        WHERE a."PaperID" = ANY(%s) AND a."UserID" IS NOT NULL
        ORDER BY a."PaperID", a."AuthorOrder"
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (list(paper_ids),))
        rows = cur.fetchall()
    out = {}
    for r in rows:
        name = resolve_display_name(r['ScholarDisplayName'], r['FirstName'], r['LastName'])
        out.setdefault(r['PaperID'], []).append((r['UserID'], name))
    return out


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


def propose_book_verification_from_chapters(authorship, book_affiliation_verified, chapter_author_sets):
    """Pure (no I/O). chapter_author_sets: list of frozenset(UserID), one
    per TRUE chapter part that is itself AffiliationVerified=True (never
    filler, never an unverified or un-linked chapter). True iff the book
    should be PROPOSED for verification: it's AUTHORED, not already
    verified, and every verified true chapter shares the exact SAME
    non-empty author-UserID set -- the same researcher(s) wrote every one
    of them, strong transitive evidence used only because the book's own
    landing page may carry no affiliation data to verify directly (5593's
    situation)."""
    if authorship != 'AUTHORED' or book_affiliation_verified is True:
        return False
    non_empty = [s for s in chapter_author_sets if s]
    if not non_empty:
        return False
    first = non_empty[0]
    return all(s == first for s in non_empty)


def main():
    _load_dotenv_once()
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('ERROR: DATABASE_URL must be set (read-only; never falls back to Django settings).')
        sys.exit(1)
    guard_host(resolve_host(database_url))

    try:
        conn = psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    os.makedirs('reports', exist_ok=True)

    no_doi_count = count_book_rows_without_doi(conn)
    rows = fetch_doid_researchpaper_rows(conn)
    print(f'ResearchPaper rows with a DOI: {len(rows)}  |  '
          f'Book/BookChapter rows without DOI (FYI only): {no_doi_count}')

    by_doi = {}
    for r in rows:
        n = normalize_doi(r['DOI'])
        if n:
            by_doi[n] = r

    # ---- pass 1: stem-match, universal (cheap, no network) ----
    groups = {}  # group_key -> {'book_row': row_or_None, 'parts': [(row, kind), ...], 'key_source': str}
    strong_unresolved = []  # [(row, stems_with_kind), ...] -- worth a Crossref call
    for r in rows:
        stems_with_kind = book_stem_candidates_with_kind(r['DOI'])
        if not stems_with_kind:
            continue
        hit = None
        for stem, kind in stems_with_kind:
            sibling = by_doi.get(stem)
            if sibling and sibling['PaperID'] != r['PaperID']:
                hit = (stem, kind)
                break
        if hit:
            stem, kind = hit
            g = groups.setdefault(('doi-stem', stem), {
                'book_row': by_doi[stem], 'parts': [], 'key_source': 'doi-stem',
            })
            g['parts'].append((r, kind))
        elif {k for _, k in stems_with_kind} & STRONG_KINDS:
            strong_unresolved.append((r, stems_with_kind))
        # else: generic-only suffix with no local sibling -- not worth a
        # network call on what's very likely an unrelated numbered DOI.

    # ---- pass 2: Crossref relation.is-part-of / ISBN for strong-shaped leftovers ----
    crossref_cache = {}

    def crossref_for(doi):
        if doi not in crossref_cache:
            print(f'  looking up {doi} on Crossref...')
            crossref_cache[doi] = fetch_crossref_work(doi)
            time.sleep(CROSSREF_REQUEST_DELAY_SECONDS)
        return crossref_cache[doi]

    still_unresolved = []
    for r, stems_with_kind in strong_unresolved:
        item = crossref_for(r['DOI'])
        parent_doi, parent_isbn = parent_doi_or_isbn(item)
        key = ('doi', parent_doi) if parent_doi else (('isbn', parent_isbn) if parent_isbn else None)
        kind = next((k for _, k in stems_with_kind if k in STRONG_KINDS), 'generic')
        if key is None:
            still_unresolved.append((r, kind))
            continue
        if key not in groups:
            book_row = by_doi.get(parent_doi) if parent_doi else None
            groups[key] = {'book_row': book_row, 'parts': [], 'key_source': 'crossref-relation'}
        groups[key]['parts'].append((r, kind))

    for r, kind in still_unresolved:
        groups[('unresolved', r['PaperID'])] = {
            'book_row': None, 'parts': [(r, kind)], 'key_source': 'unresolved-parent-link',
        }

    # ---- standalone book seeding: a 'Book' row nobody's parts point to ----
    used_book_paper_ids = {g['book_row']['PaperID'] for g in groups.values() if g['book_row']}
    for b in rows:
        if b['VenueType'] == 'Book' and b['PaperID'] not in used_book_paper_ids:
            groups[('standalone-book', b['PaperID'])] = {
                'book_row': b, 'parts': [], 'key_source': 'standalone-book',
            }

    # ---- authorship classification per group ----
    audit_rows = []
    exclusion_rows = []
    group_info = {}  # key -> (book_row, parts) for later passes
    for key, g in groups.items():
        book_row = g['book_row']
        parts = g['parts']
        group_info[key] = (book_row, parts)
        if book_row:
            book_doi = book_row['DOI']
        elif key[0] == 'doi':
            book_doi = key[1]
        else:
            book_doi = None

        book_item = crossref_for(book_doi) if book_doi else None

        chapter_author_lists = []
        for p, kind in parts:
            if kind not in TRUE_CHAPTER_KINDS:
                continue  # filler never informs the authorship verdict
            p_item = crossref_for(p['DOI'])
            if p_item is not None:
                chapter_author_lists.append(crossref_names(p_item, 'author'))

        authorship = classify_book_authorship(book_item, chapter_author_lists)

        audit_rows.append({
            'GroupKeySource': g['key_source'],
            'BookPaperID': book_row['PaperID'] if book_row else '',
            'BookDOI': book_doi or '',
            'BookAffiliationVerified': book_row['AffiliationVerified'] if book_row else '',
            'BookRecordPresent': bool(book_row),
            'PartCount': len(parts),
            'Authorship': authorship,
            'PartPaperIDs': '; '.join(str(p['PaperID']) for p, _ in parts),
            'PartKinds': '; '.join(kind for _, kind in parts),
            'PartTitles': '; '.join((p['Title'] or '')[:60] for p, _ in parts),
            'PartAffiliationVerified': '; '.join(str(p['AffiliationVerified']) for p, _ in parts),
        })

        # book_part_exclusions: AUTHORED, book record present, AND the
        # book's REAL "AffiliationVerified" is TRUE (not the separate,
        # proposed-only verify-from-chapters below).
        if authorship == 'AUTHORED' and book_row and book_row['AffiliationVerified'] is True:
            for p, _kind in parts:
                exclusion_rows.append({
                    'PaperID': p['PaperID'], 'DOI': p['DOI'], 'Title': p['Title'],
                    'BookPaperID': book_row['PaperID'], 'ExcludedReason': 'part_of_counted_book',
                })

    audit_rows.sort(key=lambda r: (r['BookPaperID'] if isinstance(r['BookPaperID'], int) else 10**9))

    fieldnames = ['GroupKeySource', 'BookPaperID', 'BookDOI', 'BookAffiliationVerified',
                  'BookRecordPresent', 'PartCount', 'Authorship', 'PartPaperIDs', 'PartKinds',
                  'PartTitles', 'PartAffiliationVerified']
    with open(AUDIT_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(audit_rows)

    with open(EXCLUSIONS_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['PaperID', 'DOI', 'Title', 'BookPaperID', 'ExcludedReason'])
        w.writeheader()
        w.writerows(exclusion_rows)

    # ---- standalone book editor/author review + editor_not_author candidates ----
    verified_book_paper_ids = [
        bk['PaperID'] for bk, _parts in group_info.values()
        if bk and bk['AffiliationVerified'] is True
    ]
    authors_by_paper = fetch_authors_with_names(conn, verified_book_paper_ids)

    review_rows, editor_not_author_rows = [], []
    for key, (book_row, parts) in group_info.items():
        if not book_row or book_row['AffiliationVerified'] is not True:
            continue
        book_doi = book_row['DOI']
        book_item = crossref_for(book_doi)
        book_author_names = crossref_names(book_item, 'author')
        book_editor_names = crossref_names(book_item, 'editor')
        for user_id, name in authors_by_paper.get(book_row['PaperID'], []):
            if not name:
                continue
            in_author = name_in_list(name, book_author_names)
            in_editor = name_in_list(name, book_editor_names)
            review_rows.append({
                'BookPaperID': book_row['PaperID'], 'BookDOI': book_doi,
                'UserID': user_id, 'ResearcherName': name,
                'InCrossrefAuthorList': in_author, 'InCrossrefEditorList': in_editor,
            })
            if in_editor and not in_author:
                editor_not_author_rows.append({
                    'PaperID': book_row['PaperID'], 'UserID': user_id, 'ResearcherName': name,
                    'ExcludedReason': 'editor_not_author',
                })

    with open(STANDALONE_REVIEW_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['BookPaperID', 'BookDOI', 'UserID', 'ResearcherName',
                                          'InCrossrefAuthorList', 'InCrossrefEditorList'])
        w.writeheader()
        w.writerows(review_rows)

    with open(EDITOR_NOT_AUTHOR_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['PaperID', 'UserID', 'ResearcherName', 'ExcludedReason'])
        w.writeheader()
        w.writerows(editor_not_author_rows)

    # ---- book verification proposal from identically-authored verified chapters ----
    all_true_chapter_paper_ids = [
        p['PaperID'] for _bk, parts in group_info.values() for p, kind in parts
        if kind in TRUE_CHAPTER_KINDS and p['AffiliationVerified'] is True
    ]
    authors_by_chapter = fetch_authors_with_names(conn, all_true_chapter_paper_ids)
    conn.close()

    verify_rows = []
    for key, (book_row, parts) in group_info.items():
        if not book_row:
            continue
        audit_row = next(r for r in audit_rows if r['BookPaperID'] == book_row['PaperID'])
        chapter_author_sets = []
        basis_paper_ids = []
        for p, kind in parts:
            if kind not in TRUE_CHAPTER_KINDS or p['AffiliationVerified'] is not True:
                continue
            user_ids = frozenset(uid for uid, _name in authors_by_chapter.get(p['PaperID'], []))
            if user_ids:
                chapter_author_sets.append(user_ids)
                basis_paper_ids.append(p['PaperID'])
        if propose_book_verification_from_chapters(
                audit_row['Authorship'], book_row['AffiliationVerified'], chapter_author_sets):
            verify_rows.append({
                'BookPaperID': book_row['PaperID'], 'BookDOI': book_row['DOI'],
                'ProposedAffiliationVerified': True,
                'BasisChapterPaperIDs': '; '.join(str(x) for x in basis_paper_ids),
                'SharedAuthorUserIDs': '; '.join(str(x) for x in sorted(chapter_author_sets[0])),
                'Reason': 'verified_via_identical_chapter_authors',
            })

    with open(VERIFY_FROM_CHAPTERS_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=['BookPaperID', 'BookDOI', 'ProposedAffiliationVerified',
                                          'BasisChapterPaperIDs', 'SharedAuthorUserIDs', 'Reason'])
        w.writeheader()
        w.writerows(verify_rows)

    needs_book_record = [r for r in audit_rows if not r['BookRecordPresent'] and r['PartCount'] > 0]

    print(f'\nGroups: {len(audit_rows)}  |  AUTHORED: {sum(1 for r in audit_rows if r["Authorship"] == "AUTHORED")}'
          f'  |  EDITED: {sum(1 for r in audit_rows if r["Authorship"] == "EDITED")}'
          f'  |  UNKNOWN: {sum(1 for r in audit_rows if r["Authorship"] == "UNKNOWN")}')
    print(f'Groups needing a book record (parts exist, no book row): {len(needs_book_record)}')
    print(f'\n{AUDIT_CSV_PATH}: {len(audit_rows)} rows')
    print(f'{EXCLUSIONS_CSV_PATH} (prepared, NOT applied): {len(exclusion_rows)} rows')
    print(f'{STANDALONE_REVIEW_CSV_PATH}: {len(review_rows)} rows')
    print(f'{EDITOR_NOT_AUTHOR_CSV_PATH} (prepared, NOT applied): {len(editor_not_author_rows)} rows')
    print(f'{VERIFY_FROM_CHAPTERS_CSV_PATH} (proposed, NOT applied): {len(verify_rows)} rows')


if __name__ == '__main__':
    main()
