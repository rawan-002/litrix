# The numbers people compare between pages: the welcome page, "Publications per
# Year" on the overview, and the public profile.
#
# Every fixture row lives in one transaction that is always rolled back. Connects
# only to ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_ux_trust_numbers.py
import json
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from django.urls import resolve  # noqa: E402

from analytics import public_views, views  # noqa: E402
from analytics.ai_views import _system_prompt  # noqa: E402

TENANT, SLUG = 9907001, 'ux-trust-test'
CS, IS = 9907010, 9907011
ANA, BEN = 9907101, 9907102
YEAR = datetime.now().year
# (id, title, year, verified, excluded, citations, citations by year, authors)
SHARED, SOLO, OLD, RETRACTED, EXCLUDED, PENDING, ELSEWHERE = range(9907201, 9907208)
PAPERS = (
    (SHARED, 'Shared by two departments', YEAR, True, None, 10, {str(YEAR): 4, str(YEAR - 1): 6}, (ANA, BEN)),
    (SOLO, 'One department', YEAR, True, None, 5, {str(YEAR): 5}, (ANA,)),
    (OLD, 'An older paper', YEAR - 1, True, None, 7, {str(YEAR): 1}, (BEN, ANA)),
    (RETRACTED, 'RETRACTED: a paper', YEAR, True, None, 100, None, (ANA,)),
    (EXCLUDED, 'A call for papers', YEAR, True, 'EDITORIAL', 1000, None, (ANA,)),
    (PENDING, 'Not verified yet', YEAR, None, None, 20, {str(YEAR): 20}, (ANA,)),
    (ELSEWHERE, 'Written elsewhere', YEAR, False, None, 30, {str(YEAR): 30}, (ANA,)),
)


class UxTrustTests(unittest.TestCase):
    def setUp(self):
        atomic = transaction.atomic()
        atomic.__enter__()

        def undo():
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
        self.addCleanup(undo)
        self.cur = connection.cursor()
        self.addCleanup(self.cur.close)

    def seed(self, tenant):
        run = self.cur.execute
        for did, name in ((CS, 'Computer Science'), (IS, 'Information Systems')):
            run('INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s)', [did, tenant, name])
        for uid, dept, active in ((ANA, CS, True), (BEN, IS, True), (9907103, IS, False)):
            run('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType",'
                '"IsActive","Litrix_ID") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,'اختبار','Test','Person',%s,%s,'Researcher',%s,%s)",
                [uid, f'ux{uid}@example.com', tenant, active, f'Lit-{uid}'])
            run('INSERT INTO "Researcher" ("UserID","CitationsByYear") VALUES (%s,\'{"2024": 9999}\')', [uid])
            run('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                "VALUES (%s,%s,'2020-01-01',TRUE)", [uid, dept])
        for pid, title, year, verified, excluded, cited, by_year, authors in PAPERS:
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","AffiliationVerified",'
                '"ExcludedReason","RawData_Log","CitationsByYear") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,'Journal',%s,%s,%s,%s)",
                [pid, title, tenant, year, verified, excluded, json.dumps({'cited_by_count': cited}),
                 json.dumps(by_year) if by_year else None])
            for order, uid in enumerate(authors, 1):
                run('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,\'T\')',
                    [uid, pid, order])

    def seed_tenant(self):
        self.cur.execute('INSERT INTO "Tenant" ("TenantID","Name","Slug","Status") OVERRIDING SYSTEM VALUE '
                         "VALUES (%s,%s,%s,'active')", [TENANT, SLUG, SLUG])
        self.seed(TENANT)

    def overview(self, permissions=('view_all_researchers',), user_id=ANA, **params):
        request = RequestFactory().get('/', {'affiliation': 'albaha', **params})
        request.user = SimpleNamespace(is_authenticated=True, user_id=user_id, tenant_id=TENANT,
                                       has_litrix_perm=lambda code: code in permissions)
        return views.overview(request).data

    def test_public_stats_count_official_papers_and_active_researchers(self):
        def stats():
            return resolve('/public-stats/', urlconf='accounts.urls').func(RequestFactory().get('/')).data
        before = stats()
        self.cur.execute('SELECT 1 FROM "Tenant" WHERE "TenantID" = 1')
        self.assertTrue(self.cur.fetchone(), 'the landing page describes tenant 1')
        self.seed(1)
        after = stats()
        added = {k: after[k] - before[k] for k in before}
        self.assertEqual(added, {'papers': 3, 'papers_this_year': 2, 'researchers': 2, 'departments': 2,
                                 'q1_journals': 0})

    def test_public_stats_ignore_other_tenants(self):
        request = RequestFactory().get('/')
        func = resolve('/public-stats/', urlconf='accounts.urls').func
        before = func(request).data
        self.seed_tenant()
        self.assertEqual(func(request).data, before)

    def test_a_shared_paper_counts_once_per_year(self):
        self.seed_tenant()
        data = self.overview()
        by_year = {r['year']: (r['papers'], r['citations']) for r in data['by_year']}
        # RETRACTED is in this page's numbers too: it only leaves out excluded papers.
        self.assertEqual(by_year[YEAR], (3, 10))
        self.assertEqual(by_year[YEAR - 1], (1, 6))
        self.assertEqual(sorted(by_year), data['chart_years'])
        added_up = sum(r['papers'] for d in data['departments'] for r in d['by_year'] if r['year'] == YEAR)
        self.assertEqual(added_up, 4)                   # what the chart showed before

    def test_the_year_series_equals_the_totals_of_that_year(self):
        self.seed_tenant()
        for affiliation in ('albaha', 'all'):
            for permissions in (('view_all_researchers',), ('view_dept_researchers',)):
                every = self.overview(permissions, affiliation=affiliation)
                for year in (YEAR - 1, YEAR):
                    with self.subTest(affiliation=affiliation, permissions=permissions, year=year):
                        row = next(r for r in every['by_year'] if r['year'] == year)
                        one = self.overview(permissions, affiliation=affiliation, year=year)
                        self.assertEqual((row['papers'], row['citations']),
                                         (one['totals']['papers'], one['totals']['citations']))
                        self.assertEqual(one['by_year'], [row])

    def test_a_head_of_department_gets_only_the_own_department(self):
        self.seed_tenant()
        data = self.overview(('view_dept_researchers',), user_id=BEN)
        self.assertEqual([(r['papers'], r['citations']) for r in data['by_year'][-2:]], [(1, 6), (1, 5)])

    def profile(self, uid):
        return public_views.researcher_profile(RequestFactory().get('/'), litrix_id=f'Lit-{uid}', tenant_slug=SLUG).data

    def test_public_profile_shows_official_numbers_and_the_full_career(self):
        self.seed_tenant()
        data = self.profile(ANA)
        self.assertEqual((data['stats']['total_papers'], data['stats']['total_citations']), (3, 22))
        self.assertEqual(data['career'], {'total_papers': 6, 'total_citations': 172})
        self.assertEqual([p['paper_id'] for p in data['papers'] if p['official']], [SOLO, SHARED, OLD])
        self.assertEqual([p['official'] for p in data['papers']], [True] * 3 + [False] * 3)
        self.assertEqual(data['citations_by_year_chart'],
                         [{'year': YEAR - 1, 'citations': 6}, {'year': YEAR, 'citations': 10}])

    def test_public_profile_without_papers(self):
        self.seed_tenant()
        # An inactive member without papers has no public profile.
        self.cur.execute('UPDATE "Users" SET "IsActive" = TRUE WHERE "UserID" = 9907103')
        data = self.profile(9907103)
        self.assertEqual((data['stats']['total_papers'], data['career'], data['papers'], data['citations_by_year_chart']),
                         (0, {'total_papers': 0, 'total_citations': 0}, [], []))

    def test_public_dashboard_says_which_years_it_covers(self):
        self.seed_tenant()
        for params in ({}, {'year': public_views.DASHBOARD_YEARS[0]}):
            data = public_views.overview(RequestFactory().get('/', params), tenant_slug=SLUG).data
            self.assertEqual(data['dashboard_years'], list(public_views.DASHBOARD_YEARS))

    def test_the_ai_prompt_uses_the_college_name(self):
        self.assertIn("College of Computing and Information. Today's", _system_prompt())


if __name__ == '__main__':
    unittest.main(verbosity=2)
