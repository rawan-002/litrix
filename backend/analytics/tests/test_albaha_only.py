# Only papers that carry Al-Baha University are on the site. One member has an
# official paper, a paper that is not checked yet and a paper of another university.
# The public sees the first one only. Signed-in people who are not an Admin also see
# the second, never counted, and never the third, whatever ?affiliation= says. An
# Admin sees everything.
#
# Invented data. Every fixture row, and the views the local test database does not
# have, live in one transaction that is always rolled back. Connects only to
# ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_albaha_only.py
import io
import json
import os
import re
import sys
import unittest
from types import SimpleNamespace

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from openpyxl import load_workbook  # noqa: E402
from rest_framework.test import force_authenticate  # noqa: E402

from analytics import ai_tools, exports, network_views, public_views, views  # noqa: E402
from analytics.researcher_views import ResearcherViewSet  # noqa: E402
from analytics.tests import test_nonpaper_exclusion_view_migrations as base_views  # noqa: E402

TENANT, SLUG, DEPT = 9911001, 'albaha-only-test', 9911050
MEMBER, OTHER, HEAD, ADMIN, ELSEWHERE = 9911101, 9911102, 9911103, 9911104, 9911105
NAMES = {MEMBER: 'Mona Member', OTHER: 'Omar Other', HEAD: 'Hana Head', ADMIN: 'Adam Admin',
         ELSEWHERE: 'Ella Elsewhere'}
CONFIRMED, PENDING, FOREIGN = 9911201, 9911202, 9911203
YEAR = 2025
# paper: (title, AffiliationVerified, citations, authors)
PAPERS = {
    CONFIRMED: ('Zeta confirmed', True, 10, (MEMBER, OTHER)),
    PENDING: ('Zeta pending', None, 4, (MEMBER,)),
    FOREIGN: ('Zeta foreign', False, 100, (MEMBER, ELSEWHERE)),
}
VIEW_FILES = ('20261212_quartile_policy_views.sql', '20261224_wos_counts.sql', '20261224b_paper_details_first_member.sql')
PEOPLE = {'member': MEMBER, 'other member': OTHER, 'head': HEAD}
SWITCHES = (None, 'all', 'false', '0')      # what an old page or a hand-made link may send


def lit(uid):
    return f'Lit-{uid}'


class AlbahaOnlyTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        atomic = transaction.atomic()
        atomic.__enter__()

        def undo():
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
        self.addCleanup(undo)
        self.cur = connection.cursor()
        self.addCleanup(self.cur.close)
        for name in ('PAPER_CITATIONS', 'RESEARCHER_H_INDEX', 'RESEARCHER_STATS', 'DEPARTMENT_STATS',
                     'PUBLICATION_TRENDS', 'TOP_PAPERS', 'PAPER_DETAILS'):
            self.cur.execute(getattr(base_views, f'V_{name}_SQL'))
        for name in VIEW_FILES:
            with open(os.path.join(BACKEND, 'migrations', name), encoding='utf-8') as f:
                self.cur.execute(re.sub(r'^(BEGIN|COMMIT);$', '', f.read(), flags=re.M))

        run = self.cur.execute
        run('INSERT INTO "Tenant" ("TenantID","Name","Slug","Status") OVERRIDING SYSTEM VALUE '
            "VALUES (%s,%s,%s,'active')", [TENANT, SLUG, SLUG])
        run('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
            [DEPT, 'Dept 9911', TENANT])
        for uid, name in NAMES.items():
            first, last = name.split()
            run('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType","IsActive",'
                '"Litrix_ID") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,'اختبار',%s,%s,%s,%s,%s,TRUE,%s)",
                [uid, first, last, f'u{uid}@example.com', TENANT,
                 {HEAD: 'HoD', ADMIN: 'Admin'}.get(uid, 'Researcher'), lit(uid)])
            # Scholar's graph covers every paper: 114 citations for the member.
            run('INSERT INTO "Researcher" ("UserID","AcademicRank","LastSyncedAt","CitationsByYear") '
                "VALUES (%s,'Assistant Professor',NOW(),%s::jsonb)", [uid, f'{{"{YEAR}": {114 if uid == MEMBER else 0}}}'])
            run('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","StartDate") '
                "VALUES (%s,%s,TRUE,'2020-01-01')", [uid, DEPT])
        run('UPDATE "Department" SET "HeadID" = %s WHERE "DepartmentID" = %s', [HEAD, DEPT])
        for paper, (title, verified, cites, authors) in PAPERS.items():
            topic = title.split()[1]
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","AffiliationVerified",'
                '"CitationsByYear","RawData_Log") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,'Journal',%s,%s::jsonb,%s::jsonb)",
                [paper, title, TENANT, YEAR, verified, json.dumps({str(YEAR): cites}), json.dumps({
                    'cited_by': {'value': cites}, 'concepts': [{'display_name': f'Topic {topic}', 'score': 1}],
                    'authorships': [{'author': {'display_name': f'Guest {topic}'}}]})])
            for order, uid in enumerate(authors, 1):
                run('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,%s)',
                    [uid, paper, order, NAMES[uid]])

    # -- requests --------------------------------------------------------------
    def ask(self, uid, view, params=None, affiliation=None, status=200, **kwargs):
        params = dict(params or {})
        if affiliation is not None:
            params['affiliation'] = affiliation
        request = RequestFactory().get('/', params)
        codes = {HEAD: {'view_dept_researchers'}, ADMIN: {'view_all_researchers'}}.get(uid, set())
        request.user = SimpleNamespace(
            is_authenticated=True, user_id=uid, tenant_id=TENANT, litrix_id=lit(uid),
            user_type={HEAD: 'HoD', ADMIN: 'Admin'}.get(uid, 'Researcher'), has_litrix_perm=codes.__contains__)
        force_authenticate(request, user=request.user)
        answer = view(request, **kwargs)
        self.assertEqual(answer.status_code, status, getattr(answer, 'data', None))
        return self.read(answer)

    def public(self, view, params=None, status=200, **kwargs):
        answer = view(RequestFactory().get('/', params or {}), tenant_slug=SLUG, **kwargs)
        self.assertEqual(answer.status_code, status)
        return self.read(answer)

    @staticmethod
    def read(answer):
        if hasattr(answer, 'data'):
            return json.loads(json.dumps(answer.data, default=str))
        if answer.content[:2] == b'PK':
            book = load_workbook(io.BytesIO(answer.content))
            return {ws.title: [list(r) for r in ws.iter_rows(values_only=True)] for ws in book}
        return answer.content.decode()

    def places(self, uid, affiliation=None):
        """Everything a signed-in person can open that shows or counts papers."""
        def ask(view, params=None, **kwargs):
            return self.ask(uid, view, params, affiliation, **kwargs)
        person, department = ResearcherViewSet.as_view, views.DepartmentViewSet.as_view
        out = {
            'profile': ask(person({'get': 'profile'}), pk=lit(MEMBER)),
            'profile papers': ask(person({'get': 'papers'}), pk=MEMBER),
            'researchers': ask(person({'get': 'list'})),
            'researcher': ask(person({'get': 'retrieve'}), pk=MEMBER),
            'all researchers': ask(person({'get': 'all'})),
            'search': ask(views.universal_search, {'q': 'zeta'}),
            'search people': ask(views.universal_search, {'q': 'mona'}),
            'top papers': ask(views.TopPaperViewSet.as_view({'get': 'list'})),
            'departments': ask(department({'get': 'list'})),
            'department': ask(department({'get': 'retrieve'}), pk=DEPT),
            'department researchers': ask(department({'get': 'researchers'}), pk=DEPT),
            'trends': ask(views.PublicationTrendViewSet.as_view({'get': 'list'})),
            'collaboration': ask(network_views.researcher_network, {'mode': 'both'}, pk=str(MEMBER)),
        }
        if uid in (HEAD, ADMIN):
            out.update({
                'overview': ask(views.overview),
                'classified papers': ask(views.classified_papers),
                'year': ask(views.yearly_breakdown, {'year': YEAR}),
                'excel': ask(exports.export_excel, {'years': str(YEAR)}),
            })
        if uid == MEMBER:
            for kind in ('excel', 'csv', 'json'):
                out[f'my papers {kind}'] = ask(exports.export_my_papers, {'filetype': kind})
        # Times of the run are not a difference between two answers.
        return json.loads(re.sub(r'"scraped_at": "[^"]*"', '"scraped_at": null', json.dumps(out)))

    @staticmethod
    def titles(rows):
        return sorted(r['title'].removeprefix('Zeta ') for r in rows)

    # -- 1. the public ---------------------------------------------------------
    def test_the_public_api_has_official_papers_only(self):
        for params in ({}, {'year': YEAR}, {'department_id': DEPT}):
            answer = self.public(public_views.papers_list, params)
            self.assertEqual((answer['count'], self.titles(answer['results'])), (1, ['confirmed']))
        self.assertEqual(self.public(public_views.paper_detail, paper_id=CONFIRMED)['title'], 'Zeta confirmed')
        unknown = self.public(public_views.paper_detail, status=404, paper_id=1)
        for paper in (PENDING, FOREIGN):
            self.assertEqual(self.public(public_views.paper_detail, status=404, paper_id=paper), unknown)

        profile = self.public(public_views.researcher_profile, litrix_id=lit(MEMBER))
        self.assertEqual(self.titles(profile['papers']), ['confirmed'])
        self.assertEqual(profile['stats'], {'total_papers': 1, 'total_citations': 10, 'q1_papers': 0,
                                            'first_year': YEAR, 'last_year': YEAR})
        self.assertEqual([c['name'] for c in profile['coauthors']], ['Omar Other'])
        self.assertEqual((profile['h_index'], profile['citations_by_year_chart']), (1, [{'year': YEAR, 'citations': 10}]))
        self.assertNotIn('career', profile)
        self.assertEqual(self.public(public_views.researcher_profile, litrix_id=lit(ELSEWHERE))['papers'], [])

        everything = json.dumps([profile] + [self.public(view) for view in (
            public_views.overview, public_views.departments_list, public_views.researchers_list,
            public_views.papers_list, public_views.trends, public_views.kpis, public_views.export_excel)])
        self.assertIn('Zeta confirmed', everything)
        self.assertNotRegex(everything, 'Zeta (pending|foreign)')
        # Not even the number of papers that are not checked yet.
        self.assertNotIn('pending', everything.lower())
        people = self.public(public_views.researchers_list)['results']
        self.assertEqual({p['full_name_en']: (p['total_papers'], p['total_citations'], p['h_index']) for p in people},
                         {'Mona Member': (1, 10, 1), 'Omar Other': (1, 10, 1), 'Ella Elsewhere': (0, 0, 0)})

    # -- 3. signed in, not an Admin --------------------------------------------
    def test_nobody_but_an_admin_gets_a_paper_of_another_university(self):
        for who, uid in PEOPLE.items():
            with_filter = self.places(uid, 'albaha')
            for affiliation in SWITCHES:
                answers = self.places(uid, affiliation)
                for place, answer in answers.items():
                    with self.subTest(who=who, affiliation=affiliation, place=place):
                        self.assertEqual(answer, with_filter[place])
                        self.assertNotRegex(json.dumps(answer), 'foreign')

    def test_numbers_and_co_authors_of_a_member_are_of_official_papers(self):
        for who, uid in PEOPLE.items():
            with self.subTest(who):
                site = self.places(uid, 'all')
                profile = site['profile']
                self.assertEqual((profile['stats']['total_papers'], profile['stats']['total_citations']), (1, 10))
                self.assertEqual(profile['citations_by_year'], [{'year': YEAR, 'citations': 10}])
                self.assertEqual([c['name'] for c in profile['coauthors']], ['Omar Other'])
                rows = site['researchers']['results'] if isinstance(site['researchers'], dict) else site['researchers']
                listed = next(r for r in rows if r['user_id'] == MEMBER)
                for row in (listed, site['researcher']):
                    self.assertEqual((row['total_papers'], row['total_citations'], row['papers_last_5_years'], row['avg_citations_per_paper']),
                                     (1, 10, 1, '10.00'))
                self.assertEqual(next(r['papers'] for r in site['all researchers']['results'] if r['user_id'] == MEMBER), 1)
                self.assertEqual(site['search people']['profiles'][0]['papers'], 1)
                self.assertEqual(site['department researchers']['results'][0]['total_citations']
                                 if isinstance(site['department researchers'], dict)
                                 else site['department researchers'][0]['total_citations'], 10)
                names = {n['label'] for n in site['collaboration']['nodes']}
                self.assertIn('Omar Other', names)
                self.assertFalse(names & {'Ella Elsewhere', 'Guest foreign'})
                self.assertEqual(site['collaboration']['center']['papers'], 1)

    def test_shared_interests_do_not_come_from_a_paper_of_another_university(self):
        def paper(topics):
            self.cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","AffiliationVerified",'
                             '"RawData_Log") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,TRUE,%s::jsonb)',
                             [9911204, 'Work of the head', TENANT, YEAR, 'Journal',
                              json.dumps({'concepts': [{'display_name': f'Topic {t}', 'score': 1} for t in topics]})])
            self.cur.execute('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,9911204,1,%s)',
                             [HEAD, NAMES[HEAD]])

        def found(uid, **params):
            answer = self.ask(uid, network_views.researcher_network, {'mode': 'interests', 'min_shared_interests': 1}, pk=str(MEMBER), **params)
            return {n['label']: n.get('papers') for n in answer['nodes']}.get('Hana Head')
        paper(['foreign'])
        self.assertEqual([found(OTHER), found(ADMIN, affiliation='albaha'), found(ADMIN)], [None, None, 1])
        self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = 9911204')
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = 9911204')
        paper(['confirmed'])
        self.assertEqual([found(OTHER), found(ADMIN)], [1, 1])

    def test_the_excel_file_of_a_head_counts_official_papers(self):
        book = self.places(HEAD, 'all')['excel']
        member = next(r for r in book['Researchers'] if r[3] == 1 and r[4] == 10 and r[7] == 3)
        self.assertEqual(member[5:7], [1, 10])          # all-time papers and citations too
        self.assertEqual([r[1] for r in book[f'Journals {YEAR}'][1:]], ['Zeta confirmed'])

    # -- Admin -----------------------------------------------------------------
    def test_an_admin_can_still_see_everything(self):
        every, official = self.places(ADMIN), self.places(ADMIN, 'albaha')
        self.assertEqual(self.titles(every['profile']['papers']), ['confirmed', 'foreign', 'pending'])
        self.assertEqual((every['profile']['stats']['total_papers'], every['profile']['stats']['total_citations']), (3, 114))
        for place in ('profile', 'profile papers', 'search', 'top papers', 'overview', 'classified papers', 'excel', 'collaboration'):
            with self.subTest(place):
                self.assertIn('foreign', json.dumps(every[place]))
                self.assertNotIn('foreign', json.dumps(official[place]))
        self.assertEqual((every['overview']['totals']['papers'], official['overview']['totals']['papers']), (3, 1))

    # -- 5. not checked yet ----------------------------------------------------
    def test_a_paper_that_is_not_checked_is_shown_and_never_counted(self):
        for who, uid in PEOPLE.items():
            with self.subTest(who):
                site = self.places(uid)
                self.assertEqual({p['title']: p['affiliation_verified'] for p in site['profile']['papers']},
                                 {'Zeta confirmed': True, 'Zeta pending': None})
                self.assertEqual(self.titles(site['search']['papers']), ['confirmed', 'pending'])
        head = self.places(HEAD)
        self.assertEqual({p['title']: p['affiliation_verified'] for p in head['overview']['top_papers']},
                         {'Zeta confirmed': True, 'Zeta pending': None})
        totals = head['overview']['totals']
        self.assertEqual((totals['papers'], totals['citations'], totals['pending_review']), (1, 10, 1))
        self.assertEqual(self.titles(head['classified papers']['papers']), ['confirmed'])
        mine = self.places(MEMBER)
        self.assertEqual({p['title']: p['albaha_affiliation'] for p in json.loads(mine['my papers json'])}
                         if isinstance(mine['my papers json'], str) else None,
                         {'Zeta confirmed': 'Confirmed', 'Zeta pending': 'Pending'})
        self.assertEqual([(r[0], r[-1]) for r in mine['my papers excel']['My Papers']],
                         [('Title', 'Al-Baha Affiliation'), ('Zeta confirmed', 'Confirmed'), ('Zeta pending', 'Pending')])

    # -- 6. a direct link ------------------------------------------------------
    def test_a_direct_link_to_a_hidden_paper(self):
        for uid in PEOPLE.values():
            unknown = self.ask(uid, views.paper_detail, status=404, paper_id=1)
            for affiliation in SWITCHES:
                self.assertEqual(self.ask(uid, views.paper_detail, affiliation=affiliation, status=404, paper_id=FOREIGN), unknown)
            for paper in (CONFIRMED, PENDING):
                self.assertEqual(self.ask(uid, views.paper_detail, paper_id=paper)['paper_id'], paper)
        for paper in PAPERS:
            self.assertEqual(self.ask(ADMIN, views.paper_detail, paper_id=paper)['paper_id'], paper)
        top = views.TopPaperViewSet.as_view({'get': 'retrieve'})
        self.ask(HEAD, top, status=404, pk=FOREIGN)
        self.ask(ADMIN, top, pk=FOREIGN)

    # -- Litrix AI -------------------------------------------------------------
    def test_litrix_ai_counts_official_papers(self):
        mine = ai_tools.get_my_stats(user_id=MEMBER, tenant_id=TENANT)
        self.assertEqual((mine['papers'], mine['h_index']), (1, 1))
        answers = json.dumps([mine, ai_tools.get_overview_stats(tenant_id=TENANT), ai_tools.get_top_researchers(tenant_id=TENANT),
                              ai_tools.find_researcher('Mona Member', tenant_id=TENANT),
                              ai_tools.get_researcher_topics('Mona Member', tenant_id=TENANT)], default=str)
        self.assertNotRegex(answers, 'foreign|Zeta pending')


if __name__ == '__main__':
    unittest.main(verbosity=2)
