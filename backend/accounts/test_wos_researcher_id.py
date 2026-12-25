# Users."WosResearcherID" (2026-12-25): the migration, PATCH /users/<id>/, the users
# list and the two profile endpoints. Matching is tested in tools/test_enrich_from_wos.py.
#
# Everything runs in one transaction per test and is rolled back, the migration files too.
#
# Hard requirement: only ever ::1:5433/litrix_mt_test -- never production, never .env
# (settings_local_test guards the connection).
#
# Usage (from backend/):  python accounts/test_wos_researcher_id.py
import json
import os
import re
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import DatabaseError, connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from rest_framework.throttling import SimpleRateThrottle  # noqa: E402

from accounts import views  # noqa: E402
from analytics import public_views  # noqa: E402
from analytics.researcher_views import ResearcherViewSet  # noqa: E402
from wos_export import normalize_researcher_id  # noqa: E402

TENANT, OTHER_TENANT = 9911001, 9911002
ADMIN, ALI, SAAD, STRANGER = 9911101, 9911102, 9911103, 9911104
SLUG = 'rid-test'
RID = 'F-6616-2012'
LINK = 'https://www.webofscience.com/wos/author/record/'


class NormalizeTests(unittest.TestCase):
    def test_accepted_and_refused_values(self):
        for text, expected in (
                (RID, RID), (' f-6616-2012 ', RID), ('AAB-1234-2020', 'AAB-1234-2020'), (LINK + RID, RID),
                (LINK + 'f-6616-2012/?x=1', RID), ('webofscience.com/wos/author/rid/' + RID, RID),
                ('http://www.researcherid.com/rid/' + RID, RID), ('https://publons.com/researcher/' + RID, RID),
                (LINK + '1234567', None), ('https://evil.example/' + RID, None), ('ABCD-1234-2020', None),
                ('F-6616-201', None), (RID + '\n' + RID, None), ('F-6616-2012 (data truncated to fit)', None),
                ('F-٦٦١٦-2012', None), ('', None), (None, None), (5, None)):
            with self.subTest(text):
                self.assertEqual(normalize_researcher_id(text), expected)


class DatabaseCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        for name, value in (('allow_request', True), ('get_rate', None)):
            patcher = mock.patch.object(SimpleRateThrottle, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        atomic = transaction.atomic()
        atomic.__enter__()

        def undo():
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
        self.addCleanup(undo)
        self.cur = connection.cursor()
        self.addCleanup(self.cur.close)
        for tid, slug in ((TENANT, SLUG), (OTHER_TENANT, SLUG + '-b')):
            self.cur.execute('INSERT INTO "Tenant" ("TenantID","Name","Slug","Status") OVERRIDING SYSTEM VALUE '
                             "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        for uid, tenant in ((ADMIN, TENANT), (ALI, TENANT), (SAAD, TENANT), (STRANGER, OTHER_TENANT)):
            self.cur.execute(
                'INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive","Litrix_ID") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','User',%s,%s,'Researcher',TRUE,%s)",
                [uid, f'r{uid}@example.com', tenant, f'Lit-{uid - 9000000}'])

    def query(self, sql, *params):
        self.cur.execute(sql, params)
        return self.cur.fetchall()

    def stored(self, uid):
        return self.query('SELECT "WosResearcherID" FROM "Users" WHERE "UserID" = %s', uid)[0][0]

    def store(self, uid, value):
        self.cur.execute('UPDATE "Users" SET "WosResearcherID" = %s WHERE "UserID" = %s', [value, uid])


class MigrationTests(DatabaseCase):
    COLUMN = ('SELECT data_type, character_maximum_length, is_nullable FROM information_schema.columns '
              "WHERE table_schema = 'public' AND table_name = 'Users' AND column_name = 'WosResearcherID'")

    def run_file(self, name):
        with open(os.path.join(BACKEND, 'migrations', name), encoding='utf-8') as f:
            sql = f.read()
        self.assertEqual((sql.count('\nBEGIN;'), sql.count('\nCOMMIT;')), (1, 1))
        # Inside this test's transaction, so that it can be rolled back.
        self.cur.execute(re.sub(r'(?m)^(BEGIN|COMMIT);$', '', sql))

    def refused(self, uid, value):
        try:
            with transaction.atomic():
                self.store(uid, value)
            return False
        except DatabaseError:
            return True

    def test_forward_twice_and_rollback(self):
        views_before = self.query("SELECT viewname, md5(definition) FROM pg_views WHERE schemaname = 'public' ORDER BY 1")
        self.run_file('20261225_wos_researcher_id_rollback.sql')
        self.assertEqual(self.query(self.COLUMN), [])
        self.run_file('20261225_wos_researcher_id_rollback.sql')
        self.run_file('20261225_wos_researcher_id.sql')
        self.assertEqual(self.query(self.COLUMN), [('character varying', 20, 'YES')])
        self.assertIsNone(self.stored(ALI), 'no values are loaded')
        self.store(ALI, RID)
        self.run_file('20261225_wos_researcher_id.sql')
        self.assertEqual(self.stored(ALI), RID, 'a second run keeps the stored values')
        self.assertEqual(self.query("SELECT viewname, md5(definition) FROM pg_views WHERE schemaname = 'public' ORDER BY 1"),
                         views_before)
        self.assertEqual(self.query('SELECT DISTINCT table_name FROM information_schema.columns '
                                    "WHERE table_schema = 'public' AND column_name ILIKE '%%wosresearcherid%%'"), [('Users',)])

    def test_constraints(self):
        for value in ('f-6616-2012', 'ABCD-6616-2012', 'F-6616-201', 'F-6616-2012 ', 'F-6616-2012\n', '', LINK[:19]):
            with self.subTest(value):
                self.assertTrue(self.refused(ALI, value))
        self.assertFalse(self.refused(ALI, RID))
        self.assertTrue(self.refused(SAAD, RID), 'one member per tenant')
        self.assertFalse(self.refused(STRANGER, RID), 'another tenant may hold the same ID')
        self.assertFalse(self.refused(ALI, None) or self.refused(SAAD, None), 'empty for many members')


class EndpointTests(DatabaseCase):
    def user(self, perms=('manage_users',), tenant=TENANT):
        return SimpleNamespace(is_authenticated=True, is_active=True, tenant_id=tenant, user_id=ADMIN,
                               has_litrix_perm=lambda p: p in perms)

    def patch(self, uid, body, **user):
        request = RequestFactory().patch('/', data=json.dumps(body), content_type='application/json')
        request.user = self.user(**user)
        request._dont_enforce_csrf_checks = True
        return views.update_user(request, uid)

    def get(self, view, **kwargs):
        request = RequestFactory().get('/')
        request.user = self.user()
        return view(request, **kwargs)

    def audits(self):
        rows = self.query('SELECT "Metadata" FROM "AuditLog" WHERE "TenantID" = %s AND "Action" = \'user.update\' '
                          'ORDER BY "LogID"', TENANT)
        return [json.loads(r[0]) if isinstance(r[0], str) else r[0] for r in rows]

    def test_save_replace_and_clear(self):
        self.assertEqual(self.patch(ALI, {'wos_researcher_id': LINK + RID.lower(), 'first_name': 'Ali'}).status_code, 200)
        self.assertEqual(self.stored(ALI), RID)
        self.assertEqual(self.patch(ALI, {'wos_researcher_id': RID}).status_code, 200, 'saving the same value again')
        for empty in ('', '  ', None):
            self.store(ALI, RID)
            self.assertEqual(self.patch(ALI, {'wos_researcher_id': empty}).status_code, 200)
            self.assertIsNone(self.stored(ALI))
        self.assertEqual(self.audits(), [{'wos_researcher_id': RID, 'first_name': 'Ali'}, {'wos_researcher_id': RID}]
                         + [{'wos_researcher_id': None}] * 3)

    def test_other_edits_leave_it_alone(self):
        self.store(ALI, RID)
        self.assertEqual(self.patch(ALI, {'first_name': 'Ali'}).status_code, 200)
        self.assertEqual(self.stored(ALI), RID)

    def test_refused_edits_save_nothing(self):
        self.store(SAAD, RID)
        name = 'SELECT "FirstName" FROM "Users" WHERE "UserID" = %s'
        for body, status, message in (
                ({'wos_researcher_id': 'wrong', 'first_name': 'New'}, 400, 'Invalid Web of Science ResearcherID'),
                ({'wos_researcher_id': [RID], 'first_name': 'New'}, 400, 'Invalid Web of Science ResearcherID'),
                ({'wos_researcher_id': RID, 'first_name': 'New'}, 409, 'already belongs to another user')):
            with self.subTest(status):
                response = self.patch(ALI, body)
                self.assertEqual(response.status_code, status)
                self.assertIn(message, response.data['error'])
                self.assertEqual((self.stored(ALI), self.query(name, ALI)), (None, [('Test',)]))
        self.assertEqual(self.audits(), [])

    def test_permission_and_tenant(self):
        self.assertEqual(self.patch(ALI, {'wos_researcher_id': RID}, perms=()).status_code, 403)
        self.assertEqual(self.patch(STRANGER, {'wos_researcher_id': RID}).status_code, 404)
        self.assertEqual((self.stored(ALI), self.stored(STRANGER)), (None, None))
        # The same ID in another tenant is not a duplicate here.
        self.store(STRANGER, RID)
        self.assertEqual(self.patch(ALI, {'wos_researcher_id': RID}).status_code, 200)

    def test_members_cannot_set_their_own(self):
        self.assertNotIn('wos_researcher_id', views.UserSerializer().fields)

    def test_shown_in_the_list_and_both_profiles(self):
        self.store(ALI, RID)
        rows = {u['UserID']: u['WosResearcherID'] for u in self.get(views.list_users).data['users']}
        self.assertEqual((rows[ALI], rows[SAAD]), (RID, None))
        for uid, expected in ((ALI, RID), (SAAD, None)):
            profile = self.get(ResearcherViewSet.as_view({'get': 'profile'}), pk=str(uid)).data
            self.assertEqual(profile['identity']['wos_researcher_id'], expected)
            public = self.get(public_views.researcher_profile, litrix_id=f'Lit-{uid - 9000000}', tenant_slug=SLUG).data
            self.assertEqual(public['wos_researcher_id'], expected)


if __name__ == '__main__':
    unittest.main(verbosity=1)
