"""The Web of Science import page (analytics/wos_import_views.py, wos_service/).

    cd backend
    python analytics/tests/test_wos_import_page.py

Every row lives in one transaction that is rolled back after each test. Connects only to
::1:5433/litrix_mt_test. The uploaded files are real .xls files with invented data. Any
network call fails the test.
"""
import io
import json
import os
import socket
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [BACKEND, os.path.join(BACKEND, 'tools'), os.path.dirname(os.path.abspath(__file__))]
os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()
import psycopg2  # noqa: E402
from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402
from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from django.urls import resolve  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import author_linking  # noqa: E402
from wos_export import NEW_PAPER_COLUMNS  # noqa: E402
from wos_service import new_papers, upload  # noqa: E402
from wos_service.address_unit import unit_of  # noqa: E402
from wos_xls import ALBAHA, ELSEWHERE, HEADER, export, record  # noqa: E402

TENANT, OTHER_TENANT = 9908001, 9908002
SAMI, LINA, OMAR, FOREIGN, ADMIN = 9908101, 9908102, 9908103, 9908104, 9908105
SAMI_RID, LINA_ORCID = 'AAA-1111-2020', '0000-0002-1825-0097'
SAMI_NAME, LINA_NAME = 'Harbiqui, Sami', 'Zahranova, Lina'
SAMI_PROOF = f'{SAMI_NAME}/{SAMI_RID}'
LINA_PROOF = f'{LINA_NAME}/{LINA_ORCID}'
JOURNAL = 9908301


class PageTest(unittest.TestCase):
    def setUp(self):
        self.atomic = transaction.atomic()
        self.atomic.__enter__()
        self.addCleanup(self._roll_back)
        self.cur = connection.cursor()
        real = socket.socket.connect

        def local_only(sock, address):
            self.assertIn(address[0], ('::1', '127.0.0.1', 'localhost'), 'network call')
            return real(sock, address)
        patcher = mock.patch.object(socket.socket, 'connect', local_only)
        patcher.start()
        self.addCleanup(patcher.stop)
        for tenant, slug in ((TENANT, 'wos-page-test'), (OTHER_TENANT, 'wos-page-other')):
            self.run_sql('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                         "VALUES (%s,%s,%s,'active')", tenant, slug, slug)
        for uid, first, last, tenant, rid, orcid in (
                (SAMI, 'Sami', 'Harbiqui', TENANT, SAMI_RID, None), (LINA, 'Lina', 'Zahranova', TENANT, None, LINA_ORCID),
                (OMAR, 'Omar', 'Qahtanel', TENANT, None, None), (FOREIGN, 'Fadi', 'Foreigner', OTHER_TENANT, None, None),
                (ADMIN, 'Ada', 'Adminson', TENANT, None, None)):
            self.run_sql('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive",'
                         '"WosResearcherID","Orcid_ID") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,%s,TRUE,%s,%s)',
                         uid, first, last, f'wosup{uid}@example.test', tenant, 'Admin' if uid == ADMIN else 'Researcher',
                         rid, orcid)
        self.run_sql('INSERT INTO "Journals" ("JournalID","JournalName","ISSN_Print","VenueType") OVERRIDING SYSTEM VALUE '
                     "VALUES (%s,'Invented Journal Of Tests','9999-0017','Journal')", JOURNAL)

    def _roll_back(self):
        transaction.set_rollback(True)
        self.atomic.__exit__(None, None, None)

    # -- helpers ----------------------------------------------------------------

    def run_sql(self, sql, *params):
        self.cur.execute(sql, params)
        return self.cur.fetchall() if self.cur.description else self.cur.rowcount

    def paper(self, title, doi=None, year=2025, users=(), tenant=TENANT, **columns):
        columns = {'Title': title, 'DOI': doi, 'PubYear': year, 'TenantID': tenant, 'Source': 'Manual',
                   'AffiliationVerified': True, **columns}
        names = ', '.join(f'"{c}"' for c in columns)
        pid = self.run_sql(f'INSERT INTO "ResearchPaper" ({names}) VALUES ({", ".join(["%s"] * len(columns))}) '
                           'RETURNING "PaperID"', *columns.values())[0][0]
        for uid in users:
            self.run_sql('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","MappingCriteria") VALUES (%s,%s,1,%s)',
                         pid, uid, 'scholar_id_verified')
        return pid

    def request(self, action, method='post', files=(), user=None, **data):
        path = f'/api/wos-import/{action}'
        make = getattr(RequestFactory(), method)
        data['files'] = [SimpleUploadedFile(name, content) for name, content in files]
        req = make(path, data if method == 'post' else {})
        req.user = user or self.user('trigger_sync')
        match = resolve(path.removeprefix('/api'), urlconf='analytics.urls')
        response = match.func(req, **match.kwargs)
        return response

    @staticmethod
    def user(*permissions, user_type='Admin', tenant=TENANT):
        return SimpleNamespace(user_id=ADMIN, tenant_id=tenant, user_type=user_type, is_authenticated=True, is_active=True,
                               has_litrix_perm=lambda p: p in permissions, get_full_name=lambda: 'Ada Adminson')

    def preview(self, *records, **kw):
        self.file = [('export.xls', export(*records))]
        response = self.request('preview/', files=self.file, **kw)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(sum(response.data['counts'].values()), len(response.data['items']))
        return response.data['items']

    def one(self, *args, **kw):
        item, = self.preview(record(*args, **kw))
        return item

    def do_import(self, items, files=None, **kw):
        return self.request('import/', files=files or self.file, selection=json.dumps({i['id']: i['hash'] for i in items}), **kw)

    def imported(self, *records):
        response = self.do_import([i for i in self.preview(*records) if i['selectable']])
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def codes(self, item):
        return [r['code'] for r in item['reasons']]

    def database(self):
        """Everything an import could touch."""
        return [self.run_sql(f'SELECT count(*), md5(string_agg(t::text, \'|\' ORDER BY t::text)) FROM "{t}" t') for t in (
            'ResearchPaper', 'Authors', 'PaperWosRecord', 'AuthorReviewQueue', 'ImportRun', 'PaperImportRecord',
            'PaperFieldProvenance', 'AuditLog', 'Journals', 'Users')]

    def links(self, pid):
        return dict(self.run_sql('SELECT "UserID", "AuthorOrder" FROM "Authors" WHERE "PaperID"=%s AND "UserID" IS NOT NULL', pid))

    def queue(self, pid):
        return sorted(self.run_sql('SELECT "SuggestedUserID", "SuggestedCriteria", "Status" FROM "AuthorReviewQueue" '
                                   'WHERE "PaperID"=%s', pid))


class GroupTests(PageTest):
    def test_ready_by_researcher_id_and_by_orcid(self):
        a, b = self.preview(
            record(1, 'A study of invented engines', {SAMI_NAME: ALBAHA, 'Berg, Ola': ELSEWHERE}, rids=SAMI_PROOF),
            record(2, 'Another study of silent rivers', {'Berg, Ola': ELSEWHERE, LINA_NAME: ALBAHA}, orcids=LINA_PROOF))
        self.assertEqual([a['group'], b['group']], ['ready', 'ready'])
        self.assertEqual([(m['name'], m['matchedBy'], m['addresses']) for m in a['members'] + b['members']],
                         [('Sami Harbiqui', 'ResearcherID', [ALBAHA]), ('Lina Zahranova', 'ORCID', [ALBAHA])])
        self.assertEqual(b['albahaAuthors'], [{'name': LINA_NAME, 'addresses': [ALBAHA]}])
        self.assertTrue(a['selectable'] and b['selectable'])
        self.assertEqual((a['journal'], a['year'], a['documentType'], a['doi']),
                         ('INVENTED JOURNAL OF TESTS', 2025, 'Article', '10.9999/wosup.1'))

    def test_only_the_name(self):
        item = self.one(3, 'Name only paper about lakes', {'Qahtanel, Omar': ALBAHA})
        self.assertEqual((item['group'], item['members'][0]['matchedBy'], self.codes(item), item['selectable']),
                         ('review', 'Not proven', ['member_not_proven'], True))
        self.assertIn('Only the name agrees', item['members'][0]['reason'])

    def test_a_namesake_somewhere_else_is_nobody(self):
        item = self.one(4, 'Namesake in Oslo writes about snow', {'Qahtanel, Omar': ELSEWHERE, 'Berg, Ola': ALBAHA})
        self.assertEqual((item['group'], self.codes(item)), ('skipped', ['no_member']))

    def test_unit_of_an_abbreviated_address(self):
        for expected, units in {
            'other': ('Fac Med', 'Coll Sci, Dept Chem', 'Dept Phys', 'Sch Engn', 'Fac Appl Med Sci', 'Internal Med Dept',
                      'Internal Med', 'Fac Educ', 'Coll Business Adm', 'Appl Coll, Dept Nutr',
                      'Fac Nursing', 'Fac Med, Dept Med Genet', 'Faculty of Medicine, Department of Surgery'),
            'ours': ('Dept Comp Sci', 'Fac Comp & Informat', 'Fac Sci & Arts, Dept Comp Sci', 'FCSIT', 'Fac CSIT', 'Coll CS & IT',
                     'Dept Informat Technol', 'Dept Software Engn', 'Dept Cyber Secur', 'Syst & Networks Dept',
                     'Fac Engn, Dept Comp Engn', 'Fac Med, Dept Hlth Informat', 'Dept AI', 'Department of Computer Science'),
            'unclear': ('Al Aqiq', 'POB 1988', 'Appl Coll', 'Dept Qwerty', 'Fac Sci, Dept Cmp Sci', 'Vice Deanship Dev'),
        }.items():
            for unit in units:
                for university in ('Al Baha Univ', 'AI Baha Univ'):
                    self.assertEqual(unit_of(f'{university}, {unit}, Al Baha 65779, Saudi Arabia'), expected, unit)
        self.assertEqual(unit_of('Al Baha Univ, Al Baha, Saudi Arabia'), 'unclear')

    def test_a_science_and_arts_college_needs_a_department(self):
        for address, expected in (('Al Baha Univ, Fac Sci & Arts Baljurashi, POB 1988, Al Baha', 'unclear'),
                                  ('Al Baha Univ, Coll Arts & Sci Al Mandaq, Al Bahah', 'unclear'),
                                  ('Al Baha Univ, Fac Sci & Arts Almakhwah, Dept Chem, Al Baha', 'other'),
                                  ('Al Baha Univ, Fac Sci & Arts, Dept Comp Sci, Qilwah', 'ours'),
                                  ('Al Baha Univ, Fac Sci, Al Baha', 'other')):
            self.assertEqual(unit_of(address), expected, address)

    def test_a_namesake_from_another_college_is_not_suggested(self):
        name, med = 'Qahtanel, Omar', 'Al Baha Univ, Fac Med, Al Baha, Saudi Arabia'
        item = self.one(100, 'Heart valves of invented patients', {name: med, 'Berg, Ola': ELSEWHERE})
        self.assertEqual((item['group'], self.codes(item), item['selectable']), ('skipped', ['other_college'], False))
        self.assertEqual(item['reasons'][0]['text'], "The name is like a member's, but the printed address is another college.")
        self.assertEqual([(m['name'], m['printedName'], m['addresses']) for m in item['members']], [('Omar Qahtanel', name, [med])])

    def test_a_namesake_stays_in_review_unless_every_address_is_another_college(self):
        name, med, bare = 'Qahtanel, Omar', 'Al Baha Univ, Fac Med, Al Baha', 'Al Baha Univ, Al Baha, Saudi Arabia'
        for n, addresses in enumerate((
                [ALBAHA], [bare], ['Al Baha Univ, Dept Qwerty, Al Baha'], ['Al Baha Univ, Fac Sci & Arts, Dept Comp Sci, Qilwah'],
                [med, bare], [med, ALBAHA]), 101):
            with self.subTest(addresses):
                item, = self.preview(record(n, 'Heart valves of invented patients', {name: ''},
                                            Addresses='; '.join(f'[{name}] {a}' for a in addresses)))
                self.assertEqual((item['group'], self.codes(item)), ('review', ['member_not_proven']))
        item = self.one(107, 'Heart valves of invented patients', {name: '', 'Berg, Ola': ALBAHA})    # no address
        self.assertEqual(item['group'], 'review')

    def test_an_identifier_needs_the_authors_own_address(self):
        """Web of Science gives the ResearcherID of a member to a namesake in a hospital or
        in another college."""
        pharm, bare = 'Al Baha Univ, Fac Pharm, Al Baha, Saudi Arabia', 'Al Baha Univ, Al Baha, Saudi Arabia'
        hospital = 'Prince Invented Bin Saud Hosp, Lab Dept, Al Baha, Saudi Arabia'
        cases = (([hospital], 'identifier_not_albaha'), ([ELSEWHERE], 'identifier_not_albaha'), ([], 'identifier_not_albaha'),
                 ([pharm], 'identifier_other_college'), ([ELSEWHERE, pharm], 'identifier_other_college'),
                 ([bare], None), ([ALBAHA], None), ([pharm, bare], None), ([ELSEWHERE, ALBAHA], None))
        n = 110
        for uid, name, proof in ((SAMI, SAMI_NAME, {'rids': SAMI_PROOF}), (LINA, LINA_NAME, {'orcids': LINA_PROOF})):
            for addresses, reason in cases:
                n += 1
                with self.subTest(name=name, addresses=addresses):
                    # The co-author is at Al-Baha in every case.
                    row = record(n, 'Heart valves of invented patients', {'Berg, Ola': ALBAHA, name: ''}, **proof, Addresses='; '.join(
                        [f'[Berg, Ola] {ALBAHA}'] + [f'[{name}] {a}' for a in addresses]))
                    item, = self.preview(row)
                    self.assertEqual((item['group'], item['selectable'], [(m['userId'], m['reason']) for m in item['members']]),
                                     ('review' if reason else 'ready', True, [(uid, author_linking.REASONS.get(reason))]))
        self.assertEqual(author_linking.REASONS['identifier_not_albaha'],
                         "The identifier matches, but the author's own printed address is not Al-Baha University")
        self.assertEqual(author_linking.REASONS['identifier_other_college'],
                         'The identifier matches, but the printed address is another college')
        for n, (name, address, reason) in enumerate(((SAMI_NAME, hospital, 'identifier_not_albaha'),
                                                     (SAMI_NAME, pharm, 'identifier_other_college')), 130):
            title = ('Blood tests in an invented hospital', 'Tablets from an invented pharmacy')[n - 130]
            pid = self.imported(record(n, title, {'Berg, Ola': ALBAHA, name: address}, rids=SAMI_PROOF))['papers'][0]['paperId']
            self.assertEqual((self.links(pid), self.queue(pid)), ({}, [(SAMI, reason, 'PENDING')]))
            self.assertEqual(self.run_sql('SELECT "AffiliationVerified" FROM "ResearchPaper" WHERE "PaperID"=%s', pid), [(None,)])

    def test_a_proven_member_is_not_held_by_a_mixed_identifier_of_another(self):
        pharm = 'Al Baha Univ, Fac Pharm, Al Baha, Saudi Arabia'
        pid = self.imported(record(132, 'One member and one namesake', {SAMI_NAME: pharm, LINA_NAME: ALBAHA}, rids=SAMI_PROOF,
                                   orcids=LINA_PROOF))['papers'][0]['paperId']
        self.assertEqual((self.links(pid), self.queue(pid)), ({LINA: 2}, [(SAMI, 'identifier_other_college', 'PENDING')]))

    def test_a_paper_with_very_many_authors(self):
        def big(n, member, **ids):
            # As Web of Science prints it: the address cell is cut off, most authors have none.
            crowd = [f'{a}{b}ov, {c}{d}' for a in ('Bel', 'Dor', 'Kar', 'Mil', 'Pet', 'Ros', 'Tam') for b in ('an', 'es', 'ik', 'ol', 'ur')
                     for c in ('Al', 'Bo', 'Ce', 'Di', 'Ed', 'Fa', 'Gu') for d in ('ba', 'de', 'fi', 'go', 'lu', 'na', 'ri')][:1699]
            rids = [f'{name.replace(",", "")}/BBB-{1000 + i}-2021' for i, name in enumerate(crowd)]
            return record(n, 'Particles seen by an invented detector', {**{name: '' for name in crowd}, 'Berg, Ola': ALBAHA, **member},
                          rids='; '.join(rids + ids.pop('rids', [])), **ids)
        start = time.perf_counter()
        item, = self.preview(big(140, {SAMI_NAME: ALBAHA}, rids=[SAMI_PROOF]))
        self.assertLess(time.perf_counter() - start, 2)
        self.assertEqual((item['authorCount'], item['group'], [m['matchedBy'] for m in item['members']]), (1701, 'ready', ['ResearcherID']))
        item, = self.preview(big(141, {SAMI_NAME: ALBAHA}, rids=[SAMI_PROOF.upper()]))              # other capitals
        self.assertEqual(item['group'], 'ready')
        item, = self.preview(big(142, {SAMI_NAME: ALBAHA}, rids=[f'Harbiqui, S/{SAMI_RID}']))       # not placed: only the name
        self.assertEqual((item['group'], self.codes(item)), ('review', ['member_not_proven']))
        item, = self.preview(big(143, {SAMI_NAME: ''}, rids=[SAMI_PROOF]))
        self.assertEqual((item['group'], item['members'][0]['reason']), ('review', author_linking.REASONS['identifier_not_albaha']))
        item, = self.preview(big(144, {'Qahtanel, Omar': ''}))                                      # a name without an address
        self.assertEqual((item['group'], self.codes(item)), ('skipped', ['no_member']))
        item, = self.preview(big(145, {'Qahtanel, Omar': ALBAHA}))
        self.assertEqual((item['group'], self.codes(item)), ('review', ['member_not_proven']))

    def test_namesake_with_a_mixed_researcher_id(self):
        """Web of Science put the member's ResearcherID beside somebody else."""
        item = self.one(5, 'A paper by somebody else entirely', {'Tariqson, Walid': ALBAHA}, rids=f'Tariqson, Walid/{SAMI_RID}')
        self.assertEqual((item['group'], item['selectable']), ('review', True))
        self.assertEqual(item['members'][0]['reason'], author_linking.REASONS['researcher_id_other_name'])

    def test_identifiers_disagree(self):
        cases = {
            'printed_orcid_differs': dict(rids=f'{LINA_NAME}/AAC-3333-2021', orcids=f'{LINA_NAME}/0000-0001-5109-3700'),
            'researcher_id_differs': dict(rids=f'{LINA_NAME}/AAC-4444-2021', orcids=LINA_PROOF)}
        for n, (reason, ids) in enumerate(cases.items(), 10):
            self.run_sql('UPDATE "Users" SET "WosResearcherID" = %s WHERE "UserID" = %s', 'AAC-3333-2021', LINA)
            with self.subTest(reason):
                item = self.one(n, f'Disagreeing identifiers number {n}', {LINA_NAME: ALBAHA}, **ids)
                self.assertEqual((item['group'], item['members'][0]['reason']), ('review', author_linking.REASONS[reason]))
        both = self.one(13, 'One author with the identifiers of two members', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF,
                        orcids=f'{SAMI_NAME}/{LINA_ORCID}')
        self.assertEqual((both['group'], {m['reason'] for m in both['members']}),
                         ('review', {author_linking.REASONS['identifier_conflict']}))

    def test_another_middle_initial_goes_to_review(self):
        """Web of Science mixes namesakes: "Alghamdi, M.I." can carry the identifier of
        Mohammed Yahya Alghamdi."""
        self.run_sql('UPDATE "Users" SET "MiddleName" = %s WHERE "UserID" IN (%s, %s)', 'Yahya', SAMI, LINA)
        for n, uid, name, ids in ((14, SAMI, 'Harbiqui, S. I.', {'rids': f'Harbiqui, S. I./{SAMI_RID}'}),
                                  (15, LINA, 'Zahranova, L. I.', {'orcids': f'Zahranova, L. I./{LINA_ORCID}'})):
            with self.subTest(name):
                row = record(n, ('Bridges over quiet valleys', 'Moths of the northern coast')[n - 14], {name: ALBAHA}, **ids)
                item, = self.preview(row)
                self.assertEqual((item['group'], item['selectable'], item['members'][0]['reason']),
                                 ('review', True, author_linking.REASONS['middle_initial_differs']))
                pid = self.do_import([item]).data['papers'][0]['paperId']
                self.assertEqual((self.links(pid), self.queue(pid)), ({}, [(uid, 'middle_initial_differs', 'PENDING')]))
                self.assertEqual(self.run_sql('SELECT "AffiliationVerified" FROM "ResearchPaper" WHERE "PaperID"=%s', pid),
                                 [(None,)])

    def test_the_same_or_no_middle_initial_stays_ready(self):
        for n, middle, name in ((16, None, 'Harbiqui, S. I.'), (17, 'Yahya', 'Harbiqui, Sami'), (18, 'Yahya', 'Harbiqui, S. Y.')):
            with self.subTest(middle=middle, name=name):
                self.run_sql('UPDATE "Users" SET "MiddleName" = %s WHERE "UserID" = %s', middle, SAMI)
                item = self.one(n, 'Bridges over quiet valleys', {name: ALBAHA}, rids=f'{name}/{SAMI_RID}')
                self.assertEqual((item['group'], item['members'][0]['matchedBy']), ('ready', 'ResearcherID'))

    def test_very_similar_title(self):
        pid = self.paper('Deep learning for the detection of invented plant diseases')
        item = self.one(20, 'Deep learning for the detection of invented plant disease', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
        self.assertEqual((item['group'], self.codes(item), item['paper']['paperId'], item['selectable']),
                         ('review', ['similar_title'], pid, True))
        # The unique title index would refuse exactly the same title, whatever the year.
        old = self.paper('The very same title in another decade', year=2015)
        item = self.one(21, 'The very same title in another decade', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
        self.assertEqual((item['group'], item['paper']['paperId'], item['selectable']), ('review', old, False))
        self.assertIn(f'PaperID {old} has exactly the same title', item['reasons'][0]['text'])

    def test_same_title_with_another_doi_is_not_guessed(self):
        pid = self.paper('One title and two different identifiers', '10.9999/other')
        item = self.one(22, 'One title and two different identifiers', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
        self.assertEqual((item['group'], self.codes(item), item['paper']['paperId'], item['selectable']),
                         ('review', ['doi_conflict'], pid, False))

    def test_the_same_paper_twice_in_the_file(self):
        rows = [record(n, 'A single paper with two record numbers', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF, DOI='') for n in (23, 24)]
        first, second = self.preview(*rows)
        self.assertEqual((first['group'], second['group'], second['selectable']), ('ready', 'review', False))
        self.assertEqual(len(self.preview(rows[0], rows[0])), 1)

    def test_book_role(self):
        whole = dict(kind='Book', year=2024)
        me = {SAMI_NAME: ALBAHA}
        editor = self.one(30, 'Handbook of invented things', {'Berg, Ola': ALBAHA, **me}, rids=SAMI_PROOF, **whole,
                          **{'Book Editors': 'Harbiqui, Sami; Berg, Ola'})
        self.assertEqual((editor['group'], self.codes(editor)), ('review', ['book_role_unclear']))
        self.assertEqual(self.one(31, 'My own invented monograph', me, rids=SAMI_PROOF, **whole)['group'], 'ready')
        book = self.paper('A counted invented book', '10.9999/book', users=[SAMI])
        chapter = dict(kind='Article; Book Chapter', DOI='10.9999/book.ch3', rids=SAMI_PROOF)
        self.assertEqual(self.codes(self.one(32, 'Chapter three of it', me, **chapter)), ['book_part_unclear'])
        authored = self.one(33, 'Chapter three of it', me, **chapter, **{'Book Author Full Names': SAMI_NAME})
        self.assertEqual((authored['group'], self.codes(authored)), ('skipped', ['part_of_counted_book']))
        edited = self.one(34, 'Chapter three of it', me, **chapter, **{'Book Editors': 'Berg, O'})
        self.assertEqual(edited['group'], 'ready')
        self.assertIsNone(self.run_sql('SELECT "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID"=%s', book)[0][0])

    def test_not_imported(self):
        me = {SAMI_NAME: ALBAHA}
        thanks = {'Funding Text': 'We thank Al-Baha University', 'Abstract': 'Al-Baha University'}
        for n, code, args in (
                (40, 'no_member', dict(authors={'Berg, Ola': ALBAHA})),
                (41, 'no_albaha_address', dict(authors={SAMI_NAME: ELSEWHERE}, rids=SAMI_PROOF, **thanks)),
                (42, 'no_albaha_address', dict(authors={SAMI_NAME: ''}, rids=SAMI_PROOF, **thanks)),
                (43, 'not_paper', dict(authors=me, rids=SAMI_PROOF, kind='Correction')),
                (44, 'not_paper', dict(authors=me, rids=SAMI_PROOF, kind='Retraction')),
                (45, 'not_paper', dict(authors=me, rids=SAMI_PROOF, kind='Article; Retracted Publication')),
                (46, 'not_paper', dict(authors=me, rids=SAMI_PROOF, kind='Meeting Abstract')),
                (47, 'preprint', dict(authors=me, rids=SAMI_PROOF, DOI='10.48550/arxiv.1', **{'Source Title': 'arXiv'}))):
            with self.subTest(n=n, code=code):
                item = self.one(n, f'Invented paper number {n}', **args)
                self.assertEqual((item['group'], self.codes(item), item['selectable']), ('skipped', [code], False))
        item = self.one(48, 'Correction to: an invented paper', me, rids=SAMI_PROOF)
        self.assertEqual(self.codes(item), ['not_paper'])                  # the title filter
        item = self.one(49, 'A letter about invented things', me, rids=SAMI_PROOF, kind='Letter')
        self.assertEqual((item['group'], self.codes(item)), ('review', ['document_type']))

    def test_a_correction_never_matches_the_paper_it_corrects(self):
        self.paper('A corrected invented paper', users=[SAMI])
        item = self.one(50, 'A corrected invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF, kind='Correction', DOI='')
        self.assertEqual(self.codes(item), ['not_paper'])

    def test_a_paper_of_another_tenant(self):
        self.paper('A foreign invented paper', '10.9999/wosup.51', tenant=OTHER_TENANT, users=[FOREIGN])
        item = self.one(51, 'A foreign invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
        self.assertEqual((item['group'], self.codes(item), item['paper']), ('skipped', ['not_available'], None))
        self.assertNotIn('foreign', json.dumps(item['reasons']).lower())

    def test_early_access(self):
        item = self.one(52, 'An invented paper without an issue', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF, year=2026,
                        kind='Article; Early Access', Volume='', Issue='', **{'Publication Date': '2026 NOV 24'})
        self.assertEqual((item['group'], item['year'], item['published']), ('ready', 2026, '2026-11-24'))
        self.assertIn('Early access', item['notes'][0])


class StoredTests(PageTest):
    def test_what_would_be_added(self):
        pid = self.paper('A stored invented paper', '10.9999/WOSUP.60', users=[SAMI])
        item = self.one(60, 'A stored invented paper', {SAMI_NAME: ALBAHA})
        self.assertEqual((item['group'], item['paper']['paperId'], item['selectable']), ('stored', pid, True))
        self.assertEqual([a['label'] for a in item['adds']],
                         ['WoS record', 'Indexes', 'Printed address of Sami Harbiqui', 'Publication date'])
        self.assertEqual(item['adds'][3]['value'], '2025-03-14')

    def test_import_changes_nothing_else(self):
        pid = self.paper('A stored invented paper', '10.9999/wosup.61', year=2024, users=[SAMI], RawData_Log='{"cited_by_count": 9}')
        columns = '''"Title", "PubYear", "DOI", "JournalID", "RawData_Log", "AffiliationVerified", "ExcludedReason", "PubDate"'''
        before = self.run_sql(f'SELECT {columns} FROM "ResearchPaper" WHERE "PaperID"=%s', pid)
        authors = self.run_sql('SELECT * FROM "Authors" WHERE "PaperID"=%s', pid)
        item = self.one(61, 'A stored invented paper', {SAMI_NAME: ALBAHA, LINA_NAME: ALBAHA}, orcids=LINA_PROOF)
        self.assertIn('The stored year is 2024, Web of Science says 2025', ' '.join(item['notes']))
        self.assertIn('Lina Zahranova is on this paper (ORCID) but is not linked', ' '.join(item['notes']))
        self.assertEqual(self.do_import([item]).status_code, 201)
        self.assertEqual(self.run_sql(f'SELECT {columns} FROM "ResearchPaper" WHERE "PaperID"=%s', pid), before)
        self.assertEqual(self.run_sql('SELECT * FROM "Authors" WHERE "PaperID"=%s', pid), authors)
        self.assertEqual(self.run_sql('SELECT "WosID" FROM "PaperWosRecord" WHERE "PaperID"=%s', pid)[0][0], item['id'])

    def test_match_by_doi_then_wos_id_then_title(self):
        by_id = self.paper('The old title of an invented paper')
        self.run_sql('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID") VALUES (%s,%s,%s)',
                     TENANT, by_id, 'WOS:000990000000062')
        by_title = self.paper('A new and different title for it')
        item = self.one(62, 'A new and different title for it', {SAMI_NAME: ALBAHA})
        self.assertEqual(item['paper']['paperId'], by_id)
        by_doi = self.paper('Found by its DOI only', '10.9999/wosup.62')
        item = self.one(62, 'A new and different title for it', {SAMI_NAME: ALBAHA})
        self.assertEqual((item['paper']['paperId'], item['selectable']), (by_doi, False))       # the record is taken
        self.assertIn(f'belongs to PaperID {by_id}', ' '.join(item['notes']))
        self.assertNotEqual(by_title, by_doi)

    def test_a_member_unlinked_by_hand_stays_unlinked(self):
        pid = self.paper('A paper that is not by Sami')
        self.run_sql('INSERT INTO "Authors" ("PaperID","AuthorNameRaw","MappingCriteria") VALUES (%s,%s,%s)',
                     pid, SAMI_NAME, f'unlinked_2026-12-01_was_user_{SAMI}')
        item = self.one(63, 'A paper that is not by Sami', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
        self.assertEqual(item['group'], 'stored')
        self.assertIn('unlinked from this paper by hand', ' '.join(item['notes']))
        self.do_import([item])
        self.assertEqual((self.links(pid), self.queue(pid)), ({}, []))

    def test_an_excluded_paper_is_reported_and_stays_excluded(self):
        for n, reason in ((64, 'wrong_author'), (65, 'duplicate')):
            title = f'An excluded invented paper {n}'
            pid = self.paper(title, f'10.9999/wosup.{n}' if n == 64 else None, ExcludedReason=reason)
            item = self.one(n, title, {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
            self.assertEqual((item['group'], self.codes(item), item['paper']['paperId'], item['selectable']),
                             ('skipped', ['excluded'], pid, False))
            before = self.database()
            self.assertEqual(self.do_import([item]).data['error'], 'preview_changed')
            self.assertEqual(self.database(), before)


class ImportTests(PageTest):
    def test_new_papers(self):
        early = record(70, 'A ready invented paper', {'Berg, Ola': ELSEWHERE, SAMI_NAME: ALBAHA, LINA_NAME: ALBAHA},
                       rids=SAMI_PROOF, orcids=LINA_PROOF)
        result = self.imported(early)
        self.assertEqual(result['counts'], {'added': 1, 'review': 0, 'updated': 0})
        pid = result['papers'][0]['paperId']
        self.assertEqual(self.links(pid), {SAMI: 2, LINA: 3})               # two members on one paper
        row, = self.run_sql('SELECT "PubYear", "JournalID", "VenueType", "AffiliationVerified", "VerificationSource", '
                            '"PubDate"::text, "PubDateSource", "ExcludedReason", "TenantID", "NormalizedTitle" '
                            'FROM "ResearchPaper" WHERE "PaperID"=%s', pid)
        self.assertEqual(row, (2025, JOURNAL, 'Journal', True, 'manual-review', '2025-03-14', 'wos', None, TENANT,
                               'a ready invented paper'))
        indexes, members = self.run_sql('SELECT "IndexNames", "MemberAddresses" FROM "PaperWosRecord" WHERE "PaperID"=%s', pid)[0]
        members = json.loads(members) if isinstance(members, str) else members
        self.assertEqual((indexes, [m['user_id'] for m in members]), (['SCIE'], [SAMI, LINA]))

    def test_emails_abstracts_and_funding_are_never_kept(self):
        rows = [record(71, 'A private invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF),
                record(72, 'A private paper to review', {'Qahtanel, Omar': ALBAHA})]
        self.assertNotIn('secret', json.dumps(self.preview(*rows)).lower())
        self.imported(*rows)
        for table in ('ResearchPaper', 'PaperWosRecord', 'AuthorReviewQueue', 'ImportRun', 'PaperImportRecord',
                      'PaperFieldProvenance', 'AuditLog'):
            self.assertEqual(self.run_sql(f'SELECT count(*) FROM "{table}" t WHERE t::text ILIKE %s', '%secret%')[0][0], 0, table)

    def test_review_paper_is_unlinked_and_not_official(self):
        result = self.imported(record(73, 'A paper for Omar to review', {'Berg, Ola': ELSEWHERE, 'Qahtanel, Omar': ALBAHA}))
        self.assertEqual(result['counts'], {'added': 0, 'review': 1, 'updated': 0})
        pid = result['papers'][0]['paperId']
        verified, source, details = self.run_sql('SELECT "AffiliationVerified", "VerificationSource", "VerificationDetails"::text '
                                                 'FROM "ResearchPaper" WHERE "PaperID"=%s', pid)[0]
        self.assertEqual((verified, source, 'link_review' in details), (None, 'manual-review', True))
        self.assertEqual((self.links(pid), self.queue(pid)), ({}, [(OMAR, 'name_only', 'PENDING')]))
        self.assertEqual(self.run_sql('SELECT "AuthorNameRaw" FROM "Authors" WHERE "PaperID"=%s', pid), [('Berg, Ola',)])
        again, = self.preview(record(73, 'A paper for Omar to review', {'Berg, Ola': ELSEWHERE, 'Qahtanel, Omar': ALBAHA}))
        self.assertEqual((again['group'], again['selectable']), ('stored', False))

    def test_a_possible_duplicate_waits_whatever_the_evidence(self):
        self.paper('Deep learning for the detection of invented plant diseases')
        pid = self.imported(record(74, 'Deep learning for the detection of invented plant disease', {SAMI_NAME: ALBAHA},
                                   rids=SAMI_PROOF))['papers'][0]['paperId']
        self.assertEqual((self.links(pid), self.queue(pid)), ({}, [(SAMI, 'similar_title', 'PENDING')]))
        self.assertEqual(author_linking.link_blocked(self.cur, pid, SAMI), 'similar_title')
        self.assertEqual(author_linking.paper_state(self.cur, pid).paper_review, 'similar_title')

    def test_only_the_proven_member_is_linked(self):
        pid = self.imported(record(75, 'One proven and one unsure member', {SAMI_NAME: ALBAHA, 'Qahtanel, Omar': ALBAHA},
                                   rids=SAMI_PROOF))['papers'][0]['paperId']
        self.assertEqual((self.links(pid), self.queue(pid)), ({SAMI: 1}, [(OMAR, 'name_only', 'PENDING')]))

    def test_only_selected_records(self):
        items = self.preview(*(record(n, title, {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
                               for n, title in ((76, 'Left out of the selection'), (77, 'Chosen by the person'))))
        result = self.do_import(items[1:]).data
        self.assertEqual([p['title'] for p in result['papers']], ['Chosen by the person'])
        self.assertEqual(self.run_sql('SELECT count(*) FROM "ResearchPaper" WHERE "TenantID"=%s', TENANT)[0][0], 1)
        self.assertEqual(self.do_import([]).status_code, 400)

    def test_the_same_file_twice(self):
        self.paper('A stored invented paper', users=[LINA])
        rows = [record(78, 'A ready invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF),
                record(79, 'A stored invented paper', {LINA_NAME: ALBAHA}),
                record(80, 'A review invented paper', {'Qahtanel, Omar': ALBAHA}),
                record(81, 'A chapter in some book', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF, kind='Article; Book Chapter')]
        self.assertEqual(self.imported(*rows)['counts'], {'added': 2, 'review': 1, 'updated': 1})
        before = self.database()
        again = self.preview(*rows)
        self.assertEqual([(i['group'], i['adds'], i['selectable']) for i in again], [('stored', [], False)] * 4)
        self.assertEqual(self.do_import(again).status_code, 409)
        self.assertEqual(self.database(), before)
        self.assertEqual(self.run_sql('SELECT "VenueType" FROM "ResearchPaper" WHERE "Title"=%s', 'A chapter in some book'),
                         [('BookChapter',)])

    def test_a_newer_export_of_the_same_records(self):
        stored = self.paper('A stored invented paper', users=[LINA])
        early = dict(kind='Article; Early Access', Volume='', Issue='')
        rows = lambda **kw: [record(98, 'A ready invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF, **kw),
                             record(99, 'A stored invented paper', {LINA_NAME: ALBAHA}, **kw)]
        self.imported(*rows(**early))
        newer = {'Date of Export': '2026-12-27'}
        self.assertEqual([(i['group'], i['adds'], i['selectable']) for i in self.preview(*rows(**early, **newer))],
                         [('stored', [], False)] * 2)
        items = self.preview(*rows(**newer))
        self.assertEqual([(i['adds'], i['selectable']) for i in items],
                         [([{'label': 'Document type', 'value': 'Article (stored: Article; Early Access)'}], True)] * 2)
        self.assertEqual(self.do_import(items).status_code, 201)
        self.assertEqual(self.run_sql('SELECT "DocumentType", "ExportDate"::text FROM "PaperWosRecord" WHERE "PaperID"=%s', stored),
                         [('Article', '2026-12-27')])

    def test_an_older_export_offers_nothing(self):
        pid = self.paper('A stored invented paper', users=[LINA])
        row = lambda exported, **kw: record(97, 'A stored invented paper', {LINA_NAME: ALBAHA, SAMI_NAME: ALBAHA},
                                            **{'Date of Export': exported, **kw})
        self.imported(row('2026-12-20'))
        self.run_sql('UPDATE "ResearchPaper" SET "PubDate" = NULL, "PubDatePrecision" = NULL, "PubDateSource" = NULL '
                     'WHERE "PaperID" = %s', pid)
        self.run_sql('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,2)', pid, SAMI)
        old = dict(kind='Article; Early Access', **{'Web of Science Index': 'Emerging Sources Citation Index (ESCI)'})
        item, = self.preview(row('2026-12-19', **old))
        self.assertEqual((item['group'], item['adds'], item['selectable']), ('stored', [], False))
        self.assertIn('Litrix already has a newer export of this record.', item['notes'])
        before = self.database()
        self.assertEqual(self.do_import([item]).status_code, 409)
        self.assertEqual(self.database(), before)
        for day in ('2026-12-20', '2026-12-21'):                    # the same day is not older
            item, = self.preview(row(day, **old))
            self.assertEqual((len(item['adds']), item['selectable']), (4, True), item)

    def test_the_database_changed_after_the_preview(self):
        rows = [record(82, 'A paper someone else adds', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF),
                record(83, 'A paper nobody touches', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)]
        items = self.preview(*rows)
        self.paper('A paper someone else adds', '10.9999/wosup.82')
        before = self.database()
        response = self.do_import(items)
        self.assertEqual((response.status_code, response.data['error'], response.data['titles']),
                         (409, 'preview_changed', ['A paper someone else adds']))
        self.assertEqual(self.database(), before)
        self.assertEqual(self.do_import(items[1:]).status_code, 201)        # the untouched one still can

    def test_a_member_changed_after_the_preview(self):
        items = self.preview(record(84, 'A paper with a new identifier', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF))
        self.run_sql('UPDATE "Users" SET "WosResearcherID" = NULL WHERE "UserID" = %s', SAMI)
        self.assertEqual(self.do_import(items).data['error'], 'preview_changed')

    def test_an_error_leaves_nothing(self):
        items = self.preview(*(record(n, title, {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)
                               for n, title in ((85, 'First paper of a failing run'), (86, 'Another one after it'))))
        before = self.database()
        with mock.patch.object(new_papers, 'close_run', side_effect=RuntimeError('boom')), self.assertRaises(RuntimeError):
            self.do_import(items)
        self.assertEqual(self.database(), before)

    def test_one_import_at_a_time(self):
        items = self.preview(record(87, 'A paper that must wait', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF))
        other = psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')
        try:
            upload.lock_import(other.cursor(), TENANT)
            response = self.do_import(items)
            self.assertEqual((response.status_code, response.data['error']), (409, 'busy'))
        finally:
            other.close()
        self.assertEqual(self.do_import(items).status_code, 201)

    def test_records_of_the_run(self):
        self.paper('A stored invented paper', users=[LINA], PubDate='2025-01-01', PubDatePrecision='year', PubDateSource='wos')
        result = self.imported(record(88, 'A ready invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF),
                               record(89, 'A stored invented paper', {LINA_NAME: ALBAHA}))
        run = self.run_sql('SELECT "TenantID","InitiatedByUserID","Provider","Status","TotalRecords","SuccessfulRecords",'
                           '"FailedRecords","ConfigurationSnapshot"::text FROM "ImportRun" WHERE "ImportRunID"=%s', result['importRunId'])[0]
        self.assertEqual(run[:7], (TENANT, ADMIN, 'Web of Science', 'COMPLETED', 2, 2, 0))
        self.assertEqual(self.run_sql('SELECT "OperationType","SourceRecordID","ResearcherID" FROM "PaperImportRecord" WHERE '
                                      '"ImportRunID"=%s ORDER BY 2', result['importRunId']),
                         [('CREATED', 'WOS:000990000000088', SAMI), ('UPDATED', 'WOS:000990000000089', LINA)])
        fields = self.run_sql('SELECT "FieldName","Decision" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s ORDER BY 1,2',
                              result['importRunId'])
        self.assertEqual(fields, [('DOI', 'APPLIED_EMPTY'), ('JournalID', 'APPLIED_EMPTY'), ('PubDate', 'APPLIED_EMPTY'),
                                  ('PubDate', 'REPLACED'), ('PubYear', 'APPLIED_EMPTY'), ('Title', 'APPLIED_EMPTY')])
        user, target, meta = self.run_sql('SELECT "UserID","TargetID","Metadata"::text FROM "AuditLog" WHERE "Action"=%s AND '
                                          '"TenantID"=%s', 'wos_import.completed', TENANT)[0]
        meta = json.loads(meta)
        import hashlib
        self.assertEqual((user, target, meta['counts']), (ADMIN, result['importRunId'], {'added': 1, 'review': 0, 'updated': 1}))
        self.assertEqual(meta['files'], [{'file': 'export.xls', 'sha256': hashlib.sha256(self.file[0][1]).hexdigest(), 'records': 2}])
        entry = self.request('', method='get').data['imports'][0]
        self.assertEqual((entry['user'], entry['files'], entry['counts']['added']), ('Ada Adminson', ['export.xls'], 1))
        self.assertEqual(self.request('', method='get', user=self.user('trigger_sync', tenant=OTHER_TENANT)).data['imports'], [])


class PageAccessAndFileTests(PageTest):
    ROW = record(90, 'A ready invented paper', {SAMI_NAME: ALBAHA}, rids=SAMI_PROOF)

    def test_preview_and_export_write_nothing(self):
        self.paper('A stored invented paper', users=[SAMI])
        before = self.database()
        rows = [self.ROW, record(91, 'A stored invented paper', {SAMI_NAME: ALBAHA}),
                record(92, 'A review invented paper', {'Qahtanel, Omar': ALBAHA}), record(93, '=1+1 is not a formula', {'Berg, Ola': ALBAHA})]
        self.assertEqual([i['group'] for i in self.preview(*rows)], ['ready', 'stored', 'review', 'skipped'])
        response = self.request('export/', files=self.file)
        book = load_workbook(io.BytesIO(response.content))
        self.assertEqual(book.sheetnames, ['Already in Litrix', 'New and ready', 'New, needs review', 'Not imported'])
        self.assertEqual(book['New and ready']['A5'].value, 'A ready invented paper')
        cell = book['Not imported']['A5']
        self.assertEqual((cell.value, cell.data_type), ('=1+1 is not a formula', 's'))
        self.assertEqual(self.database(), before)

    def test_the_preview_cannot_write(self):
        def write(cur, *args):
            cur.execute('UPDATE "ResearchPaper" SET "Title" = "Title"')
        with mock.patch.object(new_papers.JournalIndex, '__init__', lambda s, cur: write(cur)), \
                self.assertRaisesRegex(Exception, 'read-only transaction'):
            self.preview(self.ROW)

    def test_who_may_use_it(self):
        dean = self.user('view_dashboard', 'view_all_researchers', 'export_excel', user_type='Dean')
        head = self.user('view_dept_researchers', 'approve_registrations', 'export_dept_excel', user_type='HoD')
        normal = self.user('view_dashboard', 'edit_own_profile', user_type='Researcher')
        nobody = SimpleNamespace(is_authenticated=False)
        before = self.database()
        for user in (dean, head, normal, nobody):
            for method, action in (('get', ''), ('post', 'preview/'), ('post', 'export/'), ('post', 'import/')):
                with self.subTest(getattr(user, 'user_type', None), action=action):
                    response = self.request(action, method=method, files=[('e.xls', export(self.ROW))], user=user, selection='{"a":"b"}')
                    self.assertEqual(response.status_code, 403)
        self.assertEqual(self.database(), before)

    def test_wrong_and_damaged_files(self):
        good = export(self.ROW)
        short = export(self.ROW, columns=[c for c in HEADER if c not in ('Addresses', NEW_PAPER_COLUMNS[0])])
        for name, content, message in (
                ('list.xlsx', b'PK\x03\x04', 'not an .xls file'), ('list.xls', b'<html>savedrecs</html>', 'not an Excel .xls file'),
                ('list.xls', good[:1200], 'damaged'), ('list.xls', good[:600] + b'\xff' * 3000 + good[3600:], 'damaged'),
                ('list.xls', b'', 'not an Excel .xls file'),
                ('list.xls', short, 'Missing columns: Addresses, Source Title'), ('list.xls', export(), 'no Web of Science records')):
            with self.subTest(message=message, size=len(content)):
                response = self.request('preview/', files=[(name, content)])
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.data['error'])
        self.assertEqual(self.request('preview/').data['error'], 'Choose at least one file.')
        with mock.patch.object(upload, 'MAX_RECORDS', 1):
            response = self.request('preview/', files=[('a.xls', good), ('b.xls', export(record(94, 'x', {'A, B': ''})))])
            self.assertIn('at most 1 at once', response.data['error'])
        with mock.patch.object(upload, 'MAX_FILE_BYTES', 1000):
            self.assertEqual(self.request('preview/', files=[('a.xls', good[:1001])]).status_code, 400)

    def test_a_bad_row_is_named_and_the_others_work(self):
        self.file = [('a.xls', export(self.ROW, record(95, 'No year', {'A, B': ''}, year='')))]
        data = self.request('preview/', files=self.file).data
        self.assertEqual((len(data['items']), len(data['problems'])), (1, 1))
        self.assertIn('row 3', data['problems'][0])

    def test_uploads_stay_in_memory(self):
        big = export(*(record(n, f'Large file paper {n}', {'Berg, Ola': ALBAHA}, Abstract='x' * 8000) for n in range(200, 600)))
        self.assertGreater(len(big), 2_621_440)                             # Django's limit for a temporary file
        with mock.patch('tempfile.NamedTemporaryFile', side_effect=AssertionError('written to disk')), \
                mock.patch('django.core.files.uploadedfile.tempfile.NamedTemporaryFile', side_effect=AssertionError('disk')):
            self.assertEqual(len(self.request('preview/', files=[('big.xls', big)]).data['items']), 400)

    def test_a_bad_selection(self):
        self.preview(self.ROW)
        for bad in ('[1]', 'nonsense', '{"a": 5}'):
            self.assertEqual(self.request('import/', files=self.file, selection=bad).status_code, 400)
        self.assertEqual(self.request('import/', files=self.file, selection='{"WOS:1": "x"}').status_code, 409)


if __name__ == '__main__':
    unittest.main()
