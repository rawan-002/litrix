# Tests for the author identity check: author_identity_check.py, its hook in
# the affiliation verifier (cmd_verify), the review-queue field, and
# tools/audit_author_identity.py. Fixture rows are committed and deleted per
# test. No network: the tiers and the author lookups are always replaced.
#
# Hard requirement: DATABASE_URL is pinned to ::1:5433/litrix_mt_test before
# anything is imported -- never production, never Neon, never .env.
#
# How to run this file:
#   cd backend
#   python test_author_identity.py
import csv
import io
import json
import logging
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

TEST_DSN = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DATABASE_URL'] = TEST_DSN

BACKEND = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(BACKEND, 'citations'), os.path.join(BACKEND, 'tools'), BACKEND):
    sys.path.insert(0, _p)

import psycopg2  # noqa: E402

import affiliation_verifier as av  # noqa: E402
import audit_author_identity as audit  # noqa: E402
import author_affiliation as shared  # noqa: E402
import author_identity_check as check  # noqa: E402
import litrix_db  # noqa: E402

TENANT, OTHER_TENANT = 9905001, 9905002
DEPT = 9905010
ALGHAMDI, ANWAR, ALZAHRANI, KRICHEN, OUTSIDER = USERS = list(range(9905101, 9905106))
(P_MEDICINE, P_PHARMACY, P_ANWAR, P_SHIFTED, P_TWO, P_NO_DATA, P_GENUINE, P_NO_MATCH, P_MANUAL,
 P_UNLINKED, P_WAS_TRUE, P_FALSE, P_EXCLUDED) = PAPERS = list(range(9905201, 9905214))

OURS = 'Department of Computer Science, Faculty of Computing and Information, Al-Baha University, Saudi Arabia'
UNI_ONLY = 'Al-Baha University, Al-Baha 65528, Saudi Arabia'
MEDICINE = 'Department of Internal Medicine, Faculty of Medicine, Al-Baha University, Al-Baha, SAU'
PHARMACY = 'Department of Clinical Pharmacy, Faculty of Pharmacy, Al-Baha University, Al-Baha, Saudi Arabia'
ELSEWHERE = 'Faculty of Sciences, University of Lubumbashi, Democratic Republic of Congo'


def raw_conn():
    return psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')


def ship(name, *affiliations, orcid=None, oa_id=None, institution=None):
    return {'author': {'display_name': name, 'orcid': orcid, 'id': oa_id}, 'raw_author_name': name,
            'raw_affiliation_strings': list(affiliations),
            'institutions': [{'id': institution}] if institution else []}


def member(name, uid=1, orcid=None, oa_id=None):
    return {'UserID': uid, 'TenantID': 1, 'display': name, 'orcids': {orcid} - {None},
            'OpenAlex_AuthorID': oa_id, 'name_keys': [shared._name_key(name)]}


class CheckPaperTests(unittest.TestCase):
    PATTERNS = {1: [(1, 'Department of Computer Science'), (1, 'Computer Science Department')]}

    def paper(self, ships, *members):
        return check.check_paper(shared.openalex_entries(ships), list(members), self.PATTERNS)

    def status_of(self, *affiliations, **kw):
        return self.paper([ship('Sami Harbi', *affiliations, **kw)], member('Sami Harbi'))['status']

    def test_confirmed_affiliations(self):
        for text in (OURS, UNI_ONLY, 'جامعة الباحة، المملكة العربية السعودية', 'Assistant Professor, Al-Baha University',
                     'Computer Science, Al-Baha University', 'Dept. of Comput. Sci., Al-Baha Univ., Saudi Arabia',
                     'SNoopRG, College of Comp. Sc. & I.T., Albaha University',
                     'Department of Computer Science, Faculty of Science and Arts, Al-Baha University',
                     'Swansea University, United Kingdom and Al-Baha University, Saudi Arabia',
                     'Miracl Laboratory, University of Sfax, Tunisia & Al Baha University, Saudi Arabia'):
            with self.subTest(text=text):
                self.assertEqual(self.status_of(text), 'confirmed')

    def test_other_unit_affiliations(self):
        for text in (MEDICINE, PHARMACY, 'Internal Medicine, Al-Baha University, Al-Baha, SAU',
                     'Department of Biology, Al-Baha University', 'Endodontics, Al Baha University, SAU',
                     '4College of Science and Arts in Baljurashi, Al Baha University',
                     'قسم المحاسبة، جامعة الباحة', 'کلية التربية، جامعة الباحة'):
            with self.subTest(text=text):
                self.assertEqual(self.status_of(text), 'other_unit')

    def test_elsewhere_and_missing(self):
        self.assertEqual(self.status_of(ELSEWHERE), 'not_albaha')
        self.assertEqual(self.status_of(), 'no_data')
        self.assertEqual(self.paper([], member('Sami Harbi'))['status'], 'no_data')
        self.assertEqual(self.paper([ship('Other Person', OURS)], member('Sami Harbi'))['status'], 'no_match')
        self.assertIsNone(self.paper([ship('Other Person', OURS)])['status'])

    def test_misspelled_university_recognised_by_openalex(self):
        self.assertEqual(self.status_of('Albaha Unversity'), 'not_albaha')
        self.assertEqual(self.status_of('Albaha Unversity', institution='https://openalex.org/I52207611'), 'confirmed')

    def test_own_affiliation_decides_not_a_coauthors(self):
        result = self.paper([ship('Mohammed A. Alghamdi', MEDICINE), ship('Reem Fahad', OURS)],
                            member('Mohammed I. Alghamdi'))
        self.assertEqual((result['status'], result['possible_shift']), ('other_unit', True))

    def test_middle_initial_is_reported_never_decisive(self):
        for printed, affiliation, conflict, status in (
                ('Mohammed A. Alghamdi', MEDICINE, True, 'other_unit'),
                ('Mohammed A. Alghamdi', OURS, True, 'confirmed'),
                ('Mohammed I. Alghamdi', MEDICINE, False, 'other_unit'),
                ('Mohammed Alghamdi', OURS, None, 'confirmed')):
            with self.subTest(printed=printed, affiliation=affiliation):
                result = self.paper([ship(printed, affiliation)], member('Prof. Mohammed. I. Alghamdi'))
                self.assertEqual(result['members'][0]['middle_initial_conflict'], conflict)
                self.assertEqual(result['status'], status)

    def test_two_authors_with_the_name_never_hide_a_possible_match(self):
        result = self.paper([ship('Mohammed Alghamdi', MEDICINE), ship('M. Alghamdi', OURS)],
                            member('Mohammed Alghamdi'))
        self.assertEqual((result['status'], result['members'][0]['printed_name']), ('confirmed', 'M. Alghamdi'))

    def test_identifier_match_and_split_surname(self):
        by_id = self.paper([ship('S. H.', OURS, orcid='https://orcid.org/0000-0001')], member('Sami Harbi', orcid='0000-0001'))
        self.assertEqual(by_id['members'][0]['matched_by'], 'orcid')
        self.assertEqual(self.paper([ship('Mahmoud Abou Ghaly', OURS)], member('Mahmoud AbouGhaly'))['status'], 'confirmed')

    def test_one_confirmed_member_confirms_the_paper(self):
        result = self.paper([ship('Sami Harbi', MEDICINE), ship('Moez Krichen', OURS)],
                            member('Sami Harbi', 1), member('Moez Krichen', 2))
        self.assertEqual(result['status'], 'confirmed')
        self.assertEqual([m['status'] for m in result['members']], ['other_unit', 'confirmed'])

    def test_cut_short_author_list_is_no_data_not_no_match(self):
        result = self.paper([ship(f'Author{i} Person', OURS) for i in range(100)], member('Sami Harbi'))
        self.assertEqual((result['status'], result['members'][0]['reason']), ('no_data', 'author_list_cut_short'))


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.conn = raw_conn()
        self.cur = self.conn.cursor()
        self.addCleanup(self.cleanup)
        for tid, slug in ((TENANT, 'author-identity-test'), (OTHER_TENANT, 'author-identity-other')):
            self.cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                             "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        self.cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID") '
                         "OVERRIDING SYSTEM VALUE VALUES (%s,'Computer Science',%s)", [DEPT, TENANT])
        for uid, scholar, first, last, tenant in [
            (ALGHAMDI, 'Prof. Mohammed. I. Alghamdi', 'Mohammed', 'Alghamdi', TENANT),
            (ANWAR, 'Anwar Saeed Alsokari Alghamdi', 'Anwar', 'Alghamdi', TENANT),
            (ALZAHRANI, None, 'Abdullah', 'Alzahrani', TENANT),
            (KRICHEN, 'Moez Krichen', 'Moez', 'Krichen', TENANT),
            (OUTSIDER, 'Outside Tenant', 'Outside', 'Tenant', OTHER_TENANT),
        ]:
            self.cur.execute('INSERT INTO "Users" ("UserID","ScholarDisplayName","FirstName","LastName","Email",'
                             '"TenantID","UserType","IsActive") OVERRIDING SYSTEM VALUE '
                             "VALUES (%s,%s,%s,%s,%s,%s,'Researcher',TRUE)",
                             [uid, scholar, first, last, f't{uid}@example.com', tenant])
        manual = {'note': 'decided by a person'}
        for pid, verified, source, excluded, details, users, ships in [
            (P_MEDICINE, None, None, None, None, [ALGHAMDI, OUTSIDER],       # shaped like 6406
             [ship('Mohammed A Alghamdi', MEDICINE), ship('Some Student', MEDICINE)]),
            (P_PHARMACY, None, None, None, None, [ALZAHRANI], [ship('Abdullah Alzahrani', PHARMACY)]),   # 7888
            (P_ANWAR, None, None, None, None, [ANWAR],                       # 4843
             [ship('Anwar A Alghamdi', 'Faculty of Medicine, Al-Baha University, Al-Bahah, SAU',
                   'College of Medicine, King Saud Bin Abdulaziz University for Health Sciences, Jeddah, SAU')]),
            (P_SHIFTED, None, None, None, None, [KRICHEN],                   # genuine, affiliations swapped
             [ship('Moez Krichen', ELSEWHERE), ship('Congo Author', OURS)]),
            (P_TWO, None, None, None, None, [ALGHAMDI, KRICHEN],
             [ship('Mohammed Alghamdi', MEDICINE), ship('Moez Krichen', OURS)]),
            (P_NO_DATA, None, None, None, None, [KRICHEN], [ship('Moez Krichen')]),
            (P_GENUINE, None, None, None, None, [KRICHEN], [ship('Moez Krichen', UNI_ONLY)]),
            (P_NO_MATCH, None, None, None, None, [KRICHEN], [ship('Adil Alharthi', OURS)]),
            (P_MANUAL, True, 'manual-review', None, manual, [ALGHAMDI], [ship('Mohammed Alghamdi', MEDICINE)]),
            (P_UNLINKED, None, None, None, None, [], [ship('Mohammed Alghamdi', MEDICINE)]),
            (P_WAS_TRUE, True, 'openalex', None, {'verifier_version': av.VERIFIER_VERSION}, [ALGHAMDI],
             [ship('Mohammed Alghamdi', MEDICINE)]),
            (P_FALSE, False, 'openalex', None, None, [ALGHAMDI], [ship('Mohammed Alghamdi', ELSEWHERE)]),
            (P_EXCLUDED, True, 'openalex', 'wrong_author', None, [ALGHAMDI], [ship('Mohammed Alghamdi', MEDICINE)]),
        ]:
            self.cur.execute(
                'INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source",'
                '"AffiliationVerified","VerificationSource","ExcludedReason","VerificationDetails","RawData_Log") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,2025,%s,'Manual',%s,%s,%s,%s::jsonb,%s::jsonb)",
                [pid, f'Paper {pid}', f'10.9999/identity-{pid}', TENANT, verified, source, excluded,
                 json.dumps(details) if details else None, json.dumps({'authorships': ships})])
            for order, uid in enumerate(users, 1):
                self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","AuthorNameRaw") '
                                 "VALUES (%s,%s,%s,'M Alghamdi')", [pid, uid, order])
        self.conn.commit()

        # No test may reach the network.
        self.client = mock.Mock()
        self.client.lookup_by_doi.return_value = None
        for target, name, value in ((shared, 'SingleWorkClient', mock.Mock(return_value=self.client)),
                                    (shared, 'fetch_crossref_work', mock.Mock(return_value=None)),
                                    (shared, 'REQUEST_DELAY_SECONDS', 0)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def cleanup(self):
        self.conn.rollback()
        for sql, ids in (('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', USERS),
                         ('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', [DEPT]),
                         ('DELETE FROM "Tenant" WHERE "TenantID" = ANY(%s)', [TENANT, OTHER_TENANT])):
            self.cur.execute(sql, [ids])
        self.conn.commit()
        self.conn.close()

    # -- the verifier hook --------------------------------------------------

    def verify(self, *paper_ids, verdict=True, apply=True, **options):
        """cmd_verify() for real on these fixture papers; only the tiers are replaced."""
        args = Namespace(tier=None, source=None, limit=None, resume=True, re_verify=False, retry_pending=False,
                         apply=apply, paper_id=list(paper_ids))
        vars(args).update(options)
        result = av._result(verdict, 'openalex', 'fallback', {'reason': 'tier evidence'}, [{'tier': 'openalex'}],
                            decision_basis='openalex_albaha_match')
        with mock.patch.object(av, 'verify_paper', return_value=result) as tiers, redirect_stdout(io.StringIO()):
            av.cmd_verify(self.conn, args)
        return tiers.call_count

    def row(self, pid):
        self.cur.execute('SELECT "AffiliationVerified","VerificationSource","VerificationDetails" '
                         'FROM "ResearchPaper" WHERE "PaperID" = %s', [pid])
        return self.cur.fetchone()

    def test_namesakes_go_to_review_with_reason_and_evidence(self):
        self.verify(P_MEDICINE, P_PHARMACY, P_ANWAR, P_SHIFTED, P_NO_MATCH)
        for pid, status in ((P_MEDICINE, 'other_unit'), (P_PHARMACY, 'other_unit'), (P_ANWAR, 'other_unit'),
                            (P_SHIFTED, 'not_albaha'), (P_NO_MATCH, 'no_match')):
            with self.subTest(status=status, pid=pid):
                verified, source, details = self.row(pid)
                self.assertEqual((verified, source), (None, 'pending-review'))
                self.assertEqual(details['reason'], f'author_identity_{status}')
                self.assertEqual(details['identity_check']['status'], status)
                self.assertEqual(details['withheld_verdict']['decision_basis'], 'openalex_albaha_match')
                self.assertEqual(details['logic_revision'], '3.0.0-r4')
                self.assertEqual(details['verifier_version'], '3.0.0')
                self.assertEqual(details['evidence_trail'], [{'tier': 'openalex'}])
        first = self.row(P_MEDICINE)[2]['identity_check']['members'][0]
        self.assertEqual((first['printed_name'], first['affiliation'], first['source'], first['middle_initial_conflict']),
                         ('Mohammed A Alghamdi', MEDICINE, 'stored', True))
        # The genuine member with a shifted affiliation: a hint for the reviewer, never FALSE.
        self.assertTrue(self.row(P_SHIFTED)[2]['identity_check']['possible_shift'])

    def test_confirmed_papers_stay_true(self):
        self.verify(P_TWO, P_GENUINE)
        for pid in (P_TWO, P_GENUINE):
            verified, source, details = self.row(pid)
            self.assertEqual((verified, source, details['identity_check']['status']), (True, 'openalex', 'confirmed'))

    def test_no_data_keeps_the_verdict_and_is_recorded(self):
        self.verify(P_NO_DATA)
        verified, source, details = self.row(P_NO_DATA)
        self.assertEqual((verified, source, details['identity_check']['status']), (True, 'openalex', 'no_data'))
        self.client.lookup_by_doi.assert_called_once()

    def test_failed_check_keeps_the_verdict_and_is_recorded(self):
        with mock.patch.object(shared, 'resolve_authors', side_effect=RuntimeError('boom')):
            self.verify(P_MEDICINE)
        verified, _, details = self.row(P_MEDICINE)
        self.assertEqual((verified, details['identity_check']['status'], details['identity_check']['reason']),
                         (True, 'no_data', 'check_failed'))

    def test_paper_without_members_and_false_verdicts_are_untouched(self):
        self.verify(P_UNLINKED)
        self.assertIs(self.row(P_UNLINKED)[0], True)
        self.assertNotIn('identity_check', self.row(P_UNLINKED)[2])
        self.verify(P_MEDICINE, verdict=False)
        self.assertIs(self.row(P_MEDICINE)[0], False)
        self.assertNotIn('identity_check', self.row(P_MEDICINE)[2])

    def test_manual_review_and_already_verified_rows_are_not_selected(self):
        before = self.row(P_MANUAL), self.row(P_WAS_TRUE)
        self.assertEqual(self.verify(P_MANUAL, P_WAS_TRUE), 0)
        self.assertEqual(self.verify(P_MANUAL, re_verify=True), 0)
        self.assertEqual((self.row(P_MANUAL), self.row(P_WAS_TRUE)), before)

    def test_explicit_re_verify_keeps_an_existing_true_and_records_the_check(self):
        self.verify(P_WAS_TRUE, re_verify=True)
        verified, source, details = self.row(P_WAS_TRUE)
        self.assertEqual((verified, source, details['identity_check']['status']), (True, 'openalex', 'other_unit'))

    def test_dry_run_writes_nothing(self):
        before = self.row(P_MEDICINE)
        self.verify(P_MEDICINE, apply=False)
        self.assertEqual(self.row(P_MEDICINE), before)

    # -- the review queue ---------------------------------------------------

    def test_review_queue_shows_the_reason_for_own_members_only(self):
        from analytics.affiliation_review_service import list_null_affiliation_papers
        self.verify(P_MEDICINE)

        def queue(tenant):
            user = mock.Mock(tenant_id=tenant, has_litrix_perm=lambda p: True)
            papers, _ = list_null_affiliation_papers(self.cur, user, limit=200)
            return {p['paperId']: p['identityCheck'] for p in papers}

        own = queue(TENANT)
        self.assertIsNone(own[P_GENUINE])
        self.assertEqual((own[P_MEDICINE]['status'], own[P_MEDICINE]['possibleShift']), ('other_unit', False))
        shown, = own[P_MEDICINE]['members']
        self.assertEqual(shown, {
            'status': 'other_unit', 'affiliation': MEDICINE, 'middleInitialConflict': True,
            'message': 'Prof. Mohammed. I. Alghamdi: the author printed as "Mohammed A Alghamdi" '
                       'belongs to another Al-Baha college or unit.'})
        self.assertNotIn('Alghamdi', json.dumps(queue(OTHER_TENANT)[P_MEDICINE]))

    # -- the audit tool -----------------------------------------------------

    def test_audit_tool(self):
        sessions, out, cwd = [], io.StringIO(), os.getcwd()

        def db_spy():
            sessions.append(litrix_db.db())
            return sessions[-1]

        self.cur.execute('SELECT md5(string_agg(rp::text, \'|\' ORDER BY "PaperID")) FROM "ResearchPaper" rp')
        before = self.cur.fetchone()
        self.conn.commit()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with mock.patch.object(litrix_db, '_load_dotenv_once'), mock.patch.object(audit, 'db', db_spy), \
                        mock.patch.object(sys, 'argv', ['x', '--tenant-slug', 'author-identity-test', '--offline']), \
                        redirect_stdout(out):
                    audit.main()
                folder = os.path.join('reports', os.listdir('reports')[0])
                with open(os.path.join(folder, 'members.csv'), newline='', encoding='utf-8') as f:
                    rows = list(csv.DictReader(f))
                with open(os.path.join(folder, 'summary.json'), encoding='utf-8') as f:
                    summary = json.load(f)
            finally:
                os.chdir(cwd)
        self.assertEqual([(s.readonly, bool(s.closed)) for s in sessions], [(True, True)])
        self.cur.execute('SELECT md5(string_agg(rp::text, \'|\' ORDER BY "PaperID")) FROM "ResearchPaper" rp')
        self.assertEqual(self.cur.fetchone(), before)

        # Every official or undecided paper with a member of this tenant; not FALSE, excluded or unlinked ones.
        self.assertEqual({int(r['PaperID']) for r in rows}, set(PAPERS) - {P_UNLINKED, P_FALSE, P_EXCLUDED})
        self.assertNotIn(str(OUTSIDER), {r['UserID'] for r in rows})
        two = {int(r['UserID']): (r['Status'], r['PaperStatus']) for r in rows if r['PaperID'] == str(P_TWO)}
        self.assertEqual(two, {ALGHAMDI: ('other_unit', 'confirmed'), KRICHEN: ('confirmed', 'confirmed')})
        medicine, = [r for r in rows if r['PaperID'] == str(P_MEDICINE)]
        self.assertEqual((medicine['Verdict'], medicine['PrintedName'], medicine['Affiliation'], medicine['Source'],
                          medicine['MiddleInitialConflict']),
                         ('undecided', 'Mohammed A Alghamdi', MEDICINE, 'stored', 'yes'))
        self.assertEqual(summary['official']['to_review'], [P_MANUAL, P_WAS_TRUE])
        self.assertEqual(summary['undecided']['to_review'], [P_MEDICINE, P_PHARMACY, P_ANWAR, P_SHIFTED, P_NO_MATCH])
        self.assertEqual((summary['undecided']['confirmed'], summary['undecided']['no_data']), (2, 1))


class AuditGuardTests(unittest.TestCase):
    def run_main(self, dsn, *argv):
        clean = {k: v for k, v in os.environ.items() if k not in (
            'DATABASE_URL', 'LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS', 'CONTACT_EMAIL', 'LITRIX_CONTACT_EMAIL')}
        with mock.patch.dict(os.environ, {**clean, 'DATABASE_URL': dsn}, clear=True), \
                mock.patch.object(sys, 'argv', ['x', '--tenant-slug', 'x', *argv]), \
                mock.patch.object(litrix_db, '_load_dotenv_once'), \
                mock.patch.object(litrix_db.psycopg2, 'connect') as connect, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                audit.main()
        connect.assert_not_called()
        return ctx.exception

    def test_guards(self):
        self.assertIsInstance(self.run_main('', '--offline'), litrix_db.ProductionGuardError)
        self.assertIsInstance(self.run_main('postgresql://u@db.example.invalid/x', '--offline'),
                              litrix_db.ProductionGuardError)
        self.assertIn('CONTACT_EMAIL', str(self.run_main(TEST_DSN)))


class SingleWorkClientTests(unittest.TestCase):
    def test_one_attempt_and_no_contact_address_unless_configured(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ('CONTACT_EMAIL', 'LITRIX_CONTACT_EMAIL', 'OPENALEX_API_KEY')}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(shared.requests, 'get', return_value=mock.Mock(status_code=429)) as get:
            self.assertIsNone(shared.SingleWorkClient().lookup_by_doi('10.1/x'))
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs['params'], {})
        self.assertNotIn('@', str(get.call_args))


if __name__ == '__main__':
    unittest.main(verbosity=2)
