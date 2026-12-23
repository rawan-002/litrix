# Tests for tools/student_author_candidates.py (KPI-PG-12, 2026-12-22).
# Real DB: fixture rows are committed and deleted per test (main() opens its
# own connection, so a rollback on ours would hide them). No network: the
# OpenAlex client and the Crossref helper are always replaced. No file is
# written outside a temporary directory, and litrix_db's .env loading is
# patched out, so this suite never reads .env.
#
# Hard requirement: DATABASE_URL is pinned to ::1:5433/litrix_mt_test before
# anything is imported -- never production, never Neon.
#
# How to run this file:
#   cd backend
#   python tools/test_student_author_candidates.py
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

TEST_DSN = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DATABASE_URL'] = TEST_DSN

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402

import author_affiliation as shared  # noqa: E402
import litrix_db  # noqa: E402
import student_author_candidates as script  # noqa: E402

TENANT = 9904001
OTHER_TENANT = 9904002
DEPT_CS = 9904010
PROF, NAMED, NO_ID = 9904101, 9904102, 9904103
OTHER_TENANT_USER = 9904104
USERS = [PROF, NAMED, NO_ID, OTHER_TENANT_USER]
P_STORED, P_FETCH, P_NO_ID, P_OLD, P_UNVERIFIED, P_EXCLUDED, P_OTHER_TENANT, P_EMPTY = range(9904201, 9904209)
PAPERS = list(range(9904201, 9904209))
YEAR = 2026

OURS = 'Department of Computer Science, Faculty of Computing and Information, Al-Baha University, Saudi Arabia'
UNI_ONLY = 'Al-Baha University, Al-Baha, Saudi Arabia'
MEDICINE = 'Faculty of Medicine, Al-Baha University, Al-Baha, Saudi Arabia'
CAIRO = 'Faculty of Computers, Cairo University, Egypt'


def raw_conn():
    return psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')


def ship(name, affiliation=None, orcid=None, oa_id=None, raw_name=None):
    return {'author': {'display_name': name, 'orcid': orcid, 'id': oa_id},
            'raw_author_name': raw_name or name,
            'raw_affiliation_strings': [affiliation] if affiliation else []}


class CollegeMatchTests(unittest.TestCase):
    PATTERNS = [(1, 'Department of Computer Science'), (1, 'Computer Science Department'), (1, 'قسم علوم الحاسب')]

    def check(self, expected, *texts):
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(script.college_match([text], self.PATTERNS), expected)

    def test_yes_our_college_or_department(self):
        self.check('yes', OURS,
                   'Faculty of Computing and Information, Al-Baha University',
                   'College of Computer Science and IT, Al‐Baha University',
                   'FCSIT, Al-Baha University, Al-Baha, Saudi Arabia',
                   'Dept. of Computer Science, Albaha University, Saudi Arabia',
                   'Department of Computer Sciences and Information Technology, Albaha University',
                   'قسم علوم الحاسب، جامعة الباحة', 'كلية الحاسبات والمعلومات، جامعة الباحة')

    def test_no_another_albaha_college(self):
        self.check('no', MEDICINE, 'Nursing Faculty, Al-Baha University',
                   'Applied Medical Sciences College, Al-Baha University',
                   'Computer Engineering, Faculty of Engineering, Al-Baha University',
                   'كلية التربية، جامعة الباحة')

    def test_unclear(self):
        self.check('unclear', UNI_ONLY, 'جامعة الباحة',
                   'Department of Mathematics, Al-Baha University',
                   # our department name, but under a different college
                   'Department of Computer Science, Faculty of Science and Arts in Baljurashi, Al-Baha University',
                   # two universities in one string: whose department is it?
                   'Department of Computer Science, Swansea University and Al Baha University, Saudi Arabia',
                   # a role, not a college
                   'Faculty member, Al-Baha University')

    def test_semicolon_joined_affiliations_judge_only_the_albaha_part(self):
        self.check('no', f'{CAIRO}; {MEDICINE}')
        self.check('unclear', f'{CAIRO}; {UNI_ONLY}')
        self.check('yes', 'Faculty of Computing and Information; Al-Baha University')

    def test_across_strings_yes_beats_no_beats_unclear(self):
        self.assertEqual(script.college_match([UNI_ONLY, MEDICINE, OURS], self.PATTERNS), 'yes')
        self.assertEqual(script.college_match([UNI_ONLY, MEDICINE], self.PATTERNS), 'no')


class NearMissTests(unittest.TestCase):
    def test_spelling_variants(self):
        for expected, pairs in {
            True: [('Mohammed Al-Ghamdi', 'Muhammad Alghamdy'), ('M. Alghamdi', 'Mohammed Alghamdi'),
                   ('Alghamdi, Ahmed', 'Ahmed Alghamdi'), ('Alghamdi Ahmed', 'Ahmed Alghamdi'),
                   ('Ahmed Ali', 'Ahmed Ali Alzahrani'), ('Saad Alqahtani', 'Saad Al Kahtani'),
                   ('أحمد الغامدي', 'احمد بن علي الغامدي'), ('Dr. Khalid Alghamdi', 'Khaled A. Alghamdi')],
            False: [('Ali Alghamdi', 'Ahmed Alghamdi'), ('Fahad Alghamdi', 'Fahad Alzahrani'),
                    ('Alghamdi', 'Ahmed Alghamdi'), ('', 'Ahmed Alghamdi')],
        }.items():
            for a, b in pairs:
                with self.subTest(a=a, b=b):
                    self.assertEqual(script.near_miss(script._name_key(a), script._name_key(b)), expected)
                    self.assertEqual(script.near_miss(script._name_key(b), script._name_key(a)), expected)


class ResolveAuthorsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(shared, 'fetch_crossref_work', return_value=None)
        self.crossref = patcher.start()
        self.addCleanup(patcher.stop)
        mock.patch.object(shared, 'REQUEST_DELAY_SECONDS', 0).start()
        self.addCleanup(mock.patch.stopall)
        self.client = mock.Mock()
        self.client.lookup_by_doi.return_value = None

    def resolve(self, authorships=None, doi='10.9999/x', work_id=None, works_cache=None, **kw):
        paper = {'DOI': doi, 'OpenAlexWorkID': work_id, 'authorships': authorships}
        return script.resolve_authors(paper, works_cache or {}, kw.pop('client', self.client), self.tmp.name, **kw)

    def test_complete_stored_data_needs_no_network(self):
        self.assertEqual(len(self.resolve([ship('A B', OURS)])), 1)
        self.client.lookup_by_doi.assert_not_called()
        self.crossref.assert_not_called()

    def test_crosscheck_cache_used_before_network(self):
        got = self.resolve(works_cache={'10.9999/x': [ship('A B', OURS)]})
        self.assertEqual(got[0]['raw_affiliation_strings'], [OURS])
        self.client.lookup_by_doi.assert_not_called()

    def test_openalex_result_is_cached_and_refresh_ignores_it(self):
        self.client.lookup_by_doi.return_value = {'authorships': [ship('A B', OURS)]}
        self.assertEqual(self.resolve(), self.resolve())
        self.assertEqual(self.client.lookup_by_doi.call_count, 1)
        self.resolve(refresh=True)
        self.assertEqual(self.client.lookup_by_doi.call_count, 2)

    def test_failed_lookup_is_not_cached(self):
        self.assertEqual(self.resolve(), [])
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_work_id_used_without_doi(self):
        self.client.request.return_value = {'authorships': [ship('A B', OURS)]}
        self.assertEqual(len(self.resolve(doi=None, work_id='https://openalex.org/W123')), 1)
        self.client.request.assert_called_once_with('works/W123')

    def test_crossref_fallback(self):
        self.crossref.return_value = {'author': [
            {'given': 'Sara', 'family': 'Omar', 'affiliation': [{'name': OURS}]}]}
        got = self.resolve()
        self.assertEqual(got[0]['author']['display_name'], 'Sara Omar')
        self.assertEqual(got[0]['raw_affiliation_strings'], [OURS])

    def test_crossref_fills_gaps_only_for_the_same_person(self):
        stored = [ship('Ali Hassan', CAIRO), ship('Sara Omar'), ship('Huda Saleh')]
        self.crossref.return_value = {'author': [
            {'given': 'Ali', 'family': 'Hassan'},
            {'given': 'S.', 'family': 'Omar', 'affiliation': [{'name': OURS}]},
            {'given': 'Someone', 'family': 'Else', 'affiliation': [{'name': MEDICINE}]}]}
        self.assertEqual([e['raw_affiliation_strings'] for e in self.resolve(stored)], [[CAIRO], [OURS], []])

    def test_truncated_list_is_fetched_in_full(self):
        self.client.lookup_by_doi.return_value = {'authorships': [ship(f'A{i} B', OURS) for i in range(130)]}
        self.assertEqual(len(self.resolve([ship(f'A{i} B', OURS) for i in range(100)])), 130)

    def test_offline_makes_no_calls(self):
        self.assertEqual(self.resolve(client=None), [])
        self.crossref.assert_not_called()


class GuardTests(unittest.TestCase):
    def run_main(self, dsn, *argv, **env):
        clean = {k: v for k, v in os.environ.items() if k not in (
            'DATABASE_URL', 'LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS', 'CONTACT_EMAIL', 'LITRIX_CONTACT_EMAIL')}
        with mock.patch.dict(os.environ, {**clean, 'DATABASE_URL': dsn, **env}, clear=True), \
                mock.patch.object(sys, 'argv', ['x', '--tenant-slug', 'x', *argv]), \
                mock.patch.object(litrix_db, '_load_dotenv_once'), \
                mock.patch.object(litrix_db.psycopg2, 'connect') as connect, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                script.main()
        connect.assert_not_called()
        return ctx.exception

    def test_empty_database_url_refused_without_local(self):
        self.assertIsInstance(self.run_main('', '--offline'), litrix_db.ProductionGuardError)

    def test_non_local_host_refused(self):
        self.assertIsInstance(self.run_main('postgresql://u@db.example.invalid/x', '--offline'),
                              litrix_db.ProductionGuardError)

    def test_contact_email_required_unless_offline(self):
        self.assertIn('CONTACT_EMAIL', str(self.run_main(TEST_DSN)))

    def test_import_does_not_pull_in_modules_that_load_dotenv(self):
        self.assertNotIn('classification.classify', sys.modules)
        self.assertNotIn('audit_paper_venue_links', sys.modules)

    def test_unavailable_detector_stops_the_run(self):
        with mock.patch.object(script.matcher, '_is_albaha_segment', return_value=False):
            self.assertRaises(SystemExit, script.ensure_albaha_detector)

    def test_detector_placeholder_does_not_leak_into_environment(self):
        with mock.patch.dict(os.environ):
            del os.environ['DATABASE_URL']
            script.ensure_albaha_detector()
            self.assertNotIn('DATABASE_URL', os.environ)


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.conn = raw_conn()
        self.cur = self.conn.cursor()
        self.addCleanup(self.cleanup)
        for tid, slug in ((TENANT, 'student-candidates-test'), (OTHER_TENANT, 'student-candidates-other')):
            self.cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                             "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        self.cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID") '
                         "OVERRIDING SYSTEM VALUE VALUES (%s,'Computer Science',%s)", [DEPT_CS, TENANT])
        for uid, first, last, tenant, orcid, oa_id in [
            (PROF, 'Mohammed', 'Alghamdi', TENANT, '0000-0001-0000-0001', 'A111'),
            (NAMED, 'Huda', 'Saleh', TENANT, '0000-0001-0000-0002', None),
            (NO_ID, 'Omar', 'Nasser', TENANT, None, None),
            (OTHER_TENANT_USER, 'Layla', 'Harbi', OTHER_TENANT, None, None),
        ]:
            self.cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType",'
                             '"IsActive") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,\'Researcher\',TRUE)',
                             [uid, first, last, f't{uid}@example.com', tenant])
            self.cur.execute('INSERT INTO "Researcher" ("UserID","ORCID_ID","OpenAlex_AuthorID") VALUES (%s,%s,%s)',
                             [uid, orcid, oa_id])

        # Arabic names are matched against, never shown.
        self.cur.execute('UPDATE "Users" SET "FullName_Ar" = %s WHERE "UserID" = %s', ['محمد الغامدي', PROF])

        stored = [
            ship('M. A. Ghamdi', OURS, orcid='https://orcid.org/0000-0001-0000-0001'),   # PROF by ORCID
            ship('Mohamed G.', OURS, oa_id='https://openalex.org/A111'),                 # PROF by OpenAlex ID
            ship('Omar Nasser', OURS),                                                   # NO_ID by strict name
            ship('Huda Saleh', OURS, orcid='0000-0009-0000-0009', oa_id='A900'),         # namesake, other ORCID
            ship('Muhammad Alghamdy', UNI_ONLY, oa_id='A901'),                           # spelling variant of PROF
            ship('Reem Fahad', OURS, oa_id='A902', orcid='0000-0009-0000-0002'),
            ship('Layla Harbi', MEDICINE, oa_id='A903'),                                 # user of another tenant
            ship('Cairo Author', CAIRO, oa_id='A904'),                                   # not Al-Baha
        ]
        fetched = [ship('Reem F. Fahad', UNI_ONLY, oa_id='https://openalex.org/A902'), ship('Nobody Known')]
        self.fetched = {'authorships': fetched}
        for pid, doi, year, tenant, verified, excluded, ships in [
            (P_STORED, '10.9999/s1', YEAR, TENANT, True, None, stored),
            (P_FETCH, '10.9999/s2', YEAR, TENANT, True, None, None),
            (P_NO_ID, None, YEAR, TENANT, True, None, None),
            (P_EMPTY, '10.9999/s8', YEAR, TENANT, True, None, None),
            (P_OLD, '10.9999/s4', YEAR - 1, TENANT, True, None, [ship('Wrong Year', OURS)]),
            (P_UNVERIFIED, '10.9999/s5', YEAR, TENANT, False, None, [ship('Not Verified', OURS)]),
            (P_EXCLUDED, '10.9999/s6', YEAR, TENANT, True, 'duplicate', [ship('Excluded Paper', OURS)]),
            (P_OTHER_TENANT, '10.9999/s7', YEAR, OTHER_TENANT, True, None, [ship('Other Tenant', OURS)]),
        ]:
            self.cur.execute(
                'INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source",'
                '"AffiliationVerified","ExcludedReason","RawData_Log") OVERRIDING SYSTEM VALUE VALUES '
                "(%s,%s,%s,%s,%s,'Manual',%s,%s,%s::jsonb)",
                [pid, f'Paper {pid}', doi, year, tenant, verified, excluded,
                 json.dumps({'authorships': ships} if ships else {})])
        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","AuthorNameRaw") '
                         "VALUES (%s,%s,1,'M Alghamdi')", [P_FETCH, PROF])
        self.conn.commit()

    def cleanup(self):
        self.conn.rollback()
        self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', [PAPERS])
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', [PAPERS])
        self.cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', [USERS])
        self.cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', [USERS])
        self.cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = %s', [DEPT_CS])
        self.cur.execute('DELETE FROM "Tenant" WHERE "TenantID" = ANY(%s)', [[TENANT, OTHER_TENANT]])
        self.conn.commit()
        self.conn.close()

    def run_main(self):
        """main() for real, in a temp working directory; returns both CSVs
        as {filename: (header, rows)} plus the console text."""
        import openalex_client
        client = mock.Mock()
        client.lookup_by_doi.side_effect = lambda doi: self.fetched if doi == '10.9999/s2' else None
        sessions = []

        def db_spy():
            sessions.append(litrix_db.db())
            return sessions[-1]

        cwd, out = os.getcwd(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with mock.patch.object(litrix_db, '_load_dotenv_once'), \
                        mock.patch.object(script, 'db', db_spy), \
                        mock.patch.object(openalex_client, 'OpenAlexClient', return_value=client), \
                        mock.patch.object(shared, 'fetch_crossref_work', return_value=None), \
                        mock.patch.object(shared, 'REQUEST_DELAY_SECONDS', 0), \
                        mock.patch.dict(os.environ, {'CONTACT_EMAIL': 'test@example.com'}), \
                        mock.patch.object(sys, 'argv', ['x', '--tenant-slug', 'student-candidates-test',
                                                        '--year', str(YEAR)]), \
                        redirect_stdout(out):
                    script.main()
                files = {}
                folder = os.path.join('reports', f'student_candidates_{YEAR}')
                for name in os.listdir(folder):
                    with open(os.path.join(folder, name), newline='', encoding='utf-8') as f:
                        reader = csv.DictReader(f)
                        files[name] = (reader.fieldnames, list(reader))
            finally:
                os.chdir(cwd)
        self.assertEqual([(s.readonly, bool(s.closed)) for s in sessions], [(True, True)])
        return files, out.getvalue()

    def test_main_end_to_end(self):
        files, console = self.run_main()
        self.assertEqual(set(files), {'candidates.csv', 'papers_no_author_data.csv'})
        header, rows = files['candidates.csv']
        by_id = {r['OpenAlexAuthorID']: r for r in rows}

        # Matched users, the non-Al-Baha author and every out-of-scope paper are absent.
        self.assertEqual(set(by_id), {'A900', 'A901', 'A902', 'A903'})
        self.assertEqual({k: r['CollegeMatch'] for k, r in by_id.items()},
                         {'A900': 'yes', 'A901': 'unclear', 'A902': 'yes', 'A903': 'no'})

        # One row per author, merged over two papers by OpenAlex ID.
        reem = by_id['A902']
        self.assertEqual(reem['Name'], 'Reem Fahad | Reem F. Fahad')
        self.assertEqual(reem['Affiliation'], f'{OURS} | {UNI_ONLY}')
        self.assertEqual((reem['PaperCount'], reem['PaperIDs']), ('2', f'{P_STORED}; {P_FETCH}'))
        self.assertEqual(reem['FacultyCoAuthors'], 'Mohammed Alghamdi; Omar Nasser')
        self.assertEqual(reem['PossibleFacultyMatch'], '')

        # Spelling variant and same-name-different-ORCID stay listed, with a hint.
        self.assertEqual(by_id['A901']['PossibleFacultyMatch'], f'Mohammed Alghamdi (UserID {PROF})')
        self.assertEqual(by_id['A900']['PossibleFacultyMatch'], f'Huda Saleh (UserID {NAMED})')
        # A user of another tenant is unknown to this one, and is not leaked into the hint.
        self.assertEqual(by_id['A903']['PossibleFacultyMatch'], '')

        no_data = {int(r['PaperID']): (r['Reason'], r['AuthorsFound'], r['AuthorsWithAffiliation'])
                   for r in files['papers_no_author_data.csv'][1]}
        self.assertEqual(no_data, {P_FETCH: ('partial_affiliation_text', '2', '1'),
                                   P_NO_ID: ('no_identifier', '0', '0'),
                                   P_EMPTY: ('no_author_data', '0', '0')})

        self.assertNotRegex(' '.join(v for r in rows for v in r.values()), '[\u0600-\u06ff]')
        # Nobody is labelled a student in the data itself.
        self.assertNotIn('student', ' '.join(header + [v for r in rows for v in r.values()]).lower())
        self.assertIn('candidates for human review', console)

    def test_two_authors_with_the_same_name_as_a_user_stay_listed(self):
        # find_our_authorship() refuses an ambiguous name; neither may vanish.
        users = script.fetch_users(self.conn, TENANT)
        entries = shared.openalex_entries([ship('Omar Nasser', OURS, oa_id='A1'), ship('Omar Nasser', OURS, oa_id='A2')])
        self.assertEqual(script.matched_users(entries, users, {}), {})

    def test_linked_author_name_on_the_paper_is_a_strict_match(self):
        users = script.fetch_users(self.conn, TENANT)
        entries = shared.openalex_entries([ship('M Alghamdi', OURS)])
        self.assertEqual(script.matched_users(entries, users, {}), {})
        self.assertEqual(script.matched_users(entries, users, {PROF: 'M Alghamdi'}), {0: PROF})


if __name__ == '__main__':
    unittest.main(verbosity=2)
