# Inactive members ("Users"."IsActive" = FALSE) are in no list and no head count of
# researchers, while papers, citations and author names never change. Public profile:
# 404 for an inactive member without an official paper. No value (NULL) is active.
#
# Invented data. Every fixture row, and the views the local test database does not
# have, live in one transaction that is always rolled back. Connects only to
# ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_active_members.py
import io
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

from accounts import sync_views  # noqa: E402
from analytics import ai_tools, exports, network_views, public_views, views  # noqa: E402
from analytics.researcher_views import ResearcherViewSet  # noqa: E402
from analytics.tests import test_nonpaper_exclusion_view_migrations as base_views  # noqa: E402

TENANT, SLUG, DEPT = 9910001, 'active-members-test', 9910050
ANNA, NULLA, EMPTY, WRITER, REVIEW = 9910101, 9910102, 9910103, 9910104, 9910105
NAMES = {ANNA: 'Anna Activeson', NULLA: 'Nulla Noflag', EMPTY: 'Emil Emptyson',
         WRITER: 'Wanda Writerson', REVIEW: 'Rita Reviewson'}
INACTIVE = (EMPTY, WRITER, REVIEW)
SHARED, OWN, PENDING = 9910201, 9910202, 9910203
VIEW_FILES = ('20261212_quartile_policy_views.sql', '20261224_wos_counts.sql', '20261224b_paper_details_first_member.sql')
YEAR = 2025


def lit(uid):
    return f'Lit-{uid}'


class ActiveMembersTests(unittest.TestCase):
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
            [DEPT, 'Dept 9910', TENANT])
        for uid, name in NAMES.items():
            first, last = name.split()
            run('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType","IsActive",'
                '"Litrix_ID","Scholar_ID") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,'اختبار',%s,%s,%s,%s,'Researcher',%s,%s,%s)",
                [uid, first, last, f'u{uid}@example.com', TENANT, None if uid == NULLA else True, lit(uid), f'scholar{uid}'])
            run('INSERT INTO "Researcher" ("UserID","AcademicRank","LastSyncedAt","ResearchInterests") '
                "VALUES (%s,'Lecturer',NOW(),%s::jsonb)", [uid, '["Alpha topic","Beta topic","Gamma topic"]'])
            run('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","StartDate") '
                "VALUES (%s,%s,TRUE,'2020-01-01')", [uid, DEPT])
        for paper, verified, cites, authors in ((SHARED, True, 7, (WRITER, ANNA, NULLA)), (OWN, True, 5, (WRITER,)),
                                                (PENDING, None, 3, (REVIEW, ANNA))):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","AffiliationVerified",'
                '"CitationsByYear","RawData_Log") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,'Journal',%s,%s::jsonb,%s::jsonb)",
                [paper, f'Paper {paper}', TENANT, YEAR, verified, f'{{"{YEAR}": {cites}}}',
                 f'{{"cited_by": {{"value": {cites}}}}}'])
            for order, uid in enumerate(authors, 1):
                run('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,%s)',
                    [uid, paper, order, ', '.join(NAMES[a] for a in authors)])

    def deactivate(self):
        self.cur.execute('UPDATE "Users" SET "IsActive" = FALSE WHERE "UserID" = ANY(%s)', [list(INACTIVE)])

    # Every place of the site that lists or counts researchers.
    def signed_in(self, view, params=None, **kwargs):
        request = RequestFactory().get('/', params or {})
        request.user = SimpleNamespace(is_authenticated=True, user_id=ANNA, tenant_id=TENANT, user_type='Admin',
                                       has_litrix_perm=lambda code: True)
        force_authenticate(request, user=request.user)
        answer = view(request, **kwargs)
        if hasattr(answer, 'render') and not getattr(answer, 'is_rendered', True):
            answer.accepted_renderer = None
        self.assertEqual(answer.status_code, 200, getattr(answer, 'data', None))
        return answer

    def public(self, view, **kwargs):
        return view(RequestFactory().get('/'), tenant_slug=SLUG, **kwargs)

    @staticmethod
    def rows(data):
        return [dict(r) for r in (data['results'] if isinstance(data, dict) else data)]

    @staticmethod
    def workbook(answer):
        book = load_workbook(io.BytesIO(answer.content))
        return {ws.title: [list(r) for r in ws.iter_rows(values_only=True)] for ws in book}

    def site(self):
        department = views.DepartmentViewSet.as_view
        researcher = ResearcherViewSet.as_view
        mine = lambda rows: [r for r in rows if r['department_id'] == DEPT]   # noqa: E731
        ai = {'tenant_id': TENANT}
        overview = self.signed_in(views.overview).data
        return {
            'public overview': self.public(public_views.overview).data,
            'public departments': self.rows(self.public(public_views.departments_list).data),
            'public researchers': self.rows(self.public(public_views.researchers_list).data),
            'public excel': self.workbook(self.public(public_views.export_excel)),
            'overview': overview,
            'excel': self.workbook(self.signed_in(exports.export_excel)),
            'departments': mine(self.rows(self.signed_in(department({'get': 'list'})).data)),
            'department': dict(self.signed_in(department({'get': 'retrieve'}), pk=DEPT).data),
            'department researchers': self.rows(self.signed_in(department({'get': 'researchers'}), pk=DEPT).data),
            'researchers': self.rows(self.signed_in(researcher({'get': 'list'})).data),
            'all researchers': self.rows(self.signed_in(researcher({'get': 'all'})).data),
            'researcher search': self.rows(self.signed_in(researcher({'get': 'search'}), {'q': 'son'}).data),
            'search': self.signed_in(views.universal_search, {'q': 'son'}).data,
            'suggestions': self.signed_in(network_views.researcher_network, {'mode': 'interests'}, pk=str(ANNA)).data,
            'sync': self.signed_in(sync_views.list_syncable_researchers).data['researchers'],
            'ai top': ai_tools.get_top_researchers(**ai),
            'ai find': ai_tools.find_researcher('son', **ai),
            'ai departments': ai_tools.get_department_stats(**ai),
            'ai compare': ai_tools.compare_departments(**ai),
        }

    @staticmethod
    def people(site):
        """The user ids, or the names, that each list shows."""
        ids = lambda rows: sorted(r['user_id'] for r in rows)   # noqa: E731
        by_name = {name: uid for uid, name in NAMES.items()}
        named = lambda names: sorted(by_name[n] for n in names)   # noqa: E731
        shown = {k: ids(site[k]) for k in ('public researchers', 'department researchers', 'researchers',
                                           'all researchers', 'researcher search')}
        shown['public excel'] = named(r[0] for r in site['public excel']['Researchers'][1:])
        shown['excel'] = sorted(int(r[9].removeprefix('scholar')) for r in site['excel']['Researchers'][1:]
                                if r[9] and r[9].startswith('scholar99101'))
        shown['search'] = ids(site['search']['profiles'])
        shown['sync'] = sorted(r['UserID'] for r in site['sync'])
        shown['suggestions'] = sorted(int(n['litrix_id'][4:]) for n in site['suggestions']['nodes'] if n['kind'] == 'interest')
        shown['top researchers'] = ids(site['overview']['top_researchers'])
        shown['ai top'] = named(r['name'] for r in site['ai top']['researchers'])
        shown['ai find'] = named(r['name'] for r in site['ai find']['researchers'])
        return shown

    @staticmethod
    def head_counts(site):
        overview = site['overview']
        excel_department = next(r for r in site['excel'][f'Departments {YEAR}'] if r[0] == 'Dept 9910')
        return {
            'public overview': site['public overview']['total_researchers'],
            'public department': site['public departments'][0]['researchers_count'],
            'public excel': site['public excel']['Overview'][4][0],
            'public excel department': site['public excel'][f'Departments {YEAR}'][1][1],
            'overview': overview['totals']['researchers'],
            'overview, synced': overview['totals']['active_researchers'],
            'overview department': overview['departments'][0]['total_researchers'],
            'overview department, synced': overview['departments'][0]['active_researchers'],
            'excel department': excel_department[1],
            'departments page': site['departments'][0]['total_researchers'],
            'departments page, synced': site['departments'][0]['active_researchers'],
            'one department': site['department']['total_researchers'],
            'ai departments': site['ai departments']['departments'][0]['researchers'],
            'ai compare': site['ai compare']['departments'][0]['researchers'],
        }

    @staticmethod
    def papers(site):
        """Everything about papers: totals, departments, citations, author names."""
        people = ('researchers', 'active_researchers', 'avg_h_index')
        heads = ('total_researchers', 'active_researchers', 'researchers_count', 'avg_h_index', 'max_h_index')
        without = lambda d, keys: {k: v for k, v in d.items() if k not in keys}   # noqa: E731
        return {
            'public overview': without(site['public overview'], heads),
            'public departments': [without(d, heads) for d in site['public departments']],
            'overview': without(site['overview']['totals'], people),
            'overview departments': [without(d, heads) for d in site['overview']['departments']],
            'departments': [without(d, heads) for d in site['departments']],
            'department': without(site['department'], heads),
            'public excel': {k: v for k, v in site['public excel'].items() if k[:7] in ('Summary', 'Journal', 'Confere')},
            'public excel departments': [[c for i, c in enumerate(r) if i != 1]
                                         for r in site['public excel'][f'Departments {YEAR}']],
            'excel': {k: v for k, v in site['excel'].items() if k[:7] in ('Summary', 'Journal', 'Confere')},
            'excel departments': [[c for i, c in enumerate(r) if i != 1] for r in site['excel'][f'Departments {YEAR}']],
            'ai': [without(d, ('researchers',)) for d in site['ai departments']['departments']],
        }

    def test_lists_and_head_counts_have_active_members_only(self):
        before = self.site()
        everybody = {k: v for k, v in self.people(before).items()}
        self.assertEqual(everybody['public researchers'], sorted(NAMES))
        self.assertEqual(set(self.head_counts(before).values()), {5})
        self.deactivate()
        after = self.site()
        for place, shown in self.people(after).items():
            with self.subTest(place):
                self.assertEqual(shown, [uid for uid in everybody[place] if uid not in INACTIVE])
                self.assertTrue(set(everybody[place]) & set(INACTIVE), 'the fixture shows nobody inactive here')
        self.assertEqual(self.head_counts(after), {k: 2 for k in self.head_counts(before)})
        self.assertEqual(after['search']['counts']['researchers'], 1)
        # First page of the Excel files: members, and those synced / with a paper in the window.
        # The signed-in file also counts the other rows of the test database.
        first = lambda site, book: [int(str(site[book]['Overview'][i][0]).split()[0]) for i in (4, 5)]   # noqa: E731
        self.assertEqual([a - b for a, b in zip(first(before, 'excel'), first(after, 'excel'))], [3, 3])
        self.assertEqual((first(before, 'public excel'), first(after, 'public excel')), ([5, 3], [2, 2]))

    def test_papers_citations_and_author_names_stay(self):
        before = self.papers(self.site())
        self.assertEqual(before['public overview']['total_papers'], 2)
        self.assertIn('Wanda Writerson', str(before['public excel']))
        self.deactivate()
        self.assertEqual(self.papers(self.site()), before)
        paper = self.public(public_views.paper_detail, paper_id=SHARED).data
        self.assertEqual([(a['name'], a['has_profile']) for a in paper['internal_authors']],
                         [('Wanda Writerson', True), ('Anna Activeson', True), ('Nulla Noflag', True)])

    def test_the_page_of_a_department_equals_the_view_while_everybody_is_active(self):
        self.cur.execute('SELECT total_researchers, active_researchers, avg_h_index, max_h_index '
                         'FROM v_department_stats WHERE department_id = %s', [DEPT])
        row = self.site()['departments'][0]
        self.assertEqual((row['total_researchers'], row['active_researchers'], float(row['avg_h_index']), row['max_h_index']),
                         tuple(map(float, self.cur.fetchone())))

    def test_the_public_profile_of_an_inactive_member(self):
        def profile(uid):
            return self.public(public_views.researcher_profile, litrix_id=lit(uid))
        before = {uid: profile(uid).data for uid in (ANNA, WRITER)}
        self.assertEqual([profile(uid).status_code for uid in NAMES], [200] * 5)
        self.deactivate()
        self.assertEqual({uid: profile(uid).status_code for uid in NAMES},
                         {ANNA: 200, NULLA: 200, EMPTY: 404, WRITER: 200, REVIEW: 404})
        self.assertEqual(profile(WRITER).data, before[WRITER])
        # A co-author keeps the name and the count, and has no link to a missing page.
        people = {c['litrix_id']: c for c in profile(ANNA).data['coauthors']}
        self.assertEqual([people[lit(uid)]['has_profile'] for uid in (WRITER, REVIEW)], [True, False])
        for c in before[ANNA]['coauthors']:
            self.assertEqual({**c, 'has_profile': None}, {**people[c['litrix_id']], 'has_profile': None})

    def test_searching_an_inactive_member_does_not_offer_the_co_authors(self):
        self.deactivate()
        found = self.signed_in(views.universal_search, {'q': 'writerson'}).data
        self.assertEqual((found['profiles'], found['counts']['researchers']), ([], 0))
        # The author line is still the fallback for a name that is nobody's own.
        found = self.signed_in(views.universal_search, {'q': 'Reviewson, Anna'}).data
        self.assertEqual([p['user_id'] for p in found['profiles']], [ANNA])


if __name__ == '__main__':
    unittest.main(verbosity=2)
