# The search box of the Affiliation Review page (?q= on /affiliation-review/papers/),
# through the real view and a real database. Everything runs in one transaction that is
# rolled back, so no row is left behind.
#
# Hard requirement: only ever ::1:5433/litrix_mt_test -- never production, never .env
# (settings_local_test guards the connection).
#
# Usage (from backend/):  python analytics/tests/test_affiliation_review_search.py
import os
import sys
import unittest

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from rest_framework.test import APIRequestFactory, force_authenticate  # noqa: E402

from analytics import affiliation_review_views as views  # noqa: E402

TENANT, OTHER_TENANT = 9909001, 9909002
SAFAA, OTHER_MEMBER, NOOR = 9909101, 9909102, 9909103
DOI = '10.1109/ACCESS.2020.3009169'
(TOUR, OLD, PERCENT, PLAIN_PERCENT, UNDERSCORE, PLAIN_UNDERSCORE, BACKSLASH, OTHERS, SHARED, NUMBER, DECIDED,
 ) = PAPERS = list(range(9909201, 9909212))


class User:
    is_authenticated = is_active = True

    def __init__(self, tenant_id=TENANT, perms=('review_affiliation',)):
        self.user_id, self.tenant_id, self.perms = 1, tenant_id, perms

    def has_litrix_perm(self, perm):
        return perm in self.perms


class SearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.atomic = transaction.atomic()
        cls.atomic.__enter__()
        cls.addClassCleanup(cls.roll_back)
        with connection.cursor() as cur:
            for tid, slug in ((TENANT, 'review-search'), (OTHER_TENANT, 'review-search-other')):
                cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                            "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
            for uid, tid, first, last, arabic, english in (
                    (SAFAA, TENANT, 'صفاء', 'الردادي', 'صفاء يوسف سليم الردادي', 'Safaa Alraddadi'),
                    (NOOR, TENANT, 'Noor', 'Alharbi', None, None),
                    (OTHER_MEMBER, OTHER_TENANT, 'Hidden', 'Colleague', 'زميل مخفي', 'Hidden Colleague')):
                cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","FullName_Ar","ScholarDisplayName",'
                            '"TenantID","UserType","Litrix_ID","PasswordHash") OVERRIDING SYSTEM VALUE '
                            "VALUES (%s,%s,%s,%s,%s,%s,'Researcher',%s,'x')",
                            [uid, first, last, arabic, english, tid, f'Lit-{uid}'])
            for pid, title, year, doi, verified, authors in (
                    (TOUR, 'Smart Tour Guide in Makkah City', 2022, None, None, [(SAFAA, 'S. Alraddadi')]),
                    (OLD, 'Access control for sensors', 2020, DOI, None, [(NOOR, 'N. Alharbi'), (None, 'Bo Zhang')]),
                    (PERCENT, 'A 50% faster scan', 2025, None, None, [(NOOR, 'N. Alharbi')]),
                    (PLAIN_PERCENT, 'A 500 times faster scan', 2025, None, None, [(NOOR, 'N. Alharbi')]),
                    (UNDERSCORE, 'The snake_case habit', 2025, None, None, [(NOOR, 'N. Alharbi')]),
                    (PLAIN_UNDERSCORE, 'The snakeXcase habit', 2025, None, None, [(NOOR, 'N. Alharbi')]),
                    (BACKSLASH, r'Paths like C:\temp', 2025, None, None, [(NOOR, 'N. Alharbi')]),
                    (OTHERS, 'Smart Tour Guide of another university', 2025, '10.1234/others', None,
                     [(OTHER_MEMBER, 'H. Colleague')]),
                    (SHARED, 'A shared paper', 2025, None, None, [(NOOR, 'N. Alharbi'), (OTHER_MEMBER, 'H. C.')]),
                    (NUMBER, f'Report {TOUR}', 2025, None, None, [(NOOR, 'N. Alharbi')]),
                    (DECIDED, 'Smart Tour Guide already decided', 2025, None, True, [(SAFAA, 'S. Alraddadi')])):
                cur.execute('INSERT INTO "ResearchPaper" ("PaperID","TenantID","Title","PubYear","DOI",'
                            '"AffiliationVerified") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,%s)',
                            [pid, TENANT, title, year, doi, verified])
                for order, (uid, name) in enumerate(authors, 1):
                    cur.execute('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") '
                                'VALUES (%s,%s,%s,%s)', [uid, pid, order, name])

    @classmethod
    def roll_back(cls):
        transaction.set_rollback(True)
        cls.atomic.__exit__(None, None, None)

    def get(self, q=None, user=None, **params):
        params = {'yearMin': '', **params, **({} if q is None else {'q': q})}
        request = APIRequestFactory().get('/api/affiliation-review/papers/', params)
        force_authenticate(request, user=user or User())
        return views.null_affiliation_papers(request)

    def found(self, q, **params):
        response = self.get(q, **params)
        self.assertEqual(response.status_code, 200, response.data)
        ids = [p['paperId'] for p in response.data['papers']]
        self.assertEqual(response.data['total'], len(ids))
        return ids

    def test_title_any_case_every_word(self):
        self.assertEqual(self.found('makkah SMART'), [TOUR])
        self.assertEqual(self.found('smart sensors'), [])
        self.assertEqual(self.found('  tour  '), [TOUR])

    def test_printed_author_name(self):
        self.assertEqual(self.found('zhang'), [OLD])
        self.assertEqual(self.found('Zhang, Bo'), [OLD])

    def test_words_may_be_in_different_places(self):
        self.assertEqual(self.found('zhang sensors 10.1109'), [OLD])

    def test_member_names(self):
        self.assertEqual(self.found('صفاء الردادي'), [TOUR])
        self.assertEqual(self.found('safaa'), [TOUR])
        self.assertEqual(self.found('noor sensors'), [OLD])

    def test_doi(self):
        for q in (DOI, DOI.lower(), f'https://doi.org/{DOI}', f'http://dx.doi.org/{DOI}', f'doi: {DOI}',
                  f'https://doi.org/{DOI}.', 'https://doi.org/10.1109/access'):
            with self.subTest(q):
                self.assertEqual(self.found(q), [OLD])

    def test_paper_id_is_exact_and_text_still_counts(self):
        self.assertEqual(self.found(str(TOUR)), [NUMBER, TOUR])
        self.assertEqual(self.found(str(SHARED)), [SHARED])
        self.assertEqual(self.found(str(TOUR)[:-1]), [NUMBER])  # part of an ID is only text
        self.assertEqual(self.found(f'{SHARED} shared'), [])
        self.assertEqual(self.found('9' * 200), [])

    def test_wildcards_are_plain_text(self):
        self.assertEqual(self.found('50%'), [PERCENT])
        self.assertEqual(self.found('%'), [PERCENT])
        self.assertEqual(self.found('snake_case'), [UNDERSCORE])
        self.assertEqual(self.found('_'), [UNDERSCORE])
        self.assertEqual(self.found('\\'), [BACKSLASH])
        self.assertEqual(self.found("'; DROP TABLE x; --"), [])

    def test_empty_means_no_search_and_length_is_limited(self):
        everything = self.found(None)
        self.assertEqual(len(everything), len(PAPERS) - 2)
        self.assertEqual(self.found(''), everything)
        self.assertEqual(self.found('   '), everything)
        self.assertEqual(self.found('\x00'), everything)
        self.assertEqual(self.found('tour ' + ' ' * 195 + 'nothing'), [TOUR])  # cut after 200 characters

    def test_other_tenant(self):
        for q in ('another university', '10.1234/others', str(OTHERS), 'colleague'):
            with self.subTest(q):
                self.assertEqual(self.found(q), [])
        # Its member's name does not find a shared paper for us, but does for them.
        self.assertEqual(self.found('hidden'), [])
        self.assertEqual(self.found('مخفي'), [])
        self.assertEqual(self.found('hidden', user=User(OTHER_TENANT)), [SHARED, OTHERS][::-1])

    def test_no_permission(self):
        response = self.get('tour', user=User(perms=()))
        self.assertEqual((response.status_code, response.data['error']), (403, 'permission_denied'))

    def test_filters_total_order_and_paging(self):
        self.assertEqual(self.found('tour', yearMin='2024'), [])
        self.assertEqual(self.found('alharbi', hasDoi='true'), [OLD])
        everything = self.found('alharbi')
        self.assertEqual(everything, [PERCENT, PLAIN_PERCENT, UNDERSCORE, PLAIN_UNDERSCORE, BACKSLASH, SHARED,
                                      NUMBER, OLD])
        pages = [self.get('alharbi', limit=3, offset=o).data for o in (0, 3, 6)]
        self.assertEqual([p['total'] for p in pages], [8, 8, 8])
        self.assertEqual([x['paperId'] for p in pages for x in p['papers']], everything)


if __name__ == '__main__':
    unittest.main(verbosity=1)
