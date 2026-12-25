# wos_export.py, publication_date.py and tools/enrich_from_wos.py: pure rules, then
# real-DB runs through main() so the dry-run session, the guards and the single
# transaction are the real ones. Also the two code paths that delete papers which can
# now have a Web of Science record: the duplicate merge and wipe_papers.py.
#
# Hard requirement: only ever ::1:5433/litrix_mt_test -- never production, .env is never
# read (litrix_db's lazy load is stubbed), and Crossref is never contacted.
#
# Usage (from backend/):  python tools/test_enrich_from_wos.py
import csv
import glob
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from unittest import mock

os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, 'tools'))

import django  # noqa: E402
django.setup()
import psycopg2  # noqa: E402

import dedup_papers  # noqa: E402
from author_affiliation import _name_key  # noqa: E402
import enrich_from_wos as tool  # noqa: E402
import litrix_db  # noqa: E402
import publication_date as pd  # noqa: E402
import wos_export as wos  # noqa: E402
from analytics.public_views import _compute_kpis  # noqa: E402

TENANT, OTHER_TENANT = 9908001, 9908002
SLUG = 'wos-enrich-test'
ALI, SAAD = USERS = [9908101, 9908102]
YEAR = 2025
ALI_ADDRESS = 'Al Baha Univ, Fac Comp & Informat, Al Baha, Saudi Arabia'
(P_DAY, P_MONTH, P_RANGE, P_YEAR, P_CONFLICT, P_NO_YEAR, P_NO_DOI, P_TWIN_A, P_TWIN_B, P_DOI_CLASH, P_EXCLUDED,
 P_FALSE, P_NOT_IN_WOS, P_ELSEWHERE) = PAPERS = list(range(9908201, 9908215))


def row(ut, title, doi='', published='', year=YEAR, **extra):
    return {'UT (Unique WOS ID)': f'WOS:TEST{ut}', 'Article Title': title, 'DOI': doi, 'Publication Date': published,
            'Publication Year': str(year), 'Early Access Date': '', 'Document Type': 'Article',
            'Web of Science Index': 'Science Citation Index Expanded (SCI-EXPANDED)',
            'Author Full Names': 'Alharbi, Ali; Other, Bo', 'Researcher Ids': '', 'ORCIDs': '',
            'Addresses': f'[Alharbi, Ali] {ALI_ADDRESS}; [Other, Bo] Some Univ, Riyadh', 'Date of Export': '2026-12-23',
            **extra}


def cr(y, m=None, d=None):
    return {'date-parts': [[p for p in (y, m, d) if p]]}


class FakeCrossref(tool.CrossrefDates):
    """`answers`: {doi: (print, online)}; None means Crossref did not answer."""

    def __init__(self, answers=None):
        super().__init__(session=mock.Mock(side_effect=AssertionError('no network in tests')))
        self.answers, self.asked = answers or {}, []

    def load(self, dois):
        self.asked = list(dois)
        for doi in dois:
            answer = self.answers.get(doi, ())
            if answer is not None:
                self.found[doi] = {k: v for k, v in zip(tool.CROSSREF_FIELDS, answer) if v}


class ReaderTests(unittest.TestCase):
    def test_every_date_format(self):
        for text, year, value, precision, last in (
                ('DEC 8', 2025, date(2025, 12, 8), 'day', 12), ('DEC 08', 2025, date(2025, 12, 8), 'day', 12),
                ('2026 DEC 1', 2026, date(2026, 12, 1), 'day', 12), ('DEC', 2025, date(2025, 12, 1), 'month', 12),
                ('NOV-DEC', 2025, date(2025, 11, 1), 'month', 12), ('DEC-JAN', 2025, date(2025, 1, 1), 'year', None),
                ('WIN', 2025, date(2025, 1, 1), 'year', None), ('SUM-FAL', 2025, date(2025, 1, 1), 'year', None),
                ('', 2025, date(2025, 1, 1), 'year', None), ('FEB 30', 2025, date(2025, 2, 1), 'month', 2),
                ('2024 DEC 1', 2025, date(2025, 1, 1), 'year', None)):
            with self.subTest(text):
                self.assertEqual(wos.parse_publication_date(text, year), wos.PublicationDate(value, precision, last))

    def test_index_names(self):
        text = ('Science Citation Index Expanded (SCI-EXPANDED); Social Science Citation Index (SSCI); Arts & Humanities '
                'Citation Index (A&HCI); Emerging Sources Citation Index (ESCI); Conference Proceedings Citation Index - '
                'Science (CPCI-S); Conference Proceedings Citation Index - Social Science &amp; Humanities (CPCI-SSH); '
                'Book Citation Index - Science (BKCI-S); Index Chemicus (IC)')
        codes = wos.index_codes(text)
        self.assertEqual(codes, ('SCIE', 'SSCI', 'AHCI', 'ESCI', 'CPCI-S', 'CPCI-SSH', 'BKCI-S', 'IC'))
        self.assertEqual(wos.badge_names(codes), ['SCIE', 'SSCI', 'AHCI', 'ESCI', 'CPCI', 'BKCI'])
        self.assertEqual(wos.index_codes(''), ())

    def test_authors_and_addresses(self):
        self.assertEqual(
            wos.parse_authors('A, One; B, Two', 'B, Two/F-6616-2012; B, Two/AAB-1-2; B, Two/AAC-1234-2020', 'A, One/0000-0001',
                              '[A, One; B, Two] X Univ; [A, One] Y Univ'),
            (('A, One', ('0000-0001',), ('X Univ', 'Y Univ'), ()),
             ('B, Two', (), ('X Univ',), ('F-6616-2012', 'AAC-1234-2020'))))
        self.assertEqual(wos.parse_authors('A, One', '', '', 'X Univ'), (('A, One', (), ('X Univ',), ()),))
        # Without brackets nobody can tell which of two authors the address belongs to.
        self.assertEqual(wos.parse_authors('A, One; B, Two', '', '', 'X Univ'),
                         (('A, One', (), (), ()), ('B, Two', (), (), ())))

    def test_the_name_beside_an_identifier(self):
        for id_name, names, expected in (
                ('Alharbi, Ali', ['Alharbi, Ali', 'Alharbi, Ali S.'], 'Alharbi, Ali'),       # exact wins
                ('ALHARBI, ALI', ['Alharbi, Ali', 'Other, Bo'], 'Alharbi, Ali'),
                ('Alharbi, Ali', ['Alharbi, Ali Saad', 'Other, Bo'], 'Alharbi, Ali Saad'),
                ('Alghai, Saeed', ['Alghamdi, Saeed', 'Other, Bo'], 'Alghamdi, Saeed'),      # WoS drops "md"
                ('Alghai, Saeed', ['Alghamdi, Saeed', 'Alghamdi, Saeed A.'], None),          # two possible authors
                ('Alghai, Saeed', ['Alghai, Saeed', 'Alghamdi, Saeed'], None),
                ('Alharbi, A.', ['Alharbi, Ali', 'Alharbi, Adel'], None),
                ('Alghamdi, Saeed', ['Alghai, Saeed'], None),                                # not the other way round
                ('Nobody, Here', ['Alharbi, Ali'], None)):
            with self.subTest(id_name=id_name, names=names):
                self.assertEqual(wos.find_author(id_name, names), expected)

    def test_cut_off_identifiers_are_ignored(self):
        author, = wos.parse_authors('A, One', 'A, One/F-6616-2012; A, One/AAB-12 (data truncated to fit)', '', '')
        self.assertEqual(author.researcher_ids, ('F-6616-2012',))

    def read(self, rows, columns=None):
        columns = columns or [*wos.REQUIRED_COLUMNS, 'Abstract', 'Email Addresses']
        cells = [columns] + [[r.get(c, 'PRIVATE') for c in columns] for r in rows]
        sheet = mock.Mock(nrows=len(cells), row_values=lambda r: cells[r], cell_value=lambda r, c: cells[r][c])
        import xlrd
        with mock.patch.object(xlrd, 'open_workbook', return_value=mock.Mock(sheet_by_index=lambda i: sheet)) as opened:
            return wos.read_export(b'uploaded bytes'), opened

    def test_read_export(self):
        good = {**row(1, 'A title', '10.9999/A', 'DEC 8'), 'Publication Year': 2025.0}
        (records, problems), opened = self.read([good, row(2, 'Bad year', year='')])
        self.assertEqual(opened.call_args.kwargs, {'file_contents': b'uploaded bytes'})
        self.assertEqual([(r.wos_id, r.doi, r.year, r.export_date) for r in records],
                         [('WOS:TEST1', '10.9999/a', 2025, date(2026, 12, 23))])
        self.assertNotIn('PRIVATE', repr(records))
        self.assertEqual(len(problems), 1)
        self.assertIn('row 3', problems[0])
        with self.assertRaisesRegex(wos.WosExportError, 'missing columns: DOI'):
            self.read([], [c for c in wos.REQUIRED_COLUMNS if c != 'DOI'])
        with self.assertRaises(wos.WosExportError):
            wos.read_export(b'this is not a spreadsheet')

    def match(self, rows, papers):
        papers = [dict(zip(('PaperID', 'Title', 'DOI', 'PubYear'), p)) for p in papers]
        return [(m.status, m.paper_ids, m.matched_by) for m in wos.match_records([wos.parse_row(r) for r in rows], papers)]

    def test_matching(self):
        papers = [(1, 'Alpha <i>Beta</i>-study', 'https://doi.org/10.9999/A', 2024), (2, 'Same name', None, 2025),
                  (3, 'Same name', None, 2025), (4, 'Gamma', '10.9999/other', 2025), (5, 'Old', None, 2023),
                  (6, 'عنوان عربي', None, 2025), (7, 'Delta', '10.9999/d', 2025), (8, 'No year', None, None)]
        for r, expected in (
                (row(1, 'Whatever', '10.9999/a'), ('matched', (1,), 'doi')),
                (row(1, 'ALPHA beta study', year=2025), ('matched', (1,), 'title')),
                (row(1, 'Alpha beta study', year=2026), ('unmatched', (), '')),
                (row(1, 'Same Name'), ('ambiguous', (2, 3), 'title')),
                (row(1, 'Gamma', '10.9999/g'), ('doi_conflict', (4,), 'title')),
                (row(1, 'Old', year=2025), ('unmatched', (), '')),
                (row(1, 'عنوان آخر'), ('unmatched', (), '')),
                (row(1, 'No year'), ('unmatched', (), ''))):
            with self.subTest(r['Article Title']):
                self.assertEqual(self.match([r], papers), [expected])
        self.assertEqual(self.match([row(1, 'Delta', '10.9999/d'), row(2, 'Delta')], papers),
                         [('matched', (7,), 'doi'), ('ambiguous', (7,), 'title')])
        self.assertEqual({m[0] for m in self.match([row(1, 'Old', year=2023), row(2, 'Old', year=2024)], papers)},
                         {'ambiguous'})


class DateRuleTests(unittest.TestCase):
    def test_crossref_choice(self):
        P, O = pd.CROSSREF_PRINT, pd.CROSSREF_ONLINE
        for name, printed, online, expected in (
                ('print has a month', cr(2025, 6), cr(2025, 3, 9), ('2025-06', P)),
                ('print missing', None, cr(2025, 3, 9), ('2025-03-09', O)),
                ('print is year-only, online same year', cr(2025), cr(2025, 3), ('2025-03', O)),
                ('print is year-only, online other year', cr(2025), cr(2024, 12, 30), ('2025', P)),
                ('print in another year, online in PubYear', cr(2026, 1), cr(2025, 11, 2), ('2025-11-02', O)),
                ('1 January is only a year', cr(2025, 1, 1), cr(2025, 3), ('2025-03', O)),
                ('only 1 January online', None, cr(2025, 1, 1), ('2025', O)),
                ('neither in PubYear', cr(2026, 1), cr(2024, 1, 5), None),
                ('nothing', None, None, None)):
            with self.subTest(name):
                got = pd.choose_crossref(pd.parse_crossref_date(printed), pd.parse_crossref_date(online), 2025)
                self.assertEqual((tool.date_text(got[0]), got[1]) if got else None, expected)

    def test_crossref_refines_wos_only_when_they_agree(self):
        for text, crossref, expected in (
                ('DEC', cr(2025, 12, 8), ('2025-12-08', pd.CROSSREF_PRINT)), ('DEC', cr(2025, 11, 8), ('2025-12', 'wos')),
                ('DEC', cr(2025, 12), ('2025-12', 'wos')), ('DEC 3', cr(2025, 12, 8), ('2025-12-03', 'wos')),
                ('NOV-DEC', cr(2025, 12), ('2025-12', pd.CROSSREF_PRINT)), ('NOV-DEC', cr(2025, 10, 1), ('2025-11', 'wos')),
                ('WIN', cr(2025, 2), ('2025-02', pd.CROSSREF_PRINT)), ('', cr(2025), ('2025', 'wos')), ('', None, ('2025', 'wos'))):
            with self.subTest(text=text, crossref=crossref):
                chosen = pd.choose_crossref(pd.parse_crossref_date(crossref), None, 2025)
                value, source = pd.refine(wos.parse_publication_date(text, 2025), chosen)
                self.assertEqual((tool.date_text(value), source), expected)

    def test_bad_crossref_values(self):
        for value in (None, {}, {'date-parts': [[None]]}, {'date-parts': [[2025, 13]]}, {'date-parts': []}):
            self.assertIsNone(pd.parse_crossref_date(value))

    def test_display(self):
        day = date(2025, 12, 8)
        for args, expected in (((day, 'day', 2025), '8 Dec 2025'), ((date(2025, 12, 1), 'month', 2025), 'Dec 2025'),
                               ((date(2025, 1, 1), 'year', 2025), '2025'), ((day, 'day', 2024), '2024'),
                               ((None, None, 2025), '2025'), ((day, 'day', None), None), ((None, None, None), None)):
            self.assertEqual(pd.format_publication_date(*args), expected)


class MemberTests(unittest.TestCase):
    """match_members() and merge_addresses(). Printed authors are "Family, Given"."""
    maxDiff = None
    RID, RID2, ORCID, ORCID2 = 'F-6616-2012', 'AAB-1234-2020', '0000-0002-1825-0097', '0000-0001-5109-3700'
    ALI, BO = 'Alharbi, Ali', 'Other, Bo'

    @staticmethod
    def member(uid, name, rid=None, orcid=None):
        family, given = name.split(', ')
        return {'UserID': uid, 'name_keys': [_name_key(f'{given} {family}')], 'OpenAlex_AuthorID': None,
                'WosResearcherID': rid, 'orcids': {orcid} if orcid else set()}

    def match(self, names, users, linked, rids='', orcids=''):
        record = wos.parse_row(row(1, 'T', Addresses=' '.join(f'[{n}] {n} Univ;' for n in names), ORCIDs=orcids,
                                   **{'Author Full Names': '; '.join(names), 'Researcher Ids': rids}))
        found, issues = tool.match_members(record, users, linked)
        self.issues = issues
        return ({uid: (author.name, basis) for uid, (author, basis) in found.items()},
                [(i['Issue'], i['UserID']) for i in issues])

    def test_order_researcher_id_then_orcid_then_name(self):
        ali = self.member(1, self.ALI, self.RID, self.ORCID)
        twins = ['Alharbi, A.', self.ALI]
        for rids, orcids, expected in (
                (f'{self.ALI}/{self.RID}', f'{self.ALI}/{self.ORCID}', {1: (self.ALI, 'researcher_id')}),
                ('', f'{self.ALI}/{self.ORCID}', {1: (self.ALI, 'orcid')}),
                (f'{self.ALI}/{self.RID2}; {self.ALI}/{self.RID}', '', {1: (self.ALI, 'researcher_id')}),
                ('', '', {})):                                      # two possible authors by name
            with self.subTest(rids=rids, orcids=orcids):
                self.assertEqual(self.match(twins, [ali], [1], rids, orcids), (expected, []))
        self.assertEqual(self.match([self.ALI, self.BO], [ali], [1]), ({1: (self.ALI, 'name')}, []))
        self.assertEqual(self.match([self.BO], [ali], [1]), ({}, []))

    def test_link_candidate_needs_an_identifier(self):
        ali = self.member(1, self.ALI, self.RID)
        self.assertEqual(self.match([self.ALI], [ali], []), ({}, []))
        self.assertEqual(self.match([self.ALI], [ali], [], f'{self.ALI}/{self.RID}'),
                         ({1: (self.ALI, 'researcher_id')}, [('link_candidate', 1)]))
        self.assertNotIn('initials', self.issues[0]['Detail'])
        self.match(['Alharbi, Ali S.'], [self.member(1, 'Alharbi, Ali M.', self.RID)], [], f'{self.ALI}/{self.RID}')
        self.assertIn('the middle initials differ', self.issues[0]['Detail'])

    def test_same_name_with_another_researcher_id(self):
        ali = self.member(1, self.ALI, self.RID)
        self.assertEqual(self.match([self.ALI], [ali], [1], f'{self.ALI}/{self.RID2}'),
                         ({}, [('different_researcher_id', 1)]))
        detail = self.issues[0]['Detail']
        self.assertIn('One person can have two ResearcherIDs', detail)
        self.assertNotIn('another person', detail)
        # Without a stored ID there is nothing to compare: the name still counts.
        self.assertEqual(self.match([self.ALI], [self.member(1, self.ALI)], [1], f'{self.ALI}/{self.RID2}')[0],
                         {1: (self.ALI, 'name')})

    def test_conflicts_match_nobody(self):
        ali, namesake = self.member(1, self.ALI, self.RID, self.ORCID), self.member(2, self.ALI, self.RID2, self.ORCID2)
        conflict = 'identifier_conflict'
        for name, users, linked, rids, orcids, expected in (
                ('two members on one author', [ali, namesake], [1], f'{self.ALI}/{self.RID}', f'{self.ALI}/{self.ORCID2}',
                 [(conflict, 1), (conflict, 2)]),
                ('one member on two authors', [ali], [1], f'{self.ALI}/{self.RID}', f'{self.BO}/{self.ORCID}', [(conflict, 1)]),
                ('same name, but the author is another member', [self.member(1, self.ALI), namesake], [1, 2],
                 f'{self.ALI}/{self.RID2}', '', [(conflict, 1)])):
            with self.subTest(name):
                found, issues = self.match([self.ALI, self.BO], users, linked, rids, orcids)
                self.assertEqual(issues, expected)
                self.assertNotIn(1, found)

    def test_identifier_on_another_name(self):
        ali = self.member(1, self.ALI, self.RID)
        self.assertEqual(self.match([self.ALI, self.BO], [ali], [1], f'{self.BO}/{self.RID}'),
                         ({}, [('identifier_name_mismatch', 1)]))

    def test_stored_addresses_always_win(self):
        def entry(uid, address='X Univ'):
            return {'user_id': uid, 'printed_name': self.ALI, 'addresses': [address]}
        for name, stored, found, value, kept in (
                ('nothing stored', [], [entry(2), entry(1)], [entry(1), entry(2)], []),
                ('same', [entry(1)], [entry(1)], [entry(1)], []),
                ('not found now', [entry(1)], [], [entry(1)], [1]),
                ('other address', [entry(1)], [entry(1, 'Y Univ')], [entry(1)], [1]),
                ('another member', [entry(2)], [entry(1), entry(2)], [entry(2), entry(1)], [])):
            with self.subTest(name):
                result, issues = tool.merge_addresses(stored, found)
                self.assertEqual((result, [i['UserID'] for i in issues]), (value, kept))


class CrossrefClientTests(unittest.TestCase):
    def test_batches_cache_and_failures(self):
        def response(status, message=None):
            return mock.Mock(status_code=status, json=lambda: {'message': message})
        dois = ['10.1/a', '10.1/b', '10.1/unknown', '10.1/x,y']
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            session = mock.Mock()
            session.get.side_effect = [
                response(200, {'items': [{'DOI': '10.1/A', 'published-print': cr(2025, 6)}, {'DOI': '10.1/b'}]}),
                response(503), response(503), response(503)]
            client = tool.CrossrefDates(folder, delay=0, session=session)
            client.load(dois)
            self.assertEqual(client.get('10.1/a')[0].value, date(2025, 6, 1))
            self.assertEqual(client.get('10.1/unknown'), (None, None))
            self.assertIsNone(client.get('10.1/x,y'), 'a failed lookup is not an answer')
            self.assertEqual(session.get.call_args_list[0].kwargs['params']['filter'],
                             'doi:10.1/a,doi:10.1/b,doi:10.1/unknown')
            # Second run: only the failed one is asked again.
            session.get.side_effect = [response(404)]
            session.get.reset_mock()
            again = tool.CrossrefDates(folder, delay=0, session=session)
            again.load(dois)
            self.assertEqual(session.get.call_count, 1)
            self.assertEqual(again.get('10.1/x,y'), (None, None))
            self.assertEqual(again.get('10.1/a'), client.get('10.1/a'))


class DatabaseCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        patcher = mock.patch.object(litrix_db, '_load_dotenv_once')
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.conn = psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')
        self.cur = self.conn.cursor()
        self.addCleanup(self.cleanup)
        run = self.cur.execute
        for tid, slug in ((TENANT, SLUG), (OTHER_TENANT, SLUG + '-other')):
            run('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        for uid, first, last in ((ALI, 'Ali', 'Alharbi'), (SAAD, 'Saad', 'Alzahrani')):
            run('INSERT INTO "Users" ("UserID","FirstName","LastName","ScholarDisplayName","Email","TenantID","UserType",'
                "\"IsActive\") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,%s,'Researcher',TRUE)",
                [uid, first, last, f'{first} {last}', f't{uid}@example.com', TENANT])
        for pid, title, doi, year, verified, excluded, tenant in (
                (P_DAY, 'Enrich day', 'https://doi.org/10.9999/E-day', YEAR, True, None, TENANT),
                (P_MONTH, 'Enrich month', '10.9999/e-month', YEAR, None, None, TENANT),
                (P_RANGE, 'Enrich range', '10.9999/e-range', YEAR, True, None, TENANT),
                (P_YEAR, 'Enrich season', '10.9999/e-year', YEAR, True, None, TENANT),
                (P_CONFLICT, 'Enrich conflict', '10.9999/e-conflict', YEAR, True, None, TENANT),
                (P_NO_YEAR, 'Enrich without year', '10.9999/e-noyear', None, True, None, TENANT),
                (P_NO_DOI, 'Enrich: without a DOI', None, YEAR, True, None, TENANT),
                (P_TWIN_A, 'Enrich twin', None, YEAR, True, None, TENANT),
                (P_TWIN_B, 'Enrich twin.', None, YEAR, True, None, TENANT),
                (P_DOI_CLASH, 'Enrich clash', '10.9999/e-clash', YEAR, True, None, TENANT),
                (P_EXCLUDED, 'Enrich excluded', '10.9999/e-excluded', YEAR, True, 'preprint', TENANT),
                (P_FALSE, 'Enrich not ours', '10.9999/e-false', YEAR, False, None, TENANT),
                (P_NOT_IN_WOS, 'Enrich only in Crossref', '10.9999/e-crossref', YEAR, None, None, TENANT),
                (P_ELSEWHERE, 'Enrich other tenant', '10.9999/e-elsewhere', YEAR, True, None, OTHER_TENANT)):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source","AffiliationVerified",'
                '"ExcludedReason","ExcludedAt") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,%s,'Scholar',%s,%s,CASE WHEN %s::text IS NOT NULL THEN now() END)",
                [pid, title, doi, year, tenant, verified, excluded, excluded])
            if tenant == TENANT:
                run('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,1,%s)',
                    [pid, ALI, 'A Alharbi'])
        self.conn.commit()

    def cleanup(self):
        self.conn.rollback()
        for sql, ids in (('DELETE FROM "AuditLog" WHERE "TenantID" = ANY(%s)', [TENANT, OTHER_TENANT]),
                         ('DELETE FROM "PaperWosRecord" WHERE "TenantID" = ANY(%s)', [TENANT, OTHER_TENANT]),
                         ('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', USERS),
                         ('DELETE FROM "Tenant" WHERE "TenantID" = ANY(%s)', [TENANT, OTHER_TENANT])):
            self.cur.execute(sql, [ids])
        self.conn.commit()
        self.conn.close()

    ROWS = [row(1, 'x', '10.9999/E-DAY', 'DEC 8', **{'Early Access Date': 'NOV 2025'}),
            row(2, 'x', '10.9999/e-month', 'DEC'), row(3, 'x', '10.9999/e-range', 'NOV-DEC'),
            row(4, 'x', '10.9999/e-year', 'WIN'), row(5, 'x', '10.9999/e-conflict', 'JAN 5', 2026),
            row(6, 'x', '10.9999/e-noyear', 'MAY 5'), row(7, 'Enrich without a DOI', '', 'MAR 2'),
            row(8, 'Enrich twin', '', 'MAR'), row(9, 'Enrich clash', '10.9999/different', 'MAR'),
            row(10, 'x', '10.9999/e-excluded', 'MAR 1'), row(11, 'x', '10.9999/e-false', 'APR 4'),
            row(12, 'Not on the platform', '10.9999/nowhere', 'APR 4')]
    CROSSREF = {'10.9999/e-month': (cr(2025, 12, 20), None), '10.9999/e-range': (cr(2026, 1), cr(2025, 12, 5)),
                '10.9999/e-conflict': (cr(2026, 1, 5), cr(2025, 10, 9)), '10.9999/e-crossref': (None, cr(2025, 6, 7)),
                '10.9999/e-noyear': (cr(2025, 5), None)}

    def run_tool(self, rows=None, crossref=None, apply=True, slug=SLUG):
        records = [wos.parse_row(r) for r in (self.ROWS if rows is None else rows)]
        self.client = FakeCrossref(self.CROSSREF if crossref is None else crossref)
        self.out = io.StringIO()
        with mock.patch.object(tool, 'read_export', return_value=(records, [])), redirect_stdout(self.out):
            result = tool.main(['--tenant-slug', slug, '--input', 'export.xls'] + ['--apply'] * apply,
                               crossref=self.client, output_dir=self.dir)
        return result

    def query(self, sql, *params):
        self.conn.rollback()
        self.cur.execute(sql, params)
        return self.cur.fetchall()

    def dates(self):
        return {r[0]: r[1:] for r in self.query(
            'SELECT "PaperID", "PubDate"::text, "PubDatePrecision", "PubDateSource" FROM "ResearchPaper" '
            'WHERE "PaperID" = ANY(%s) AND "PubDate" IS NOT NULL', PAPERS)}

    def records(self):
        return {r[0]: r[1] for r in self.query('SELECT "PaperID", "WosID" FROM "PaperWosRecord" '
                                               'WHERE "PaperID" = ANY(%s)', PAPERS)}

    def snapshot(self):
        return {t: self.query(f'SELECT count(*), md5(COALESCE(string_agg(t::text, \'|\' ORDER BY t::text), \'\')) FROM "{t}" t')
                for t in ('ResearchPaper', 'PaperWosRecord', 'Authors', 'Users', 'Works_In')}

    def set_date(self, pid, value, precision, source):
        self.cur.execute('UPDATE "ResearchPaper" SET "PubDate"=%s,"PubDatePrecision"=%s,"PubDateSource"=%s '
                         'WHERE "PaperID"=%s', [value, precision, source, pid])
        self.conn.commit()

    def add_record(self, pid, wos_id):
        self.cur.execute('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID") VALUES (%s,%s,%s)', [TENANT, pid, wos_id])
        self.conn.commit()


class EnrichTests(DatabaseCase):
    def test_apply(self):
        untouched = ('SELECT "PaperID", "PubYear", "Indexing", "AffiliationVerified", "ExcludedReason", "DOI", "Title" '
                     'FROM "ResearchPaper" WHERE "PaperID" = ANY(%s) ORDER BY 1')
        before, kpis = self.query(untouched, PAPERS), _compute_kpis(TENANT, YEAR)
        result = self.run_tool()
        self.assertEqual(self.dates(), {
            P_DAY: ('2025-12-08', 'day', 'wos'), P_MONTH: ('2025-12-20', 'day', 'crossref-print'),
            P_RANGE: ('2025-12-05', 'day', 'crossref-online'), P_YEAR: ('2025-01-01', 'year', 'wos'),
            P_NO_DOI: ('2025-03-02', 'day', 'wos'), P_FALSE: ('2025-04-04', 'day', 'wos'),
            P_NOT_IN_WOS: ('2025-06-07', 'day', 'crossref-online')})
        self.assertEqual(self.records(), {
            P_DAY: 'WOS:TEST1', P_MONTH: 'WOS:TEST2', P_RANGE: 'WOS:TEST3', P_YEAR: 'WOS:TEST4', P_CONFLICT: 'WOS:TEST5',
            P_NO_YEAR: 'WOS:TEST6', P_NO_DOI: 'WOS:TEST7', P_FALSE: 'WOS:TEST11'})
        self.assertEqual(self.query('SELECT "TenantID","IndexNames","DocumentType","MemberAddresses","ExportDate"::text '
                                    'FROM "PaperWosRecord" WHERE "PaperID"=%s', P_DAY),
                         [(TENANT, ['SCIE'], 'Article', [{'user_id': ALI, 'printed_name': 'Alharbi, Ali',
                                                          'addresses': [ALI_ADDRESS]}], '2026-12-23')])
        self.assertEqual(self.query(untouched, PAPERS), before)
        self.assertEqual(_compute_kpis(TENANT, YEAR), kpis)

        review = {r['PaperID']: r for r in result['review']}
        self.assertEqual(set(review), {P_CONFLICT, P_NO_YEAR})
        self.assertEqual((review[P_CONFLICT]['WosYear'], review[P_CONFLICT]['CrossrefPrint'],
                          review[P_CONFLICT]['CrossrefOnline']), (2026, '2026-01-05', '2025-10-09'))
        self.assertIn('no PubYear', review[P_NO_YEAR]['Reason'])
        actions = {r['WosID']: r['Action'] for r in result['report'] if r['WosID']}
        self.assertEqual([actions[f'WOS:TEST{n}'] for n in (8, 9, 10, 12)],
                         ['ambiguous', 'doi_conflict', 'excluded', 'unmatched'])
        # Crossref: only official or undecided papers that lack a WoS day.
        self.assertEqual(self.client.asked, ['10.9999/e-clash', '10.9999/e-conflict', '10.9999/e-crossref', '10.9999/e-month',
                                             '10.9999/e-noyear', '10.9999/e-range', '10.9999/e-year'])
        out = self.out.getvalue()
        for text in ('matched: 8   unmatched: 1   ambiguous: 1   DOI conflict: 1   excluded paper: 1', 'SCIE  8',
                     '1 year conflicts, 1 without PubYear'):
            self.assertIn(text, out)
        with open(glob.glob(os.path.join(self.dir, 'wos_date_review_*.csv'))[0], 'rb') as f:
            self.assertNotIn(b'\r', f.read())

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        result = self.run_tool(apply=False)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((len(result['dates']), len(result['records'])), (7, 8))
        self.assertIn('DRY RUN', self.out.getvalue())

    def test_second_run_changes_nothing(self):
        self.run_tool()
        self.cur.execute('UPDATE "PaperWosRecord" SET "ImportDate" = \'2026-01-01\' WHERE "TenantID"=%s', [TENANT])
        self.conn.commit()
        before = self.snapshot()
        result = self.run_tool()
        self.assertEqual((result['dates'], result['records']), ([], []))
        self.assertEqual(self.snapshot(), before)

    def addresses(self, pid):
        return self.query('SELECT "MemberAddresses" FROM "PaperWosRecord" WHERE "PaperID"=%s', pid)[0][0]

    def set_researcher_id(self, uid, value):
        self.cur.execute('UPDATE "Users" SET "WosResearcherID"=%s WHERE "UserID"=%s', [value, uid])
        self.conn.commit()

    def test_researcher_id_finds_the_member(self):
        self.set_researcher_id(ALI, 'F-6616-2012')
        self.set_researcher_id(SAAD, 'AAB-1234-2020')
        names = 'Alharbi, Ali; Alharbi, A.; Alzahrani, Saad'
        rows = [row(1, 'x', '10.9999/E-DAY', 'DEC 8', **{
            'Author Full Names': names, 'Researcher Ids': 'ALHARBI, ALI/F-6616-2012; Alzahrani, Saad/AAB-1234-2020',
            'Addresses': f'[Alharbi, Ali] {ALI_ADDRESS}; [Alharbi, A.; Alzahrani, Saad] Some Univ, Riyadh'})]
        before = self.snapshot()
        result = self.run_tool(rows=rows)
        self.assertEqual(self.addresses(P_DAY), [{'user_id': ALI, 'printed_name': 'Alharbi, Ali', 'addresses': [ALI_ADDRESS]}])
        # Saad is not linked to the paper: only reported, and no "Authors" row is added.
        self.assertEqual([(i['Issue'], i['UserID'], i['PaperID'], i['Member']) for i in result['member_review']],
                         [('link_candidate', SAAD, P_DAY, 'Saad Alzahrani')])
        after = self.snapshot()
        self.assertEqual([after[t] == before[t] for t in ('Authors', 'Users', 'Works_In')], [True] * 3)
        with open(glob.glob(os.path.join(self.dir, 'wos_member_review_*.csv'))[0], encoding='utf-8-sig', newline='') as f:
            text = f.read()
        self.assertNotIn('\r', text)
        self.assertEqual(next(csv.DictReader(io.StringIO(text)))['Issue'], 'link_candidate')
        self.assertIn('link_candidate', self.out.getvalue())

    def test_rerun_never_removes_stored_addresses(self):
        self.run_tool()
        stored = self.addresses(P_DAY)
        self.assertEqual(len(stored), 1)
        # The export now lists another ResearcherID for the same name, and another address.
        self.set_researcher_id(ALI, 'F-6616-2012')
        rows = [row(1, 'x', '10.9999/E-DAY', 'DEC 8', **{'Researcher Ids': 'Alharbi, Ali/AAB-1234-2020',
                                                         'Document Type': 'Review'})]
        result = self.run_tool(rows=rows)
        self.assertEqual(self.addresses(P_DAY), stored)
        self.assertEqual(self.query('SELECT "DocumentType" FROM "PaperWosRecord" WHERE "PaperID"=%s', P_DAY), [('Review',)])
        self.assertEqual([i['Issue'] for i in result['member_review']], ['different_researcher_id', 'addresses_kept'])
        before = self.snapshot()
        self.assertEqual(self.run_tool(rows=rows)['records'], [])
        self.assertEqual(self.snapshot(), before)

    def test_rerun_improves_its_own_dates_only(self):
        self.set_date(P_DAY, '2025-12-24', 'day', 'manual')
        self.run_tool(crossref={})
        self.assertEqual(self.dates()[P_MONTH], ('2025-12-01', 'month', 'wos'))
        self.assertNotIn(P_NOT_IN_WOS, self.dates())
        self.run_tool()
        dates = self.dates()
        self.assertEqual(dates[P_MONTH], ('2025-12-20', 'day', 'crossref-print'))
        self.assertEqual(dates[P_NOT_IN_WOS], ('2025-06-07', 'day', 'crossref-online'))
        self.assertEqual(dates[P_DAY], ('2025-12-24', 'day', 'manual'))

    def test_rerun_with_missing_evidence_keeps_the_better_date(self):
        self.run_tool()
        before = self.dates()
        self.run_tool(crossref={**self.CROSSREF, '10.9999/e-month': None})       # Crossref did not answer
        self.assertEqual(self.dates(), before)
        # Records missing from the files: a different Crossref date must not replace the
        # WoS one, and must not settle the year conflict of P_CONFLICT.
        self.run_tool(rows=[], crossref={**self.CROSSREF, '10.9999/e-day': (cr(2025, 11, 1), None)})
        self.assertEqual(self.dates(), before)

    def test_switching_the_preference_rewrites_crossref_dates(self):
        self.run_tool(crossref={'10.9999/e-crossref': (cr(2025, 9), cr(2025, 6, 7))})
        self.assertEqual(self.dates()[P_NOT_IN_WOS], ('2025-09-01', 'month', 'crossref-print'))
        self.run_tool(crossref={'10.9999/e-crossref': (None, cr(2025, 6))})
        self.assertEqual(self.dates()[P_NOT_IN_WOS], ('2025-06-01', 'month', 'crossref-online'))

    def test_record_conflicts_are_reported(self):
        self.add_record(P_DAY, 'WOS:OTHER')
        self.add_record(P_TWIN_A, 'WOS:TEST2')
        report = {r['WosID']: r for r in self.run_tool()['report']}
        self.assertEqual({k: v for k, v in self.records().items() if k in (P_DAY, P_MONTH, P_TWIN_A)},
                         {P_DAY: 'WOS:OTHER', P_TWIN_A: 'WOS:TEST2'})
        for ut, text in (('WOS:TEST1', 'already has record WOS:OTHER'), ('WOS:TEST2', f'belongs to PaperID {P_TWIN_A}')):
            self.assertIn('record_conflict', report[ut]['Action'])
            self.assertIn(text, report[ut]['Reason'])
        self.assertNotIn(P_DAY, self.dates())

    def test_failure_rolls_everything_back(self):
        before = self.snapshot()
        with mock.patch.object(tool, 'write', side_effect=self.partial_write), self.assertRaises(RuntimeError):
            self.run_tool()
        self.assertEqual(self.snapshot(), before)

    @staticmethod
    def partial_write(cur, tenant_id, result):
        cur.execute('UPDATE "ResearchPaper" SET "Volume"=\'x\' WHERE "TenantID"=%s', [tenant_id])
        raise RuntimeError('stop')

    def test_check_constraint(self):
        for value, precision, source, ok in (
                ('2025-12-08', 'day', 'manual', True), ('2025-12-01', 'month', 'wos', True), (None, None, None, True),
                ('2025-12-08', 'month', 'wos', False), ('2025-02-01', 'year', 'wos', False),
                ('2025-12-08', None, 'wos', False), (None, 'day', 'wos', False), ('2025-12-08', 'day', None, False),
                ('2025-12-08', 'day', 'guess', False), ('2025-12-08', 'week', 'wos', False)):
            with self.subTest((value, precision, source)):
                try:
                    self.set_date(P_DAY, value, precision, source)
                    accepted = True
                except psycopg2.errors.CheckViolation:
                    self.conn.rollback()
                    accepted = False
                self.assertEqual(accepted, ok)


class DeletePathTests(DatabaseCase):
    def merge(self, keep, loser):
        cur = self.cur
        return dedup_papers.merge_group(
            cur, keep, [loser], self.meta(keep, loser), dedup_papers.existing_child_tables(cur),
            dedup_papers.authors_columns(cur), tenant_id=TENANT, executor_user_id=None)

    def meta(self, *ids):
        return {pid: {'title': 'Enrich twin', 'doi': None, 'source': 'Scholar', 'citations': 0} for pid in ids}

    def test_a_paper_with_a_record_cannot_be_deleted(self):
        self.add_record(P_DAY, 'WOS:A')
        self.cur.execute('DELETE FROM "Authors" WHERE "PaperID"=%s', [P_DAY])
        with self.assertRaises(psycopg2.errors.ForeignKeyViolation):
            self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID"=%s', [P_DAY])

    def test_merge_moves_the_record_to_the_survivor(self):
        self.add_record(P_TWIN_B, 'WOS:B')
        self.merge(P_TWIN_A, P_TWIN_B)
        self.conn.commit()
        self.assertEqual(self.records(), {P_TWIN_A: 'WOS:B'})
        self.assertEqual(self.query('SELECT 1 FROM "ResearchPaper" WHERE "PaperID"=%s', P_TWIN_B), [])

    def test_merge_keeps_the_survivors_own_record(self):
        self.add_record(P_TWIN_A, 'WOS:A')
        self.merge(P_TWIN_A, P_TWIN_B)
        self.conn.commit()
        self.assertEqual(self.records(), {P_TWIN_A: 'WOS:A'})

    def test_two_records_stop_the_merge(self):
        self.add_record(P_TWIN_A, 'WOS:A')
        self.add_record(P_TWIN_B, 'WOS:B')
        self.assertEqual(dedup_papers.wos_record_conflicts(self.cur, P_TWIN_A, P_TWIN_B),
                         [{'tenant_id': TENANT, 'survivor_wos_id': 'WOS:A', 'loser_wos_id': 'WOS:B'}])
        with self.assertRaisesRegex(RuntimeError, 'different Web of Science records'):
            self.merge(P_TWIN_A, P_TWIN_B)
        self.conn.rollback()
        self.assertEqual(self.records(), {P_TWIN_A: 'WOS:A', P_TWIN_B: 'WOS:B'})

    def test_wipe_papers_deletes_the_records_first(self):
        # wipe_papers.py loads .env on import and commits: both are replaced here, and
        # its deletes run inside this test's transaction, which is rolled back.
        with mock.patch('dotenv.load_dotenv'), mock.patch.object(sys, 'stdout', io.TextIOWrapper(io.BytesIO())):
            import wipe_papers
        self.add_record(P_DAY, 'WOS:A')
        real = self.conn
        conn = mock.Mock(cursor=real.cursor, commit=lambda: None, close=lambda: None)
        # The other rows of the shared test database are out of scope: hide them.
        real.cursor().execute('CREATE TEMP TABLE "ResearchPaper" ON COMMIT DROP AS SELECT * FROM public."ResearchPaper" '
                              'WHERE "TenantID" = %s', [TENANT])
        for argv in (['--source', 'Scholar'], ['--user', str(ALI)]):
            with self.subTest(argv):
                self.cur.execute('SAVEPOINT before')
                with mock.patch.object(wipe_papers, 'db', return_value=conn), redirect_stdout(io.StringIO()), \
                        mock.patch.object(sys, 'argv', ['wipe_papers.py', *argv, '--confirm']):
                    wipe_papers.main()
                self.cur.execute('SELECT count(*) FROM "PaperWosRecord" WHERE "PaperID"=%s', [P_DAY])
                self.assertEqual(self.cur.fetchone()[0], 0)
                self.cur.execute('SELECT count(*) FROM "ResearchPaper" WHERE "PaperID"=%s', [P_DAY])
                self.assertEqual(self.cur.fetchone()[0], 0)
                self.cur.execute('ROLLBACK TO SAVEPOINT before')
        real.rollback()


if __name__ == '__main__':
    unittest.main(verbosity=1)
