# The public department cards count official papers only, and the search says how
# many matches each tab has.
#
# Every fixture row lives in one transaction that is always rolled back. Connects
# only to ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_ux_daily.py
import os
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
from rest_framework.test import force_authenticate  # noqa: E402

from analytics import public_views, views  # noqa: E402

TENANT, OTHER, SLUG = 9908001, 9908002, 'ux-daily-test'
CS, ANA, JOURNAL = 9908010, 9908101, 9908301
# (id, title, venue, verified, excluded, tenant)
PAPERS = (
    (9908201, 'Zebra official', 'Journal', True, None, TENANT),
    (9908202, 'Zebra conference', 'Conference', True, None, TENANT),
    (9908203, 'Zebra not verified', 'Journal', None, None, TENANT),
    (9908204, 'Zebra written elsewhere', 'Journal', False, None, TENANT),
    (9908205, 'RETRACTED: zebra', 'Journal', True, None, TENANT),
    (9908206, 'Zebra call for papers', 'Journal', True, 'EDITORIAL', TENANT),
    (9908207, 'Zebra book', 'Book', True, None, TENANT),
    (9908208, 'Zebra chapter', 'BookChapter', True, None, TENANT),
    (9908209, 'Zebra of another tenant', 'Journal', True, None, OTHER),
)


class UxDailyTests(unittest.TestCase):
    def setUp(self):
        atomic = transaction.atomic()
        atomic.__enter__()

        def undo():
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
        self.addCleanup(undo)
        cur = connection.cursor()
        self.addCleanup(cur.close)
        for tid, slug in ((TENANT, SLUG), (OTHER, SLUG + '-2')):
            cur.execute('INSERT INTO "Tenant" ("TenantID","Name","Slug","Status") OVERRIDING SYSTEM VALUE '
                        "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        cur.execute('INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") OVERRIDING SYSTEM VALUE '
                    "VALUES (%s,%s,'Computer Science')", [CS, TENANT])
        # Ten people whose name matches the search, one of them with the papers.
        for uid in range(ANA, ANA + 10):
            cur.execute('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType",'
                        '"IsActive","Litrix_ID") OVERRIDING SYSTEM VALUE '
                        "VALUES (%s,'اختبار','Zebra','Person',%s,%s,'Researcher',TRUE,%s)",
                        [uid, f'uxd{uid}@example.com', TENANT, f'Lit-{uid}'])
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', [ANA])
        cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                    "VALUES (%s,%s,'2020-01-01',TRUE)", [ANA, CS])
        cur.execute('INSERT INTO "Journals" ("JournalID","JournalName") OVERRIDING SYSTEM VALUE VALUES (%s,%s)',
                    [JOURNAL, 'Journal of Invented Studies 9908'])
        cur.execute('INSERT INTO "JournalRankings" ("JournalID","RankingYear","Quartile","Source") '
                    "VALUES (%s,2025,'Q1','SCImago')", [JOURNAL])
        for pid, title, venue, verified, excluded, tenant in PAPERS:
            cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType",'
                        '"AffiliationVerified","ExcludedReason","JournalID") OVERRIDING SYSTEM VALUE '
                        'VALUES (%s,%s,%s,2025,%s,%s,%s,%s)', [pid, title, tenant, venue, verified, excluded, JOURNAL])
            cur.execute('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") '
                        "VALUES (%s,%s,1,'T')", [ANA, pid])

    def search(self, **params):
        request = RequestFactory().get('/', {'q': 'zebra', **params})
        request.user = SimpleNamespace(is_authenticated=True, user_id=ANA, tenant_id=TENANT, user_type='Admin',
                                       has_litrix_perm=lambda code: True)
        force_authenticate(request, user=request.user)
        return views.universal_search(request).data

    def test_department_cards_count_official_papers_of_the_tenant(self):
        def cards(year):
            return public_views.departments_list(RequestFactory().get('/', {'year': year}), tenant_slug=SLUG).data['results']
        [card] = cards('2025')
        # Official: the article, the conference paper, the book and the chapter.
        # Only the article has a quartile that counts.
        self.assertEqual((card['papers_count'], card['q1_papers']), (4, 1))
        overview = public_views.overview(RequestFactory().get('/', {'year': '2025'}), tenant_slug=SLUG).data
        self.assertEqual((overview['total_papers'], overview['q1_papers']), (4, 1))
        self.assertEqual(cards('2026')[0]['papers_count'], 0)

    def test_search_counts_every_tab_whatever_tab_is_open(self):
        expected = {'publications': 5, 'books': 2, 'researchers': 10}   # everything not excluded, of this tenant
        for venue in ('', 'Journal,Conference', 'Book,BookChapter', 'Conference'):
            data = self.search(venue_type=venue)
            self.assertEqual(data['counts'], expected, venue)
            self.assertEqual(len(data['profiles']), 8)
        self.assertEqual(len(self.search(venue_type='Journal,Conference')['papers']), 5)
        self.assertEqual(len(self.search(venue_type='Book,BookChapter')['papers']), 2)

    def test_search_counts_follow_the_affiliation_and_month_filters(self):
        counts = self.search(affiliation='albaha')['counts']
        self.assertEqual((counts['publications'], counts['books']), (4, 2))   # not the one written elsewhere
        self.assertEqual(self.search(**{'from': '2026-01'})['counts'], {'publications': 0, 'books': 0, 'researchers': 10})
        self.assertEqual(self.search(q='nothing like this')['counts'], {'publications': 0, 'books': 0, 'researchers': 0})


if __name__ == '__main__':
    unittest.main(verbosity=2)
