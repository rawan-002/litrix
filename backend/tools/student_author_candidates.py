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
  3. this script's own cache, reports/student_candidates_cache_v2/ (the older
     cache merged the printed and the profile ORCID, so it is not read)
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
import os
import sys
from datetime import datetime

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'citations'), os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Deliberately NOT imported: audit_paper_venue_links / audit_unranked_no_issn
# (home of a similar DOI cache). They pull in classification.classify, which
# calls load_dotenv() at import time -- that would fill DATABASE_URL from
# .env before require_explicit_local() gets to look at it.
from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
from author_affiliation import (  # noqa: E402
    _name_key, _rows, _work_id, best_college_match, college_match, ensure_albaha_detector,
    fetch_department_patterns, fetch_linked_authors, fetch_users, load_works_cache, main_orcid,
    near_miss,
    resolve_authors, with_affiliation,
)
from department_attribution import matcher  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from kpi_report import display_name, fetch_tenant_id  # noqa: E402

setup_utf8_stdout()

CACHE_DIR = os.path.join('reports', 'student_candidates_cache_v2')

CANDIDATE_FIELDS = [
    'Name', 'Affiliation', 'CollegeMatch', 'PossibleFacultyMatch', 'PaperCount',
    'PaperIDs', 'FacultyCoAuthors', 'ORCID', 'OpenAlexAuthorID',
]
NO_DATA_FIELDS = ['PaperID', 'Title', 'DOI', 'PubYear', 'Reason', 'AuthorsFound', 'AuthorsWithAffiliation']


# ---------------------------------------------------------------------------
# DB reads (read-only)
# ---------------------------------------------------------------------------

def fetch_papers(conn, tenant_id, year):
    return _rows(conn, '''
        SELECT "PaperID", "Title", "DOI", "PubYear", "OpenAlexWorkID",
               "RawData_Log"->'authorships' AS authorships
        FROM "ResearchPaper"
        WHERE "TenantID" = %s AND "PubYear" = %s
          AND "AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL
        ORDER BY "PaperID"
    ''', [tenant_id, year])


# ---------------------------------------------------------------------------
# Matching + aggregation (pure)
# ---------------------------------------------------------------------------

def _entry_orcid(entry):
    """The ORCID printed on the paper, else the OpenAlex profile's."""
    return matcher._normalize_orcid(entry.get('raw_orcid') or entry['author']['orcid'])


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
        orcid = main_orcid(user)
        # find_our_authorship() returns only its best hit, so ask once per
        # identifier: a person can be listed twice on one paper.
        hits = [matcher.find_our_authorship(indexed, orcid=orcid),
                matcher.find_our_authorship(indexed, openalex_author_id=user['OpenAlex_AuthorID'])]
        if not any(hits):
            names = user['names'] | {n for n in [linked_names.get(user['UserID'])] if n}
            for view in (indexed, printed):
                hit = matcher.find_our_authorship(view, candidate_names=names)
                if hit and _entry_orcid(hit) and orcid:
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
            orcid = _entry_orcid(e)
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
        for u in users:
            u['display'] = display_name(
                u['UserID'], u['ScholarDisplayName'], u['FirstName'], u['LastName'], u['Email'])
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
