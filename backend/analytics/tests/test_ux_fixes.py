# Search finds a member by their own names first and counts official papers with
# the Al-Baha toggle on; made-up addresses stay out of the Excel files; the public
# profile names a co-author who is a member without an author line; the audit log
# keeps the address of the person, not of the proxy.
#
# Invented data. Every fixture row lives in one transaction that is always rolled
# back. Connects only to ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_ux_fixes.py
import io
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
from openpyxl import load_workbook  # noqa: E402
from rest_framework.test import force_authenticate  # noqa: E402

from accounts.common import audit, client_ip  # noqa: E402
from analytics import campaign_views, exports, public_views, views  # noqa: E402

TENANT, SLUG = 9909001, 'ux-fixes-test'
ZED, BOB, AMAL, ADMIN = 9909101, 9909102, 9909103, 9909104
PAPER = 9909200
LINE = 'Z Zedkrich, B Bobson, A Amalsson, X Outsider'      # the whole author list


class UxFixesTests(unittest.TestCase):
    def setUp(self):
        atomic = transaction.atomic()
        atomic.__enter__()

        def undo():
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
        self.addCleanup(undo)
        self.cur = connection.cursor()
        self.addCleanup(self.cur.close)
        self.cur.execute('INSERT INTO "Tenant" ("TenantID","Name","Slug","Status") OVERRIDING SYSTEM VALUE '
                         "VALUES (%s,%s,%s,'active')", [TENANT, SLUG, SLUG])
        for uid, first, middle, last, scholar, email, kind in (
                (ZED, 'Zed', 'Quill', 'Zedkrich', None, 'zed@example.com', 'Researcher'),
                (BOB, 'Bob', None, 'Bobson', 'Robert Bobson', 'pending.9909@litrix.placeholder', 'Researcher'),
                (AMAL, '', None, '', None, 'pending.9910@litrix.placeholder', 'Researcher'),
                (ADMIN, 'Outsider', None, 'Admin', None, 'admin9909@example.com', 'Admin')):
            self.cur.execute('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","MiddleName","LastName","ScholarDisplayName",'
                             '"Email","TenantID","UserType","IsActive","Litrix_ID") OVERRIDING SYSTEM VALUE '
                             "VALUES (%s,'اختبار',%s,%s,%s,%s,%s,%s,%s,TRUE,%s)",
                             [uid, first, middle, last, scholar, email, TENANT, kind, f'Lit-{uid}'])
        # (verified, excluded, title): 2 official of 6; 5 are papers at all.
        papers = ((True, None, 'One'), (True, None, 'Two'), (None, None, 'Not verified'), (False, None, 'Elsewhere'),
                  (True, None, 'RETRACTED: three'), (True, 'EDITORIAL', 'Call for papers'))
        for i, (verified, excluded, title) in enumerate(papers):
            self.cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType",'
                             '"AffiliationVerified","ExcludedReason") OVERRIDING SYSTEM VALUE '
                             "VALUES (%s,%s,%s,2025,'Journal',%s,%s)", [PAPER + i, f'{title} 9909', TENANT, verified, excluded])
            for order, uid in enumerate((ZED, BOB, AMAL), 1):
                # The author line differs from paper to paper.
                self.cur.execute('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,%s)',
                                 [uid, PAPER + i, order, LINE + (' et al' if i % 2 else '')])

    def user(self):
        # An Admin: for everybody else the Al-Baha filter is always on.
        return SimpleNamespace(is_authenticated=True, user_id=ZED, tenant_id=TENANT, user_type='Admin', has_litrix_perm=lambda code: True)

    def search(self, q, **params):
        request = RequestFactory().get('/', {'q': q, **params})
        request.user = self.user()
        force_authenticate(request, user=request.user)
        data = views.universal_search(request).data
        return [p['user_id'] for p in data['profiles']], data

    def test_a_name_finds_its_member_and_not_the_co_authors(self):
        for q in ('zedkrich', 'Zed Zedkrich', 'zed quill zedkrich', 'zed@example', f'Lit-{ZED}'):
            found, data = self.search(q)
            self.assertEqual((found, data['counts']['researchers']), ([ZED], 1), q)
        self.assertEqual(self.search('robert bobson')[0], [BOB])     # the Scholar name
        self.assertEqual(len(self.search('اختبار')[0]), 3)            # the Arabic name; no admin account

    def test_the_author_line_is_used_only_when_no_member_matches(self):
        found, data = self.search('a amalsson')
        self.assertEqual((sorted(found), data['counts']['researchers']), ([ZED, BOB, AMAL], 3))
        # The name of an admin account is not a match, so it does not stop the fallback.
        self.assertEqual(self.search('outsider')[1]['counts']['researchers'], 3)
        self.assertEqual(self.search('nobody 9909x')[1]['counts']['researchers'], 0)

    def test_the_card_counts_official_papers_with_the_toggle_on(self):
        self.assertEqual(self.search('zedkrich', affiliation='albaha')[1]['profiles'][0]['papers'], 2)
        self.assertEqual(self.search('zedkrich')[1]['profiles'][0]['papers'], 5)
        profile = public_views.researcher_profile(RequestFactory().get('/'), litrix_id=f'Lit-{ZED}', tenant_slug=SLUG).data
        self.assertEqual(profile['stats']['total_papers'], 2)          # the same number

    def test_a_member_without_a_name_is_one_co_author_without_an_author_line(self):
        self.cur.execute('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") '
                         "VALUES (NULL,%s,4,'X Outsider')", [PAPER])
        people = public_views.researcher_profile(RequestFactory().get('/'), litrix_id=f'Lit-{ZED}', tenant_slug=SLUG).data['coauthors']
        self.assertEqual([(p['litrix_id'], p['name'], p['shared_papers']) for p in people],
                         [(f'Lit-{BOB}', 'Robert Bobson', 2), (f'Lit-{AMAL}', None, 2), (None, 'X Outsider', 1)])

    def test_made_up_addresses_stay_out_of_the_excel_files(self):
        self.cur.execute('INSERT INTO "ReportCampaign" ("TenantID","Title","TargetYears","OpensAt","ClosesAt","Status","ScopeType",'
                         '"CreatedByUserID") VALUES (%s,%s,ARRAY[2025],NOW(),NOW() + INTERVAL %s,%s,%s,%s) RETURNING "CampaignID"',
                         [TENANT, 'T', '1 day', 'active', 'all', ADMIN])
        campaign = self.cur.fetchone()[0]
        for uid in (ZED, BOB):
            self.cur.execute('INSERT INTO "ReportSubmission" ("CampaignID","UserID","Status") VALUES (%s,%s,\'pending\')', [campaign, uid])
        request = RequestFactory().get('/')
        request.user = self.user()
        force_authenticate(request, user=request.user)
        answer = campaign_views.campaign_export(request, campaign)
        rows = load_workbook(io.BytesIO(answer.content))['Researchers'].iter_rows(min_row=2, values_only=True)
        self.assertEqual({r[3]: r[2] for r in rows}, {f'Lit-{ZED}': 'zed@example.com', f'Lit-{BOB}': 'No email yet'})

        self.cur.execute(f'SELECT {exports._ALBAHA_AUTHORS_EN_SQL} FROM (SELECT %s AS paper_id) v', [PAPER])
        self.assertEqual(self.cur.fetchone()[0], f'Zed Zedkrich, Robert Bobson, Researcher Lit-{AMAL}')

    def test_the_audit_log_keeps_the_address_of_the_person(self):
        def ip(**meta):
            return client_ip(SimpleNamespace(META={'REMOTE_ADDR': '127.0.0.1', **meta}))
        self.assertEqual(ip(HTTP_CF_CONNECTING_IP='203.0.113.7'), '203.0.113.7')
        self.assertEqual(ip(HTTP_CF_CONNECTING_IP=' 2001:DB8::0:1 '), '2001:db8::1')
        for bad in ('', 'unknown', '203.0.113.7, 10.0.0.1', '999.1.1.1', 'fe80::1%' + 'x' * 80, "1.1.1.1'; --"):
            self.assertEqual(ip(HTTP_CF_CONNECTING_IP=bad), '127.0.0.1', bad)
        self.assertEqual(ip(HTTP_X_FORWARDED_FOR='198.51.100.9'), '127.0.0.1')     # anybody can send this one
        self.assertIsNone(client_ip(None))
        self.assertIsNone(client_ip(SimpleNamespace(META={})))

        request = RequestFactory().get('/', HTTP_CF_CONNECTING_IP='203.0.113.7')
        audit(ZED, TENANT, 'test.ip', request=request)
        self.cur.execute('SELECT "IpAddress" FROM "AuditLog" WHERE "TenantID" = %s', [TENANT])
        self.assertEqual(self.cur.fetchall(), [('203.0.113.7',)])


if __name__ == '__main__':
    unittest.main(verbosity=2)
