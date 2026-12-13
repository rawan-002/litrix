"""Read-only audit for the "book editor mistaken for chapter author" pattern
(2026-12-11) that PaperID 5518 turned out to be an instance of (see
reports/manual_review_5518_7627_2026-12-10.md): a book chapter's own
Crossref author list does NOT include our linked researcher, but the
parent book's Crossref record (relation.is-part-of) DOES list them -- the
researcher was actually an editor of the volume, not an author of this
specific chapter, and the scraper (ORCID/OpenAlex, which has no
chapter-vs-book distinction in its author-affiliation data) attached them
to the chapter anyway.

Scope: every "ResearchPaper" row already classified "VenueType" =
'BookChapter' (mark_book_venues.py / split_book_chapter_venues.py --
authoritative, no need to re-derive "is this a book chapter" from
Crossref here), with a DOI, not already excluded. For each such paper,
for each of its linked ("Authors"."UserID" IS NOT NULL) researchers:
  1. Fetch the chapter's own Crossref record; parse its "author" list.
  2. If the researcher's name does NOT (initial, surname) match any
     chapter author (doi_pipeline.identity_match.parse_name -- the same
     exact-initial+surname rule used by the shared DOI-identity check),
     follow relation.is-part-of to the parent book's DOI and fetch ITS
     Crossref record (which, for an edited volume with no separate
     "editor" field populated, commonly carries the editors under its
     OWN "author" field at the book level -- the exact 5518 shape).
  3. If the researcher's name matches an entry there -> candidate
     ('EDITOR_NOT_AUTHOR_CANDIDATE'). If the chapter has no resolvable
     parent link -> 'NO_PARENT_LINK_FOUND'. If they match neither list
     at all -> 'NOT_FOUND_ANYWHERE' (a different problem -- worth a human
     look, but not this specific pattern).
A researcher who DOES match the chapter's own author list is correctly
attributed and is NOT written to the output -- only non-matches are
candidates for review.

2026-12-11 fixes (first run produced false positives/negatives):
  - relation.is-part-of's "id" is sometimes a full resolver URL
    ("https://doi.org/10.1201/9781003649670"), not a bare DOI -- feeding
    that straight into the Crossref URL built a malformed request that
    always 404'd, so even PaperID 5518 itself came back
    'NOT_FOUND_ANYWHERE' instead of the correct 'EDITOR_NOT_AUTHOR_
    CANDIDATE'. Now normalized via doi_pipeline.normalize.normalize_doi()
    (already strips exactly this wrapper) before every Crossref call.
  - The researcher's name must come from the same display-name chain the
    rest of the app uses (analytics.display_name.resolve_display_name:
    ScholarDisplayName, else FirstName+LastName), not the per-paper
    AuthorNameRaw scrape -- AuthorNameRaw's comma-separated "Surname,
    Initial" shape (e.g. "Budiarto, A.") broke doi_pipeline.identity_
    match.parse_name()'s first/last-token assumption (it took "A" as the
    surname), producing a false EDITOR_NOT_AUTHOR_CANDIDATE for PaperID
    3995 even though Budiarto genuinely is a chapter author. Matching now
    tries BOTH the as-written and comma-swapped token order
    (parse_name_candidates()) on both sides of the comparison.

Makes NO writes anywhere. Output: reports/editor_not_author_audit_
candidates_2026-12-11.csv. A human reviews each row before any exclusion
CSV is written for it (the same approval step that produced reports/
editor_not_author_exclusion_2026-12-11.csv for 5518 itself).

Also runs a small, separate, read-only data-quality check (no relation to
the chapter/editor pattern above, just convenient to surface here): some
"Users" rows have a ScholarDisplayName that looks like an entire author
list rather than one person's name (e.g. a scrape bug that stored a
paper's whole citation-string author field as if it were the researcher's
own name). Lists candidates to reports/users_with_author_list_names_
2026-12-11.csv for human review -- no fix applied.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python generate_editor_not_author_audit.py
"""
import csv
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import setup_utf8_stdout, guard_host, resolve_host, _load_dotenv_once  # noqa: E402
from doi_pipeline.identity_match import name_in_list  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from analytics.display_name import resolve_display_name  # noqa: E402
from audit_doi_identity_network import crossref_user_agent, CROSSREF_REQUEST_TIMEOUT  # noqa: E402

setup_utf8_stdout()

OUTPUT_CSV_PATH = os.path.join('reports', 'editor_not_author_audit_candidates_2026-12-11.csv')
USERS_AUTHOR_LIST_NAME_CSV_PATH = os.path.join(
    'reports', 'users_with_author_list_names_2026-12-11.csv')
CROSSREF_REQUEST_DELAY_SECONDS = 1.0  # polite -- a handful of book chapters, no bulk-rate need


def fetch_book_chapter_authorships(conn):
    """Read-only. One row per (book-chapter paper, linked researcher).
    AuthorNameRaw is kept only as a diagnostic column in the output (what
    was actually scraped) -- NOT used for matching, since its raw
    "Surname, Initial" shape is exactly what broke the first run's name
    comparison (see module docstring). The name used for matching is the
    same ScholarDisplayName -> FirstName+LastName chain the rest of the
    app uses (analytics.display_name.resolve_display_name)."""
    sql = '''
        SELECT
            rp."PaperID", rp."DOI", rp."Title",
            a."UserID", a."AuthorNameRaw",
            u."ScholarDisplayName", u."FirstName", u."LastName"
        FROM "ResearchPaper" rp
        JOIN "Authors" a ON a."PaperID" = rp."PaperID"
        JOIN "Users" u ON u."UserID" = a."UserID"
        WHERE rp."VenueType" = 'BookChapter'
          AND rp."ExcludedReason" IS NULL
          AND rp."DOI" IS NOT NULL AND TRIM(rp."DOI") <> ''
          AND a."UserID" IS NOT NULL
        ORDER BY rp."PaperID", a."AuthorOrder"
    '''
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def researcher_display_name(row):
    return resolve_display_name(row.get('ScholarDisplayName'), row.get('FirstName'), row.get('LastName'))


def find_users_with_author_list_names(conn):
    """Read-only data-quality scan (unrelated to the editor/chapter
    pattern above): flags a "Users" row whose ScholarDisplayName looks
    like it holds an ENTIRE author list rather than one person's name --
    e.g. a scrape bug that stored a paper's whole citation-string author
    field verbatim as the researcher's own name. Heuristic, not proof:
    flags >= 2 commas (a single real name has at most one, the "Surname,
    Initial" shape) or more than 7 whitespace-separated tokens (a real
    full name, even with a middle name and honorific, essentially never
    runs this long). No fix applied -- for human review only."""
    sql = '''
        SELECT "UserID", "ScholarDisplayName", "FirstName", "LastName"
        FROM "Users"
        WHERE "ScholarDisplayName" IS NOT NULL AND TRIM("ScholarDisplayName") <> ''
          AND (
            LENGTH("ScholarDisplayName") - LENGTH(REPLACE("ScholarDisplayName", ',', '')) >= 2
            OR COALESCE(ARRAY_LENGTH(REGEXP_SPLIT_TO_ARRAY(TRIM("ScholarDisplayName"), '\\s+'), 1), 0) > 7
          )
        ORDER BY "UserID"
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    out = []
    for r in rows:
        name = r['ScholarDisplayName']
        comma_count = name.count(',')
        word_count = len(name.split())
        reasons = []
        if comma_count >= 2:
            reasons.append(f'{comma_count} commas')
        if word_count > 7:
            reasons.append(f'{word_count} words')
        out.append({
            'UserID': r['UserID'], 'ScholarDisplayName': name,
            'FirstName': r['FirstName'], 'LastName': r['LastName'],
            'Reason': ' + '.join(reasons),
        })
    return out


def fetch_crossref_work(doi):
    """Read-only Crossref lookup BY DOI. Returns the raw 'message' dict,
    or None on any failure (non-200, timeout, malformed JSON, no DOI) --
    same never-crash convention as audit_doi_identity_network.
    fetch_crossref_fallback()."""
    if not doi:
        return None
    try:
        resp = requests.get(
            f'https://api.crossref.org/works/{doi}',
            headers={'User-Agent': crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        return (resp.json() or {}).get('message') or None
    except Exception:
        return None


def author_full_names(item):
    """Full "given family" strings from a Crossref work's 'author' list
    (the same field an edited volume's publisher commonly (mis)uses to
    carry its EDITORS when no separate 'editor' field was populated --
    confirmed for 5518's own parent book). [] when absent/malformed."""
    if not item:
        return []
    names = []
    for a in (item.get('author') or []):
        full = ' '.join(p for p in (a.get('given'), a.get('family')) if p).strip()
        if full:
            names.append(full)
    return names


def parent_doi_from_relation(item):
    """The chapter's parent-book DOI via relation.is-part-of, or None if
    absent/malformed/unnormalizable. Crossref shapes this as
    {"is-part-of": [{"id-type": "doi", "id": "<doi>", ...}, ...]} -- "id"
    is sometimes a bare DOI and sometimes a full resolver URL
    ("https://doi.org/10...."); normalize_doi() strips the wrapper either
    way so the result is always safe to drop straight into a Crossref
    works/{doi} URL (the first run's bug: an unstripped URL there always
    404'd)."""
    if not item:
        return None
    for rel in (item.get('relation') or {}).get('is-part-of') or []:
        if rel.get('id-type') == 'doi' and rel.get('id'):
            normalized = normalize_doi(rel['id'])
            if normalized:
                return normalized
    return None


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

    authorships = fetch_book_chapter_authorships(conn)
    conn.close()
    print(f'Book-chapter authorships to check: {len(authorships)}')

    chapter_cache = {}   # doi -> Crossref message dict | None
    parent_cache = {}    # parent doi -> Crossref message dict | None
    rows = []
    confirmed = 0

    for a in authorships:
        researcher_name = researcher_display_name(a)
        if not researcher_name:
            print(f'PaperID {a["PaperID"]}: no usable researcher name (UserID {a["UserID"]}) -- skipped.')
            continue

        doi = a['DOI']
        if doi not in chapter_cache:
            print(f'PaperID {a["PaperID"]}: looking up chapter DOI {doi} on Crossref...')
            chapter_cache[doi] = fetch_crossref_work(doi)
            time.sleep(CROSSREF_REQUEST_DELAY_SECONDS)
        chapter_item = chapter_cache[doi]
        chapter_authors = author_full_names(chapter_item)

        if name_in_list(researcher_name, chapter_authors):
            confirmed += 1
            continue  # correctly attributed -- not a candidate, not written out

        parent_doi = parent_doi_from_relation(chapter_item)
        parent_authors = []
        if parent_doi:
            if parent_doi not in parent_cache:
                print(f'  -> no chapter-author match; looking up parent book DOI {parent_doi}...')
                parent_cache[parent_doi] = fetch_crossref_work(parent_doi)
                time.sleep(CROSSREF_REQUEST_DELAY_SECONDS)
            parent_item = parent_cache[parent_doi]
            parent_authors = author_full_names(parent_item)

        if parent_doi is None:
            verdict = 'NO_PARENT_LINK_FOUND'
        elif name_in_list(researcher_name, parent_authors):
            verdict = 'EDITOR_NOT_AUTHOR_CANDIDATE'
        else:
            verdict = 'NOT_FOUND_ANYWHERE'

        print(f'  -> {verdict}')
        rows.append({
            'PaperID': a['PaperID'],
            'DOI': doi,
            'Title': a['Title'],
            'UserID': a['UserID'],
            'ResearcherName': researcher_name,
            'AuthorNameRaw': a.get('AuthorNameRaw') or '',
            'ChapterAuthors': '; '.join(chapter_authors),
            'ParentBookDOI': parent_doi or '',
            'ParentBookAuthorsOrEditors': '; '.join(parent_authors),
            'Verdict': verdict,
        })

    fieldnames = ['PaperID', 'DOI', 'Title', 'UserID', 'ResearcherName', 'AuthorNameRaw',
                  'ChapterAuthors', 'ParentBookDOI', 'ParentBookAuthorsOrEditors', 'Verdict']
    with open(OUTPUT_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f'\nConfirmed correctly-attributed chapter authorships (not written out): {confirmed}')
    print(f'Candidates/unresolved written: {len(rows)}')
    print(f'CSV: {OUTPUT_CSV_PATH}')

    # Separate, unrelated read-only data-quality check (see module docstring).
    conn2 = psycopg2.connect(dsn=database_url, connect_timeout=15)
    conn2.set_session(readonly=True)
    suspects = find_users_with_author_list_names(conn2)
    conn2.close()
    with open(USERS_AUTHOR_LIST_NAME_CSV_PATH, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=['UserID', 'ScholarDisplayName', 'FirstName', 'LastName', 'Reason'])
        writer.writeheader()
        writer.writerows(suspects)
    print(f'\nUsers whose stored name looks like a whole author list: {len(suspects)}')
    for s in suspects:
        print(f'  UserID {s["UserID"]}: "{s["ScholarDisplayName"]}" ({s["Reason"]})')
    print(f'CSV: {USERS_AUTHOR_LIST_NAME_CSV_PATH}')


if __name__ == '__main__':
    main()
