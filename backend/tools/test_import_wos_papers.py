# tools/import_wos_papers.py -- real-DB tests, run through main() so the dry-run
# session, the guards and the single transaction are the real ones. Reports go to a
# temp directory; fixture rows are committed and removed again in cleanup.
#
# Hard requirement: only ever ::1:5433/litrix_mt_test -- never production, and .env
# is never read (litrix_db's lazy load_dotenv() is stubbed out).
#
# Usage (from backend/):  python tools/test_import_wos_papers.py
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, 'tools'))

import django  # noqa: E402
django.setup()
import psycopg2  # noqa: E402

import litrix_db  # noqa: E402
import import_wos_papers as script  # noqa: E402
import kpi_report  # noqa: E402
from analytics.public_views import _compute_kpis  # noqa: E402

TENANT, OTHER_TENANT, DEPT = 9907001, 9907002, 9907010
SLUG = 'wos-import-test'
ALI, SAAD, OUTSIDER = USERS = [9907101, 9907102, 9907103]
J_PRINT, J_ONLINE, J_NAME, J_MERGED, J_PREPRINT = JOURNALS = [9907301, 9907302, 9907303, 9907304, 9907305]
P_OFFICIAL, P_EXCLUDED, P_PREPRINT, P_OTHER_TENANT = SEEDED = [9907201, 9907202, 9907203, 9907204]
YEAR = 2025
PREPRINT_DOI, PUBLISHED_DOI = '10.48550/arxiv.9907.00001', '10.9999/wos-published'


def raw_conn():
    return psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')


def paper(n, title, doi='', links=f'{ALI}=Harbi, Ali', authors='First, Ann; Harbi, Ali; Solo; Last, Bo', **extra):
    return {'PubYear': str(YEAR), 'DocumentType': 'Article', 'Title': title, 'DOI': doi,
            'Source': 'WOS IMPORT PRINT JOURNAL', 'ISSN': '9907-301X', 'eISSN': '',
            'WoSIndex': 'ESCI', 'WoSID': f'WOS:TEST{n}', 'AllAuthors': authors,
            'CollegeAuthorsAndAddress': '[Harbi, Ali] Al Baha Univ, Fac Comp & Informat, Al Baha, Saudi Arabia',
            'MemberUserIDs': '; '.join(p.split('=')[0].strip() for p in links.split('|')),
            'Members': 'shown to people only', 'MemberAuthorNames': links, **extra}


def version(**extra):
    return {'PaperID': str(P_PREPRINT), 'PreprintDOI': PREPRINT_DOI, 'PublishedDOI': PUBLISHED_DOI,
            'PublishedTitle': 'Lorentz invariant wos fixture market: the journal version', 'PubYear': str(YEAR),
            'Source': 'WOS IMPORT ONLINE JOURNAL', 'ISSN': '', 'eISSN': '9907-3020', 'WoSID': 'WOS:TESTPUB',
            'CollegeAuthorsAndAddress': '[Saad, Saad] Al Baha Univ, Comp Sci Dept', **extra}


ONE = paper(1, 'Quantum lattice wos fixture alpha', 'https://doi.org/10.9999/WOS-Alpha')


class ImportWosPapersTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        patcher = mock.patch.object(litrix_db, '_load_dotenv_once')
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.conn = raw_conn()
        self.cur = self.conn.cursor()
        self.addCleanup(self.cleanup)
        run = self.cur.execute
        for tid, slug in ((TENANT, SLUG), (OTHER_TENANT, SLUG + '-other')):
            run('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        run('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID") OVERRIDING SYSTEM VALUE '
            "VALUES (%s,'Computer Science',%s)", [DEPT, TENANT])
        for uid, tenant in ((ALI, TENANT), (SAAD, TENANT), (OUTSIDER, OTHER_TENANT)):
            run('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','User',%s,%s,'Researcher',TRUE)",
                [uid, f't{uid}@example.com', tenant])
            run('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,\'Professor\')', [uid])
            if tenant == TENANT:
                run('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
                    "VALUES (%s,%s,TRUE,'Faculty','2015-01-01')", [uid, DEPT])
        for jid, name, issn, eissn, merged in (
                (J_PRINT, 'Wos Import Print Journal', 'ISSN-9907301X', None, None),
                (J_ONLINE, 'Stored Under Another Name', None, '99073020', None),
                (J_NAME, 'Wos Import Name Journal', None, None, None),
                (J_MERGED, 'Wos Import Merged Journal', '99073046', None, J_PRINT),
                (J_PREPRINT, 'Wos Import arXiv', None, None, None)):
            run('INSERT INTO "Journals" ("JournalID","JournalName","ISSN_Print","ISSN_Online","MergedIntoJournalID") '
                'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s)', [jid, name, issn, eissn, merged])
        run('INSERT INTO "JournalRankings" ("JournalID","RankingYear","Source","Quartile") '
            "VALUES (%s,%s,'SCImago','Q2'), (%s,%s,'SCImago','Q1')", [J_PRINT, YEAR, J_ONLINE, YEAR])
        for pid, title, doi, tenant, verified, excluded, journal, venue, uid in (
                (P_OFFICIAL, 'Already official wos fixture beta', '10.9999/wos-beta', TENANT, True, None, None, None, ALI),
                (P_EXCLUDED, 'Excluded wos fixture gamma', 'https://doi.org/10.9999/wos-gamma', TENANT, None,
                 'wrong_author', None, None, None),
                (P_PREPRINT, 'Lorentz invariant wos fixture market', PREPRINT_DOI, TENANT, True, 'preprint',
                 J_PREPRINT, 'Preprint', SAAD),
                (P_OTHER_TENANT, 'Other tenant wos fixture delta', None, OTHER_TENANT, True, None, None, None, OUTSIDER)):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source","JournalID","VenueType",'
                '"AffiliationVerified","VerificationSource","ExcludedReason","ExcludedAt","VerificationDetails","RawData_Log") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,'OpenAlex',%s,%s,%s,'openalex',%s,"
                "CASE WHEN %s::text IS NOT NULL THEN now() END,%s::jsonb,%s::jsonb)",
                [pid, title, doi, YEAR, tenant, journal, venue, verified, excluded, excluded,
                 json.dumps({'reason': 'old evidence'}),
                 json.dumps({'publication': 'arXiv', 'cited_by_count': 4, 'openalex_id': 'W1'})])
            if uid:
                run('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,1,%s)',
                    [pid, uid, 'Test User'])
        self.conn.commit()

    def cleanup(self):
        self.conn.rollback()
        tenants = [TENANT, OTHER_TENANT]
        in_tenants = 'IN (SELECT "PaperID" FROM "ResearchPaper" WHERE "TenantID" = ANY(%s))'
        for sql, ids in ((f'DELETE FROM "PaperFieldProvenance" WHERE "PaperID" {in_tenants}', tenants),
                         ('DELETE FROM "PaperImportRecord" WHERE "TenantID" = ANY(%s)', tenants),
                         ('DELETE FROM "ImportRun" WHERE "TenantID" = ANY(%s)', tenants),
                         (f'DELETE FROM "Authors" WHERE "PaperID" {in_tenants}', tenants),
                         ('DELETE FROM "ResearchPaper" WHERE "TenantID" = ANY(%s)', tenants),
                         ('DELETE FROM "JournalRankings" WHERE "JournalID" = ANY(%s)', JOURNALS),
                         ('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', [J_MERGED]),
                         ('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', JOURNALS),
                         ('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', USERS),
                         ('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', USERS),
                         ('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', USERS),
                         ('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', [DEPT]),
                         ('DELETE FROM "Tenant" WHERE "TenantID" = ANY(%s)', tenants)):
            self.cur.execute(sql, [ids])
        self.conn.commit()
        self.conn.close()

    # -- helpers -----------------------------------------------------------

    def write_csv(self, name, rows, fields):
        path = os.path.join(self.dir, name)
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        return path

    def run_tool(self, papers=(), versions=(), apply=True, slug=SLUG):
        """main() for real; returns the rows of the report it wrote."""
        argv = ['--tenant-slug', slug, '--input', self.write_csv('in.csv', papers, list(ONE))]
        if versions:
            argv += ['--published-versions', self.write_csv('pub.csv', versions, list(version()))]
        paths, real = [], script.write_report

        def write(report, applied):
            paths.append(real(report, applied, self.dir))
            return paths[-1]
        self.out = io.StringIO()
        with mock.patch.object(script, 'write_report', write), redirect_stdout(self.out):
            script.main(argv + ['--apply'] * apply)
        self.assertIn('_apply_' if apply else '_dryrun_', paths[0])
        with open(paths[0], encoding='utf-8', newline='') as f:
            return list(csv.DictReader(f))

    def query(self, sql, *params):
        self.conn.rollback()
        self.cur.execute(sql, params)
        return self.cur.fetchall()

    def snapshot(self):
        tables = {t: self.query(f'SELECT count(*), md5(COALESCE(string_agg(t::text, \'|\' ORDER BY t::text), \'\')) '
                                f'FROM "{t}" t') for t in
                  ('ResearchPaper', 'Authors', 'Journals', 'ImportRun', 'PaperImportRecord', 'PaperFieldProvenance')}
        tables['sequence'] = self.query('SELECT last_value FROM "ResearchPaper_PaperID_seq"')
        return tables

    def assert_stops(self, *args, text, **kwargs):
        before = self.snapshot()
        with self.assertRaises(SystemExit) as stopped:
            self.run_tool(*args, **kwargs)
        self.assertIn(text, str(stopped.exception))
        self.assertEqual(self.snapshot(), before)

    # -- import ------------------------------------------------------------

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        report = self.run_tool([ONE], [version()], apply=False)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([(r['Action'], r['PaperID'], r['JournalID'], r['Quartile'], r['LinkedUserIDs']) for r in report],
                         [('would_insert', '', str(J_PRINT), 'Q2', str(ALI)),
                          ('would_update', str(P_PREPRINT), str(J_ONLINE), 'Q1', str(SAAD))])

    def test_insert(self):
        report = self.run_tool([ONE])
        self.assertEqual((report[0]['Action'], report[0]['Quartile']), ('insert', 'Q2'))
        pid = int(report[0]['PaperID'])
        row = self.query('SELECT "TenantID","Title","NormalizedTitle","PubYear","DOI","JournalID","VenueType","PublicationType",'
                         '"Source","AffiliationVerified","VerificationSource","ExcludedReason",'
                         '"VerifiedAt" > now() - interval \'5 minutes\',"VerificationDetails","RawData_Log" '
                         'FROM "ResearchPaper" WHERE "PaperID" = %s', pid)[0]
        self.assertEqual(row[:13], (TENANT, ONE['Title'], 'quantum lattice wos fixture alpha', YEAR, '10.9999/wos-alpha',
                                    J_PRINT, 'Journal', 'Research Article', 'Web of Science', True, 'manual-review', None, True))
        proof = row[13]['wos_import']
        self.assertEqual((proof['source'], proof['wos_id'], proof['college_address']),
                         ('Web of Science', 'WOS:TEST1', ONE['CollegeAuthorsAndAddress']))
        self.assertRegex(proof['import_date'], r'^\d{4}-\d\d-\d\d$')
        self.assertEqual(row[14]['wos'], ONE)
        self.assertEqual(row[14]['authors'], 'Ann First, Ali Harbi, Solo, Bo Last')
        run = self.query('SELECT "ImportRunID","ImportType","Provider","Status","TotalRecords","SuccessfulRecords",'
                         '"FailedRecords","SkippedRecords" FROM "ImportRun" WHERE "TenantID" = %s', TENANT)
        self.assertEqual([r[1:] for r in run], [('MANUAL_ENTRY', 'Web of Science', 'COMPLETED', 1, 1, 0, 0)])
        self.assertEqual(self.query('SELECT "PaperID","SourceRecordID","OperationType","ResearcherID" FROM "PaperImportRecord" '
                                    'WHERE "ImportRunID" = %s', run[0][0]), [(pid, 'WOS:TEST1', 'CREATED', ALI)])
        self.assertEqual({r[0] for r in self.query('SELECT "FieldName" FROM "PaperFieldProvenance" WHERE "PaperID" = %s', pid)},
                         {'Title', 'PubYear', 'DOI', 'JournalID'})

    def test_second_run_writes_nothing(self):
        rows = [ONE, paper(2, 'Neutrino gardening wos fixture without identifier')]
        first = self.run_tool(rows, [version()])
        before = self.snapshot()
        second = self.run_tool(rows, [version()])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([r['Action'] for r in second], ['skipped'] * 3)
        self.assertEqual([r['PaperID'] for r in second], [r['PaperID'] for r in first])

    def test_duplicate_by_doi_including_excluded(self):
        report = self.run_tool([paper(1, 'A completely different title one', '10.9999/WOS-BETA', f'{SAAD}=Harbi, Ali'),
                                paper(2, 'Something else entirely number two', '10.9999/wos-gamma')])
        self.assertEqual([(r['Action'], r['PaperID']) for r in report],
                         [('skipped', str(P_OFFICIAL)), ('skipped', str(P_EXCLUDED))])
        self.assertIn(f'same DOI; not linked to UserID [{SAAD}]', report[0]['Reason'])
        self.assertIn('excluded as wrong_author', report[1]['Reason'])

    def test_duplicate_by_title(self):
        report = self.run_tool([
            paper(1, 'ALREADY OFFICIAL WOS FIXTURE BETA', '10.9999/wos-new-1'),
            paper(2, 'Excluded wos fixture gammas'),
            paper(3, 'Other Tenant WoS Fixture Delta')])
        self.assertEqual([(r['Action'], r['PaperID']) for r in report],
                         [('skipped', str(P_OFFICIAL)), ('skipped', str(P_EXCLUDED)), ('skipped', str(P_OTHER_TENANT))])
        self.assertIn('same title', report[0]['Reason'])
        self.assertIn('similar title', report[1]['Reason'])
        self.assertIn('another tenant', report[2]['Reason'])
        self.assertEqual(self.query('SELECT count(*) FROM "ImportRun" WHERE "TenantID" = %s', TENANT), [(0,)])

    def test_repeat_inside_the_file_is_skipped_in_both_modes(self):
        rows = [ONE, paper(2, 'Quantum lattice: wos fixture alpha')]
        self.assertEqual([r['Action'] for r in self.run_tool(rows, apply=False)], ['would_insert', 'skipped'])
        self.assertEqual([r['Action'] for r in self.run_tool(rows)], ['insert', 'skipped'])
        self.assertEqual(self.query('SELECT "TotalRecords","SkippedRecords" FROM "ImportRun" WHERE "TenantID" = %s', TENANT),
                         [(2, 1)])

    def test_two_papers_without_doi(self):
        report = self.run_tool([paper(1, 'Neutrino gardening wos fixture'), paper(2, 'Glacier harmonics wos fixture')])
        self.assertEqual([r['Action'] for r in report], ['insert', 'insert'])
        self.assertEqual(self.query('SELECT DISTINCT "DOI" FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)',
                                    [int(r['PaperID']) for r in report]), [(None,)])

    def test_journal_matching_never_creates_one(self):
        before = self.query('SELECT count(*) FROM "Journals"')
        report = self.run_tool([
            paper(1, 'Alpha basalt wos fixture', ISSN='', eISSN='9907-3020', Source='SPELLED DIFFERENTLY'),
            paper(2, 'Bravo cobalt wos fixture', ISSN='', Source='WOS IMPORT NAME JOURNAL'),
            paper(3, 'Charlie dolomite wos fixture', ISSN='9907-3046'),
            paper(4, 'Delta erbium wos fixture', ISSN='9907-9999', Source='NOWHERE JOURNAL'),
            paper(5, 'Echo feldspar wos fixture', ISSN='9907-301X', eISSN='9907-3020', Source='TWO JOURNALS')])
        self.assertEqual([(r['JournalID'], r['JournalMatch'].split(':')[0]) for r in report],
                         [(str(J_ONLINE), 'issn'), (str(J_NAME), 'name'), (str(J_PRINT), 'issn'),
                          ('', 'unmatched'), ('', 'ambiguous')])
        self.assertEqual(self.query('SELECT count(*) FROM "Journals"'), before)
        self.assertEqual(self.query('SELECT "JournalID","RawData_Log"->>\'unmatched_journal_name\' FROM "ResearchPaper" '
                                    'WHERE "PaperID" = %s', int(report[3]['PaperID'])), [(None, 'NOWHERE JOURNAL')])
        self.assertIn('NOWHERE JOURNAL (unmatched)', self.out.getvalue())

    def test_author_order_and_links(self):
        report = self.run_tool([paper(1, 'Order of authors wos fixture', links=f'{SAAD}=Last, Bo | {ALI}=Harbi, Ali')])
        self.assertEqual(self.query('SELECT "AuthorOrder","AuthorNameRaw","UserID","MappingCriteria","Is_Verified" '
                                    'FROM "Authors" WHERE "PaperID" = %s ORDER BY "AuthorOrder"', int(report[0]['PaperID'])),
                         [(1, 'First, Ann', None, 'wos_import', False),
                          (2, 'Harbi, Ali', ALI, 'wos_import_approved', True),
                          (3, 'Solo', None, 'wos_import', False),
                          (4, 'Last, Bo', SAAD, 'wos_import_approved', True)])

    def test_bad_input_stops_before_any_write(self):
        good = paper(9, 'Perfectly fine wos fixture')
        for bad, text in (
                (paper(1, 'T one', links=f'{OUTSIDER}=Harbi, Ali'), f'not in this tenant: [{OUTSIDER}]'),
                (paper(1, 'T two', links=f'{ALI}=Harbi, A.'), 'does not name exactly one author'),
                (paper(1, 'T three', authors='Harbi, Ali; Harbi, Ali'), 'does not name exactly one author'),
                (paper(1, 'T four', MemberUserIDs=f'{ALI}; {SAAD}'), 'do not name the same users'),
                (paper(1, 'T five', links=f'{ALI}=Harbi, Ali | {SAAD}=Harbi, Ali'), 'linked twice'),
                (paper(1, 'T six', 'not-a-doi'), 'not a usable DOI'),
                (paper(9, 'T seven'), 'appears twice')):
            with self.subTest(text=text):
                self.assert_stops([good, bad], text=text)
        self.assert_stops([good], slug='no-such-tenant', text='No active tenant')

    def test_error_in_the_middle_rolls_everything_back(self):
        before = self.snapshot()
        real, calls = script.insert_paper, []

        def fail_on_second(*args):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError('boom')
            return real(*args)
        with mock.patch.object(script, 'insert_paper', fail_on_second), self.assertRaises(RuntimeError):
            self.run_tool([ONE, paper(2, 'Glacier harmonics wos fixture')])
        with mock.patch.object(script, 'record_replaced', side_effect=RuntimeError('boom')), \
                self.assertRaises(RuntimeError):
            self.run_tool([ONE], [version()])
        after = self.snapshot()
        before.pop('sequence'), after.pop('sequence')     # sequences never roll back
        self.assertEqual(after, before)

    def test_non_local_target_is_refused(self):
        env = {k: v for k, v in os.environ.items() if k not in ('LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS')}
        env['DATABASE_URL'] = 'postgresql://nobody@db.example.invalid/none'
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(litrix_db.psycopg2, 'connect') as connect, self.assertRaises(SystemExit):
            self.run_tool([ONE])
        connect.assert_not_called()

    # -- published version -------------------------------------------------

    def test_published_version(self):
        report = self.run_tool([], [version()])
        self.assertEqual((report[0]['Action'], report[0]['PaperID'], report[0]['Quartile'], report[0]['LinkedUserIDs']),
                         ('update', str(P_PREPRINT), 'Q1', str(SAAD)))
        row = self.query('SELECT "Title","NormalizedTitle","DOI","PubYear","JournalID","VenueType","ExcludedReason","ExcludedAt",'
                         '"AffiliationVerified","VerificationSource","VerificationDetails","RawData_Log" '
                         'FROM "ResearchPaper" WHERE "PaperID" = %s', P_PREPRINT)[0]
        self.assertEqual(row[:10], (version()['PublishedTitle'], 'lorentz invariant wos fixture market the journal version',
                                    PUBLISHED_DOI, YEAR, J_ONLINE, 'Journal', None, None, True, 'manual-review'))
        old = row[10]['wos_import']['replaced_preprint']
        self.assertEqual((old['DOI'], old['ExcludedReason'], old['Title'], old['JournalID'], old['VerificationSource']),
                         (PREPRINT_DOI, 'preprint', 'Lorentz invariant wos fixture market', J_PREPRINT, 'openalex'))
        self.assertTrue(old['ExcludedAt'])
        self.assertEqual(row[10]['reason'], 'old evidence')
        self.assertEqual((row[11]['cited_by_count'], row[11]['openalex_id'], row[11]['publication']),
                         (4, 'W1', 'WOS IMPORT ONLINE JOURNAL'))
        self.assertEqual(self.query('SELECT "FieldName","Decision","PreviousValueHash" IS NOT NULL FROM "PaperFieldProvenance" '
                                    'WHERE "PaperID" = %s ORDER BY 1', P_PREPRINT),
                         [('DOI', 'REPLACED', True), ('JournalID', 'REPLACED', True), ('Title', 'REPLACED', True)])
        self.assertEqual(self.query('SELECT "OperationType" FROM "PaperImportRecord" WHERE "PaperID" = %s', P_PREPRINT),
                         [('UPDATED',)])

    def test_published_version_keeps_any_other_exclusion(self):
        self.cur.execute('UPDATE "ResearchPaper" SET "ExcludedReason" = \'retracted\' WHERE "PaperID" = %s', [P_PREPRINT])
        self.conn.commit()
        report = self.run_tool([], [version()])
        self.assertIn('STILL EXCLUDED as retracted', report[0]['Reason'])
        self.assertEqual(self.query('SELECT "ExcludedReason","ExcludedAt" IS NOT NULL FROM "ResearchPaper" WHERE "PaperID" = %s',
                                    P_PREPRINT), [('retracted', True)])

    def test_published_version_stops(self):
        for change, text in (
                ({'PublishedDOI': '10.9999/wos-gamma'}, f'already belongs to PaperID {P_EXCLUDED}'),
                ({'PreprintDOI': '10.48550/arxiv.1111.11111'}, 'not the PreprintDOI'),
                ({'PublishedDOI': '10.48550/arxiv.1111.11111'}, 'preprint server'),
                ({'PublishedTitle': 'Already official WoS fixture beta'}, f'PaperID {P_OFFICIAL} already has'),
                ({'PaperID': str(P_OTHER_TENANT)}, 'no such paper in this tenant')):
            with self.subTest(text=text):
                self.assert_stops([ONE], [version(**change)], text=text)

    # -- what the platform counts afterwards --------------------------------

    def numbers(self):
        self.conn.rollback()
        eligible = kpi_report.fetch_tenant_wide_eligible_user_ids(self.conn, TENANT)
        kpi = kpi_report.compute_department_kpi_counts(self.conn, TENANT, eligible, DEPT, YEAR)
        api = _compute_kpis(TENANT, YEAR, department_id=DEPT)
        stats = dict(self.query('SELECT user_id, verified_total_papers FROM v_researcher_stats WHERE user_id = ANY(%s)', USERS))
        q1 = dict(self.query('SELECT user_id, q1_papers FROM v_researcher_stats WHERE user_id = ANY(%s)', USERS))
        official = self.query('SELECT count(*) FROM "ResearchPaper" WHERE "TenantID" = %s AND "AffiliationVerified" = TRUE '
                              'AND "ExcludedReason" IS NULL', TENANT)[0][0]
        return {'official': official, 'ali': stats[ALI], 'saad': stats[SAAD], 'saad_q1': q1[SAAD],
                'published_faculty': kpi['published_count'], 'p10_papers': kpi['pubs_in_year'],
                'p11_papers': kpi['journal_papers_all'],
                'api_p09': api['kpi_13_percent_faculty_published']['published_count'],
                'api_p10': api['kpi_14_avg_publications_per_faculty']['total_publications'],
                'api_p11': api['kpi_15_avg_citations_per_publication']['total_publications']}

    def test_official_counts_and_kpis(self):
        self.assertEqual(self.numbers(), {
            'official': 1, 'ali': 1, 'saad': 0, 'saad_q1': 0, 'published_faculty': 1, 'p10_papers': 1, 'p11_papers': 1,
            'api_p09': 1, 'api_p10': 1, 'api_p11': 1})
        self.run_tool([
            paper(1, 'Co-written by two members wos fixture', links=f'{ALI}=Harbi, Ali | {SAAD}=Last, Bo'),
            paper(2, 'Glacier harmonics wos fixture', DocumentType='Proceedings Paper'),
            paper(3, 'Older neutrino wos fixture', PubYear='2020', DocumentType='Article; Early Access')], [version()])
        # The shared paper counts once; the proceedings paper counts for P-09/P-10, never for P-11.
        self.assertEqual(self.numbers(), {
            'official': 5, 'ali': 4, 'saad': 2, 'saad_q1': 1, 'published_faculty': 2, 'p10_papers': 4, 'p11_papers': 4,
            'api_p09': 2, 'api_p10': 4, 'api_p11': 4})


if __name__ == '__main__':
    unittest.main()
