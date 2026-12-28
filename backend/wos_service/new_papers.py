"""Insert new papers from Web of Science: duplicate search, journal, the rows of the
paper, provenance.

Used by tools/import_wos_papers.py and by the Web of Science import page (upload.py).
The caller owns the transaction. dedup_papers sets Django up when it is imported, so
a command line tool must have configured the settings before (see the tool).
"""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from functools import lru_cache

from psycopg2.extras import Json

import dedup_papers as dp
from analytics import manual_paper_service
from doi_pipeline.normalize import normalize_doi

PROVIDER = 'Web of Science'
LINKED_CRITERIA = 'wos_import_approved'
UNLINKED_CRITERIA = 'wos_import'

# WoS DocumentType -> ("VenueType", "PublicationType"). The venue matters: the
# citation KPI counts a paper with no VenueType as a journal paper.
DOCUMENT_TYPES = {
    'article': ('Journal', 'Research Article'),
    'review': ('Journal', 'Review'),
    'proceedings paper': ('Conference', 'Conference Paper'),
    'book': ('Book', 'Book'),
    'book chapter': ('BookChapter', 'Book Chapter'),
}


def type_parts(document_type):
    """'Article; Early Access' -> ['article', 'early access']."""
    return [p.strip().lower() for p in document_type.split(';') if p.strip()]


def venue_of(document_type):
    """("VenueType", "PublicationType"). WoS writes a chapter as "Article; Book Chapter"."""
    parts = type_parts(document_type)
    return DOCUMENT_TYPES.get('book chapter' if 'book chapter' in parts else parts[0] if parts else '', (None, None))


def scraper_title(title):
    """The "NormalizedTitle" form the scrapers write and look up (normalize_title()
    in scrapers/scholar.py and orcid.py, which cannot be imported here: they load
    .env). Storing it lets the next sync find this paper instead of adding it again."""
    return ''.join(c for c in title.lower() if c.isalnum() or c.isspace()).strip()


def given_first(printed):
    family, _, given = printed.partition(',')
    return f'{given.strip()} {family.strip()}'.strip()


# ---------------------------------------------------------------------------
# Lookups (read-only)
# ---------------------------------------------------------------------------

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


class PaperIndex:
    """Every stored paper, read once, to look for the one a new record may be. The
    unique indexes on DOI and title look at every tenant and at excluded papers, so
    owner() does too; similar titles are searched in the own tenant only."""

    def __init__(self, cur, tenant_id):
        self.cur, self.tenant_id = cur, tenant_id
        self.tenants, self._doi, self._title, self._normalized, self._blocks = {}, {}, {}, {}, {}
        cur.execute('SELECT "PaperID", "TenantID", "Title", "NormalizedTitle", "DOI" FROM "ResearchPaper" '
                    'ORDER BY "PaperID"')
        for row in cur.fetchall():
            self._note(*row)
        for paper in dp.load_papers_for_tenant(cur, tenant_id).values():
            self._blocks.setdefault(dp.block_key(paper['fuzzy_key']), {})[paper['paper_id']] = paper

    def _note(self, paper_id, tenant_id, title, normalized, doi):
        self.tenants[paper_id] = tenant_id
        for index, key in ((self._doi, normalize_doi(doi)), (self._title, (title or '').lower()),
                           (self._normalized, normalized)):
            if key:
                index.setdefault(key, paper_id)

    def add(self, paper_id, title, doi, year):
        """A paper this run just inserted."""
        self._note(paper_id, self.tenant_id, title, scraper_title(title), doi)
        key = dp.norm_title(title)
        self._blocks.setdefault(dp.block_key(key), {})[paper_id] = {
            'paper_id': paper_id, 'title': title, 'pub_year': year, 'doi': doi, 'fuzzy_key': key}

    def doi_owner(self, doi):
        """PaperID holding `doi` in any stored form."""
        return self._doi.get(doi)

    def title_owner(self, title):
        """PaperID with the same title. Also what the two unique title indexes would refuse."""
        found = [self._title.get(title.lower()), self._normalized.get(scraper_title(title)),
                 self._normalized.get(dp.norm_title(title))]
        return min((i for i in found if i), default=None)

    def similar(self, title):
        """Papers of this tenant with a very similar title, excluded ones too."""
        block = self._blocks.get(dp.block_key(dp.norm_title(title)), {})
        return manual_paper_service.find_title_candidates(self.cur, self.tenant_id, title, papers=block)

    def find(self, title, doi):
        """(PaperID, how it matched, similarity or None) or None. Unlike
        find_doi_exact_match(), excluded papers count."""
        owner = doi and self.doi_owner(doi)
        if owner:
            return owner, 'same DOI', None
        owner = self.title_owner(title)
        if owner:
            return owner, 'same title', None
        similar = self.similar(title)
        if similar:
            return similar[0]['paper_id'], 'similar title', similar[0]['similarity']
        return None


def same_paper(a, b):
    """Are two papers of one input the same? a, b: (title, normalized DOI or None)."""
    if a[1] and a[1] == b[1]:
        return True
    m = SequenceMatcher(None, _norm_title(a[0]), _norm_title(b[0]))
    limit = manual_paper_service.TITLE_SIMILARITY_THRESHOLD
    # The two quick ratios are upper bounds of ratio().
    return m.real_quick_ratio() >= limit and m.quick_ratio() >= limit and m.ratio() >= limit


_norm_title = lru_cache(maxsize=10_000)(dp.norm_title)


# ---------------------------------------------------------------------------
# Writes (the caller owns the transaction)
# ---------------------------------------------------------------------------

def evidence(row, now, imported_by):
    return {'source': PROVIDER, 'wos_id': row['WoSID'], 'college_address': row['CollegeAuthorsAndAddress'],
            'import_date': now.date().isoformat(), 'imported_by': imported_by}


def insert_paper(cur, tenant_id, paper, journal_id, now, imported_by='tools/import_wos_papers.py', review=None):
    """`review`: {author positions that a person must decide about}. The paper is then
    stored without a verdict, and those authors are not listed: confirming the
    suggestion adds them. The caller locks and queues it."""
    row = paper['row']
    venue_type, publication_type = venue_of(row['DocumentType'])
    raw_log = {
        'source': 'wos_import', 'title': paper['title'], 'publication': row['Source'],
        # Given name first, the form the citation refresh reads surnames from.
        'authors': ', '.join(given_first(a) for a in paper['authors']),
        'wos': row,
    }
    if journal_id is None:
        raw_log['unmatched_journal_name'] = row['Source']
    official = review is None
    cur.execute(
        '''INSERT INTO "ResearchPaper" (
               "TenantID", "Title", "NormalizedTitle", "PubYear", "DOI", "JournalID",
               "VenueType", "PublicationType", "Source", "IsVerified", "ScrapedAt", "RawData_Log",
               "AffiliationVerified", "VerificationSource", "VerifiedAt", "VerificationDetails")
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s, %s, %s, CASE WHEN %s THEN now() END, %s)
           RETURNING "PaperID"''',
        (tenant_id, paper['title'], scraper_title(paper['title']) or None, paper['year'], paper['doi'], journal_id,
         venue_type, publication_type, PROVIDER, official, Json(raw_log), official or None,
         'manual-review' if official else None, official, Json({'wos_import': evidence(row, now, imported_by)})))
    paper_id = cur.fetchone()[0]
    rows = []
    for order, name in enumerate(paper['authors'], 1):
        if order in (review or ()):
            continue
        user_id = paper['links'].get(order)
        rows.append((user_id, paper_id, order, 1.0 if user_id else 0.0,
                     LINKED_CRITERIA if user_id else UNLINKED_CRITERIA, name, bool(user_id)))
    if rows:                            # one statement: a paper can have 1,600 authors
        cur.execute(
            '''INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                   "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified")
               VALUES ''' + ', '.join(['(%s, %s, %s, FALSE, %s, %s, %s, %s)'] * len(rows)),
            [value for r in rows for value in r])
    return paper_id


def create_run(cur, tenant_id, inputs, script='tools/import_wos_papers.py', user_id=None, counts=None):
    """Same row as import_provenance.create_and_commit_import_run_psycopg2(), but
    inside this run's transaction: a rolled-back import leaves no trace."""
    snapshot = {'script': script, 'inputs': inputs, **({'counts': counts} if counts else {})}
    cur.execute(
        '''INSERT INTO "ImportRun" ("TenantID", "InitiatedByUserID", "ImportType", "Provider", "Status", "StartedAt",
               "ConfigurationSnapshot")
           VALUES (%s, %s, 'MANUAL_ENTRY', %s, 'RUNNING', now(), %s) RETURNING "ImportRunID"''',
        (tenant_id, user_id, PROVIDER, Json(snapshot)))
    return cur.fetchone()[0]


def record_replaced_field(cur, run_id, paper_id, wos_id, field, old, new, reason):
    """Provenance of a stored value this run replaced. The paper's PaperImportRecord
    must exist already."""
    before = None if old is None else hashlib.sha256(str(old).encode()).hexdigest()
    cur.execute(
        '''INSERT INTO "PaperFieldProvenance" ("PaperID", "ImportRunID", "PaperImportRecordID", "FieldName",
               "SourceProvider", "SourceRecordID", "PreviousValueHash", "AppliedValue", "Decision", "DecisionReason")
           SELECT %s, %s, "RecordID", %s, %s, %s, %s, %s, 'REPLACED', %s
           FROM "PaperImportRecord" WHERE "ImportRunID" = %s AND "SourceRecordID" = %s''',
        (paper_id, run_id, field, PROVIDER, wos_id, before, None if new is None else str(new), reason,
         run_id, wos_id))


def close_run(cur, run_id, skipped=0):
    from analytics import import_provenance
    import_provenance.recompute_import_run_counts(cur, run_id)
    cur.execute('UPDATE "ImportRun" SET "Status" = \'COMPLETED\', "CompletedAt" = now(), "SkippedRecords" = %s '
                'WHERE "ImportRunID" = %s', (skipped, run_id))
