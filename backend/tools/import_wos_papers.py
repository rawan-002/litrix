"""Import human-approved Web of Science papers (2026-12-23).

--input: one row per paper a person already approved (columns: IMPORT_COLUMNS).
Every row becomes an official paper: AffiliationVerified = TRUE with
VerificationSource = 'manual-review', which also keeps the automated verifier
away from it. Only the UserIDs in MemberAuthorNames are linked, each at the
position its printed name has in AllAuthors.

--published-versions: papers already in the database as preprints whose journal
version is now published. The existing row is updated in place.

Safety:
  - Dry run by default, in a read-only session. --apply writes.
  - ONE transaction for the whole run, ImportRun records included: any error
    rolls everything back.
  - The whole input is validated before the first write. Anything that does not
    add up (unknown UserID, printed name not in AllAuthors, a published DOI
    owned by another paper, ...) stops the run.
  - Before each insert the paper is looked up by normalized DOI and by title,
    excluded papers included. A hit is skipped and reported, never changed, so
    a second run inserts nothing.
  - Journals are matched by ISSN/eISSN, then by exact name; never created. An
    unmatched journal leaves JournalID NULL and is listed in the report.

Provenance: one ImportRun, ImportType 'MANUAL_ENTRY' (its CHECK constraint has
no Web of Science value), Provider 'Web of Science'.

Output: reports/wos_import_{dryrun,apply}_<UTC time>.csv, one row per paper.

Usage (run from backend/):
    python tools/import_wos_papers.py --tenant-slug <slug> --input <csv>
        [--published-versions <csv>] [--apply] [--local]
--local is required whenever DATABASE_URL is empty. A non-local DATABASE_URL is
refused unless LITRIX_ALLOW_PROD=1 is set (litrix_db.guard_host()); this script
never sets that itself.
"""
import argparse
import csv
import hashlib
import os
import re
import sys
from datetime import datetime, timezone
from difflib import SequenceMatcher

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# dedup_papers calls django.setup(), and the project settings load .env. Only
# its pure helpers are used here, so give Django empty settings instead: .env
# must not fill DATABASE_URL before require_explicit_local() looks at it.
from django.conf import settings  # noqa: E402
if not settings.configured:
    settings.configure()

from psycopg2.extras import Json  # noqa: E402

import dedup_papers as dp  # noqa: E402
from analytics import import_provenance, manual_paper_service  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from kpi_report import fetch_tenant_id  # noqa: E402
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402
from preprint_filter import is_preprint_doi, is_review_only_preprint_doi  # noqa: E402

setup_utf8_stdout()

PROVIDER = 'Web of Science'
LINKED_CRITERIA = 'wos_import_approved'
UNLINKED_CRITERIA = 'wos_import'

IMPORT_COLUMNS = [
    'PubYear', 'DocumentType', 'Title', 'DOI', 'Source', 'ISSN', 'eISSN', 'WoSIndex', 'WoSID',
    'AllAuthors', 'CollegeAuthorsAndAddress', 'MemberUserIDs', 'MemberAuthorNames',
]
PUBLISHED_COLUMNS = [
    'PaperID', 'PreprintDOI', 'PublishedDOI', 'PublishedTitle', 'PubYear', 'Source', 'ISSN', 'eISSN',
    'WoSID', 'CollegeAuthorsAndAddress',
]
REPORT_FIELDS = [
    'Action', 'PaperID', 'JournalID', 'JournalMatch', 'Quartile', 'LinkedUserIDs', 'Reason',
    'Title', 'DOI', 'PubYear', 'Source', 'WoSID',
]

# WoS DocumentType -> ("VenueType", "PublicationType"). The venue matters: the
# citation KPI counts a paper with no VenueType as a journal paper.
DOCUMENT_TYPES = {
    'article': ('Journal', 'Research Article'),
    'review': ('Journal', 'Review'),
    'proceedings paper': ('Conference', 'Conference Paper'),
}


class ImportStop(SystemExit):
    """The input or the database does not match what was approved."""


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

def read_rows(path, columns):
    with open(path, encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        missing = [c for c in columns if c not in (reader.fieldnames or [])]
        if missing:
            raise ImportStop(f'{path}: missing columns: {", ".join(missing)}')
        return [{k: (v or '').strip() for k, v in row.items() if k} for row in reader]


def scraper_title(title):
    """The "NormalizedTitle" form the scrapers write and look up (normalize_title()
    in scrapers/scholar.py and orcid.py, which cannot be imported here: they load
    .env). Storing it lets the next sync find this paper instead of adding it again."""
    return ''.join(c for c in title.lower() if c.isalnum() or c.isspace()).strip()


def given_first(printed):
    family, _, given = printed.partition(',')
    return f'{given.strip()} {family.strip()}'.strip()


def parse_common(row, title, doi, label):
    """(title, normalized DOI or None, year), or raises ValueError."""
    if not title:
        raise ValueError(f'{label}: no title')
    normalized = normalize_doi(doi)
    if doi and (not normalized or len(normalized) > 100):
        raise ValueError(f'{label}: not a usable DOI: {doi!r}')
    if not re.fullmatch(r'(19|20)\d\d', row['PubYear']):
        raise ValueError(f'{label}: bad PubYear {row["PubYear"]!r}')
    if not row['WoSID']:
        raise ValueError(f'{label}: no WoSID')
    return title, normalized, int(row['PubYear'])


def parse_import_row(row, number):
    label = f'row {number}'
    title, doi, year = parse_common(row, row['Title'], row['DOI'], label)
    authors = [a.strip() for a in row['AllAuthors'].split(';') if a.strip()]
    links = {}      # author position (1-based) -> UserID
    for part in filter(None, (p.strip() for p in row['MemberAuthorNames'].split('|'))):
        user_id, _, printed = (x.strip() for x in part.partition('='))
        if not user_id.isdigit() or authors.count(printed) != 1:
            raise ValueError(f'{label}: {part!r} does not name exactly one author in AllAuthors')
        position = authors.index(printed) + 1
        if position in links or int(user_id) in links.values():
            raise ValueError(f'{label}: {part!r} is linked twice')
        links[position] = int(user_id)
    listed = sorted(int(x) for x in re.findall(r'\d+', row['MemberUserIDs']))
    if not links or listed != sorted(links.values()):
        raise ValueError(f'{label}: MemberUserIDs and MemberAuthorNames do not name the same users')
    return {'row': row, 'title': title, 'doi': doi, 'year': year, 'authors': authors, 'links': links}


def parse_import(rows):
    papers, problems, seen = [], [], set()
    for number, row in enumerate(rows, 1):
        try:
            papers.append(parse_import_row(row, number))
        except ValueError as e:
            problems.append(str(e))
        if row['WoSID'] in seen:
            problems.append(f'row {number}: WoSID {row["WoSID"]} appears twice')
        seen.add(row['WoSID'])
    if problems:
        raise ImportStop('Stopped, nothing written:\n  ' + '\n  '.join(problems))
    return papers


# ---------------------------------------------------------------------------
# Lookups (read-only)
# ---------------------------------------------------------------------------

def check_users(cur, tenant_id, papers):
    wanted = {uid for p in papers for uid in p['links'].values()}
    cur.execute('SELECT "UserID" FROM "Users" WHERE "TenantID" = %s AND "UserID" = ANY(%s)',
                (tenant_id, list(wanted)))
    unknown = wanted - {r[0] for r in cur.fetchall()}
    if unknown:
        raise ImportStop(f'Stopped, nothing written: UserIDs not in this tenant: {sorted(unknown)}')


def issns(*values):
    """Normalized ISSNs in free text. Stored values can carry an "ISSN-" label,
    miss the hyphen, or hold two ISSNs."""
    return {m.replace('-', '').upper() for v in values for m in re.findall(r'\d{4}-?\d{3}[\dXx]', v or '')}


class JournalIndex:
    def __init__(self, cur):
        cur.execute('SELECT "JournalID", "JournalName", "ISSN_Print", "ISSN_Online", "IssnL", '
                    '"MergedIntoJournalID" FROM "Journals"')
        rows = cur.fetchall()
        merged = {r[0]: r[5] for r in rows if r[5]}
        self.by_issn, self.by_name = {}, {}
        for journal_id, name, *journal_issns, _ in rows:
            hops = set()
            while journal_id in merged and journal_id not in hops:   # a merged journal stands for its survivor
                hops.add(journal_id)
                journal_id = merged[journal_id]
            for issn in issns(*journal_issns):
                self.by_issn.setdefault(issn, set()).add(journal_id)
            self.by_name.setdefault(name.strip().lower(), set()).add(journal_id)

    def match(self, row):
        """(JournalID or None, how). Several candidates are never guessed between."""
        by_name = self.by_name.get(row['Source'].lower(), set())
        by_issn = set().union(*(self.by_issn.get(i, set()) for i in issns(row['ISSN'], row['eISSN'])))
        if len(by_issn) > 1:
            by_issn = by_issn & by_name or by_issn
        for found, how in ((by_issn, 'issn'), (by_name, 'name')):
            if len(found) == 1:
                return next(iter(found)), how
            if found:
                return None, f'ambiguous: JournalIDs {sorted(found)}'
        return None, 'unmatched'


def quartile(cur, journal_id, year):
    cur.execute('SELECT paper_quartile(%s, %s)', (journal_id, year))
    return cur.fetchone()[0]


def doi_owner(cur, doi):
    """PaperID holding `doi` in any stored form, any tenant, excluded or not --
    the unique index on "DOI" does not look at either."""
    cur.execute('SELECT "PaperID", "DOI" FROM "ResearchPaper" WHERE strpos(lower("DOI"), %s) > 0 '
                'ORDER BY "PaperID"', (doi,))
    return next((pid for pid, stored in cur.fetchall() if normalize_doi(stored) == doi), None)


def title_owner(cur, title):
    """PaperID with the same title. Also what the two unique title indexes would refuse."""
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE lower("Title") = lower(%s) '
                'OR "NormalizedTitle" = ANY(%s) ORDER BY "PaperID" LIMIT 1',
                (title, [scraper_title(title), dp.norm_title(title)]))
    row = cur.fetchone()
    return row[0] if row else None


def find_existing(cur, tenant_id, paper):
    """(PaperID, how it matched) or None. Unlike find_doi_exact_match(), excluded papers count."""
    if paper['doi']:
        owner = doi_owner(cur, paper['doi'])
        if owner:
            return owner, 'same DOI'
    owner = title_owner(cur, paper['title'])
    if owner:
        return owner, 'same title'
    similar = manual_paper_service.find_title_candidates(cur, tenant_id, paper['title'])
    if similar:
        return similar[0]['paper_id'], f'similar title ({similar[0]["similarity"]:.2f})'
    return None


def linked_users(cur, paper_id):
    cur.execute('SELECT "UserID" FROM "Authors" WHERE "PaperID" = %s AND "UserID" IS NOT NULL ORDER BY 1',
                (paper_id,))
    return [r[0] for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Writes (the caller owns the transaction)
# ---------------------------------------------------------------------------

def evidence(row, now):
    return {'source': PROVIDER, 'wos_id': row['WoSID'], 'college_address': row['CollegeAuthorsAndAddress'],
            'import_date': now.date().isoformat(), 'imported_by': 'tools/import_wos_papers.py'}


def insert_paper(cur, tenant_id, paper, journal_id, now):
    row = paper['row']
    venue_type, publication_type = DOCUMENT_TYPES.get(
        row['DocumentType'].split(';')[0].strip().lower(), (None, None))
    raw_log = {
        'source': 'wos_import', 'title': paper['title'], 'publication': row['Source'],
        # Given name first, the form the citation refresh reads surnames from.
        'authors': ', '.join(given_first(a) for a in paper['authors']),
        'wos': row,
    }
    if journal_id is None:
        raw_log['unmatched_journal_name'] = row['Source']
    cur.execute(
        '''INSERT INTO "ResearchPaper" (
               "TenantID", "Title", "NormalizedTitle", "PubYear", "DOI", "JournalID",
               "VenueType", "PublicationType", "Source", "IsVerified", "ScrapedAt", "RawData_Log",
               "AffiliationVerified", "VerificationSource", "VerifiedAt", "VerificationDetails")
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, now(), %s, TRUE, 'manual-review', now(), %s)
           RETURNING "PaperID"''',
        (tenant_id, paper['title'], scraper_title(paper['title']) or None, paper['year'], paper['doi'], journal_id,
         venue_type, publication_type, PROVIDER, Json(raw_log), Json({'wos_import': evidence(row, now)})))
    paper_id = cur.fetchone()[0]
    for order, name in enumerate(paper['authors'], 1):
        user_id = paper['links'].get(order)
        cur.execute(
            '''INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                   "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified")
               VALUES (%s, %s, %s, FALSE, %s, %s, %s, %s)''',
            (user_id, paper_id, order, 1.0 if user_id else 0.0,
             LINKED_CRITERIA if user_id else UNLINKED_CRITERIA, name, bool(user_id)))
    return paper_id


def update_to_published(cur, version, now):
    row, old = version['row'], version['old']
    previous = {k: old[k] for k in ('Title', 'DOI', 'PubYear', 'JournalID', 'VenueType', 'ExcludedReason',
                                    'ExcludedAt', 'AffiliationVerified', 'VerificationSource', 'VerifiedAt')}
    previous = {k: v.isoformat() if hasattr(v, 'isoformat') else v for k, v in previous.items()}
    details = {'wos_import': {**evidence(row, now), 'replaced_preprint': previous}}
    cur.execute(
        '''UPDATE "ResearchPaper" SET
               "Title" = %s, "NormalizedTitle" = %s, "DOI" = %s, "PubYear" = %s, "JournalID" = %s,
               "VenueType" = CASE WHEN "VenueType" = 'Preprint' THEN 'Journal' ELSE "VenueType" END,
               "ExcludedAt" = CASE WHEN "ExcludedReason" = 'preprint' THEN NULL ELSE "ExcludedAt" END,
               "ExcludedReason" = NULLIF("ExcludedReason", 'preprint'),
               "AffiliationVerified" = TRUE, "VerificationSource" = 'manual-review', "VerifiedAt" = now(),
               "VerificationDetails" = COALESCE("VerificationDetails", '{}'::jsonb) || %s,
               "RawData_Log" = COALESCE("RawData_Log", '{}'::jsonb) || %s
           WHERE "PaperID" = %s''',
        (version['title'], scraper_title(version['title']) or None, version['doi'], version['year'],
         version['journal_id'], Json(details), Json({'publication': row['Source'], 'wos': row}), old['PaperID']))


def create_run(cur, tenant_id, inputs):
    """Same row as import_provenance.create_and_commit_import_run_psycopg2(), but
    inside this run's transaction: a rolled-back import leaves no trace."""
    snapshot = {'script': 'tools/import_wos_papers.py', 'inputs': inputs}
    cur.execute(
        '''INSERT INTO "ImportRun" ("TenantID", "ImportType", "Provider", "Status", "StartedAt", "ConfigurationSnapshot")
           VALUES (%s, 'MANUAL_ENTRY', %s, 'RUNNING', now(), %s) RETURNING "ImportRunID"''',
        (tenant_id, PROVIDER, Json(snapshot)))
    return cur.fetchone()[0]


def record_replaced(cur, run_id, tenant_id, version, user_ids):
    old, wos_id = version['old'], version['row']['WoSID']
    import_provenance.record_outcome_psycopg2(
        cur, run_id, tenant_id, user_ids[0] if user_ids else None, old['PaperID'], wos_id, 'UPDATED', {}, PROVIDER)
    for field, value in (('Title', version['title']), ('DOI', version['doi']), ('PubYear', version['year']),
                         ('JournalID', version['journal_id'])):
        if value == old[field]:
            continue
        before = None if old[field] is None else hashlib.sha256(str(old[field]).encode()).hexdigest()
        cur.execute(
            '''INSERT INTO "PaperFieldProvenance" ("PaperID", "ImportRunID", "PaperImportRecordID", "FieldName",
                   "SourceProvider", "SourceRecordID", "PreviousValueHash", "AppliedValue", "Decision", "DecisionReason")
               SELECT %s, %s, "RecordID", %s, %s, %s, %s, %s, 'REPLACED', 'published version of a preprint'
               FROM "PaperImportRecord" WHERE "ImportRunID" = %s AND "SourceRecordID" = %s''',
            (old['PaperID'], run_id, field, PROVIDER, wos_id, before, None if value is None else str(value),
             run_id, wos_id))


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def plan_published(cur, tenant_id, rows, journals):
    """Every published-version row checked against the database, before any write."""
    versions, seen = [], set()
    for number, row in enumerate(rows, 1):
        label = f'published version row {number} (PaperID {row["PaperID"]})'
        try:
            title, doi, year = parse_common(row, row['PublishedTitle'], row['PublishedDOI'], label)
        except ValueError as e:
            raise ImportStop(f'Stopped, nothing written: {e}')

        def stop(why):
            raise ImportStop(f'Stopped, nothing written: {label}: {why}')

        if not row['PaperID'].isdigit() or row['PaperID'] in seen:
            stop('PaperID is missing or repeated')
        seen.add(row['PaperID'])
        if not doi:
            stop('no PublishedDOI')
        if is_preprint_doi(doi) or is_review_only_preprint_doi(doi):
            stop(f'PublishedDOI {doi} belongs to a preprint server')
        fields = ['PaperID', 'Title', 'DOI', 'PubYear', 'JournalID', 'VenueType', 'ExcludedReason', 'ExcludedAt',
                  'AffiliationVerified', 'VerificationSource', 'VerifiedAt']
        cur.execute('SELECT ' + ', '.join(f'"{f}"' for f in fields) +
                    ' FROM "ResearchPaper" WHERE "PaperID" = %s AND "TenantID" = %s',
                    (int(row['PaperID']), tenant_id))
        found = cur.fetchone()
        if not found:
            stop('no such paper in this tenant')
        old = dict(zip(fields, found))
        owner = doi_owner(cur, doi)
        if owner not in (None, old['PaperID']):
            stop(f'PublishedDOI {doi} already belongs to PaperID {owner}')
        done = (owner == old['PaperID'] and old['AffiliationVerified'] and old['ExcludedReason'] != 'preprint'
                and old['VerificationSource'] == 'manual-review')
        if not done and normalize_doi(old['DOI']) != (normalize_doi(row['PreprintDOI']) or ''):
            stop(f'its current DOI is {old["DOI"]}, not the PreprintDOI {row["PreprintDOI"]}')
        cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "PaperID" <> %s AND '
                    '(lower("Title") = lower(%s) OR "NormalizedTitle" = %s) LIMIT 1',
                    (old['PaperID'], title, scraper_title(title)))
        same_title = cur.fetchone()
        if same_title:
            stop(f'PaperID {same_title[0]} already has the published title')
        journal_id, how = journals.match(row)
        versions.append({'row': row, 'old': old, 'title': title, 'doi': doi, 'year': year, 'done': done,
                         'journal_id': journal_id, 'journal_match': how})
    return versions


def run(conn, tenant_id, papers, published_rows, inputs, apply):
    """Returns the report rows. Commits only when `apply` and nothing raised."""
    now = datetime.now(timezone.utc)
    report = []
    try:
        with conn.cursor() as cur:
            check_users(cur, tenant_id, papers)
            journals = JournalIndex(cur)
            versions = plan_published(cur, tenant_id, published_rows, journals)
            run_id, records = None, []

            def line(action, paper_id, journal_id, how, year, users, reason, title, doi, row):
                report.append({
                    'Action': action if apply or action == 'skipped' else f'would_{action}',
                    'PaperID': paper_id, 'JournalID': journal_id, 'JournalMatch': how,
                    'Quartile': quartile(cur, journal_id, year), 'LinkedUserIDs': '; '.join(map(str, users)),
                    'Reason': reason, 'Title': title, 'DOI': doi, 'PubYear': year, 'Source': row['Source'],
                    'WoSID': row['WoSID']})

            for i, p in enumerate(papers):
                row, users = p['row'], [p['links'][k] for k in sorted(p['links'])]
                hit = find_existing(cur, tenant_id, p)
                if hit is None:
                    # A dry run inserts nothing, so repeats inside the file are looked for here.
                    twin = next((n for n, q in enumerate(papers[:i], 1) if (p['doi'] and p['doi'] == q['doi']) or
                                 SequenceMatcher(None, dp.norm_title(p['title']), dp.norm_title(q['title'])).ratio()
                                 >= manual_paper_service.TITLE_SIMILARITY_THRESHOLD), None)
                    if twin:
                        hit = None, f'same paper as row {twin} of the input'
                if hit:
                    paper_id, how = hit
                    linked, reason, journal_id, year = [], how, None, p['year']
                    if paper_id:
                        cur.execute('SELECT "TenantID", "ExcludedReason", "AffiliationVerified", "JournalID", "PubYear" '
                                    'FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
                        owner_tenant, excluded, verified, journal_id, year = cur.fetchone()
                        linked = linked_users(cur, paper_id)
                        reason = f'already in the database: {how}'
                        if owner_tenant != tenant_id:
                            reason += '; it belongs to another tenant'
                        if excluded:
                            reason += f'; excluded as {excluded}'
                        elif not verified:
                            reason += '; not official yet'
                        if set(users) - set(linked):
                            reason += f'; not linked to UserID {sorted(set(users) - set(linked))}'
                    records.append((paper_id, row['WoSID'], users[0], 'SKIPPED', {}))
                    line('skipped', paper_id, journal_id, '', year, linked, reason, p['title'], p['doi'], row)
                    continue
                journal_id, how = journals.match(row)
                paper_id = insert_paper(cur, tenant_id, p, journal_id, now) if apply else None
                records.append((paper_id, row['WoSID'], users[0], 'CREATED', {
                    'Title': p['title'], 'PubYear': p['year'], 'DOI': p['doi'], 'JournalID': journal_id}))
                line('insert', paper_id, journal_id, how, p['year'], users, 'new paper', p['title'], p['doi'], row)

            changed = [v for v in versions if not v['done']]
            if apply and (changed or any(r[3] == 'CREATED' for r in records)):
                run_id = create_run(cur, tenant_id, inputs)
                for paper_id, wos_id, user_id, operation, fields in records:
                    import_provenance.record_outcome_psycopg2(
                        cur, run_id, tenant_id, user_id, paper_id, wos_id, operation, fields, PROVIDER)

            for v in versions:
                old, users = v['old'], linked_users(cur, v['old']['PaperID'])
                if v['done']:
                    reason = 'already updated to the published version'
                else:
                    reason = f'published version replaces preprint DOI {old["DOI"]}'
                    if old['ExcludedReason'] == 'preprint':
                        reason += '; exclusion "preprint" cleared'
                    elif old['ExcludedReason']:
                        reason += f'; STILL EXCLUDED as {old["ExcludedReason"]}'
                    if not users:
                        reason += '; WARNING: no linked member'
                    if apply:
                        update_to_published(cur, v, now)
                        record_replaced(cur, run_id, tenant_id, v, users)
                line('skipped' if v['done'] else 'update', old['PaperID'], v['journal_id'], v['journal_match'],
                     v['year'], users, reason, v['title'], v['doi'], v['row'])

            if run_id:
                import_provenance.recompute_import_run_counts(cur, run_id)
                cur.execute('UPDATE "ImportRun" SET "Status" = \'COMPLETED\', "CompletedAt" = now(), '
                            '"SkippedRecords" = %s WHERE "ImportRunID" = %s',
                            (sum(r[3] == 'SKIPPED' for r in records), run_id))
        if apply:
            conn.commit()
        else:
            conn.rollback()
    except BaseException:
        conn.rollback()
        raise
    if run_id:
        print(f'Committed. ImportRunID {run_id}.')
    return report


def write_report(report, apply, output_dir='reports'):
    os.makedirs(output_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%S%fZ')
    path = os.path.join(output_dir, f'wos_import_{"apply" if apply else "dryrun"}_{stamp}.csv')
    with open(path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=REPORT_FIELDS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(report)
    return path


def print_summary(report):
    for r in report:
        print(f"  {r['Action']:<13} PaperID={r['PaperID'] or '-'} JournalID={r['JournalID'] or '-'} "
              f"{r['Quartile'] or '-'} users={r['LinkedUserIDs'] or '-'} | {r['Title'][:60]} | {r['Reason']}")
    counts = {}
    for r in report:
        counts[r['Action']] = counts.get(r['Action'], 0) + 1
    print('Summary: ' + ', '.join(f'{k} {v}' for k, v in sorted(counts.items())))
    unmatched = [r for r in report if r['Action'] != 'skipped' and not r['JournalID']]
    print(f'Journals not matched (JournalID left NULL): {len(unmatched)}')
    for r in unmatched:
        print(f"  {r['Source']} ({r['JournalMatch']})")


def file_entry(path):
    with open(path, 'rb') as f:
        return {'file': os.path.basename(path), 'sha256': hashlib.sha256(f.read()).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to import into.')
    parser.add_argument('--input', required=True, help='CSV of approved papers.')
    parser.add_argument('--published-versions', help='CSV of preprints whose journal version is published.')
    parser.add_argument('--apply', action='store_true', help='Write. Default: dry run.')
    parser.add_argument('--local', action='store_true',
                        help='Confirm running against local Postgres (DATABASE_URL empty).')
    args = parser.parse_args(argv)

    require_explicit_local(args.local)
    papers = parse_import(read_rows(args.input, IMPORT_COLUMNS))
    published = read_rows(args.published_versions, PUBLISHED_COLUMNS) if args.published_versions else []
    inputs = [file_entry(p) for p in (args.input, args.published_versions) if p]

    print(f'Mode: {"APPLY" if args.apply else "DRY RUN"}')
    conn = db()
    try:
        conn.set_session(readonly=not args.apply)
        tenant_id = fetch_tenant_id(conn, args.tenant_slug)
        report = run(conn, tenant_id, papers, published, inputs, args.apply)
    finally:
        conn.close()
    print_summary(report)
    print(f'Report: {write_report(report, args.apply)}')


if __name__ == '__main__':
    main()
