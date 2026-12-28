"""The Web of Science import page through django.test.Client: the real URLs, middleware,
JWT authentication, multipart parser and upload handler together. The other tests of the
page (test_wos_import_page.py) call the views directly.

    cd backend
    python analytics/tests/test_wos_import_http.py

The apps, middleware, REST and JWT settings are taken from litrix_backend/settings.py by
reading its text. It is never imported: importing it loads .env. The database stays
::1:5433/litrix_mt_test (settings_local_test), in a transaction that is rolled back.
"""
import ast
import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [BACKEND, os.path.dirname(os.path.abspath(__file__))]
os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

from litrix_backend import settings_local_test  # noqa: E402


def production_settings(*names):
    with open(os.path.join(BACKEND, 'litrix_backend', 'settings.py'), encoding='utf-8') as f:
        tree = ast.parse(f.read())
    known = {'timedelta': timedelta, '_renderers': ['rest_framework.renderers.JSONRenderer']}
    return {node.targets[0].id: eval(compile(ast.Expression(node.value), 'settings.py', 'eval'), {}, known)
            for node in tree.body if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') in names}


NAMES = ('INSTALLED_APPS', 'MIDDLEWARE', 'REST_FRAMEWORK', 'SIMPLE_JWT', 'STATIC_URL')
SETTINGS = production_settings(*NAMES)
assert set(SETTINGS) == set(NAMES), SETTINGS.keys()
for name, value in SETTINGS.items():        # before django.setup(): REST reads them when views are imported
    setattr(settings_local_test, name, value)

import test_wos_import_page as page  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402
from django.test import Client  # noqa: E402
from rest_framework_simplejwt.tokens import AccessToken  # noqa: E402
from wos_xls import ALBAHA, export, record  # noqa: E402

URL = '/api/wos-import/'


class HttpTests(page.PageTest):
    def setUp(self):
        super().setUp()
        # Role 1 is the Admin role; the permission comes from the database, not from a fake user.
        self.run_sql('UPDATE "Users" SET "RoleID" = 1 WHERE "UserID" = %s', page.ADMIN)
        self.run_sql('UPDATE "Users" SET "RoleID" = 4 WHERE "UserID" = %s', page.SAMI)
        # Larger than the 2.5 MB at which Django would write a temporary file.
        others = (record(n, f'Paper {n} without a member', {'Berg, Ola': ALBAHA}, Abstract='x' * 8000) for n in range(200, 600))
        self.content = export(record(90, 'A ready invented paper', {page.SAMI_NAME: ALBAHA}, rids=page.SAMI_PROOF), *others)
        self.assertGreater(len(self.content), 2_621_440)

    def token(self, user_id):
        return {'HTTP_AUTHORIZATION': f'Bearer {AccessToken.for_user(get_user_model().objects.get(user_id=user_id))}'}

    def post(self, action, headers, **data):
        return Client(enforce_csrf_checks=True).post(
            f'{URL}{action}/', {'files': SimpleUploadedFile('export.xls', self.content), **data}, **headers)

    def test_preview_and_import(self):
        admin = self.token(page.ADMIN)
        with mock.patch('django.core.files.uploadedfile.tempfile.NamedTemporaryFile', side_effect=AssertionError('written to disk')):
            before = self.database()
            response = self.post('preview', admin)
            self.assertEqual(response.status_code, 200, response.content[:500])
            self.assertEqual(response.json()['counts'], {'stored': 0, 'ready': 1, 'review': 0, 'skipped': 400})
            self.assertEqual(self.database(), before)
            ready, = [i for i in response.json()['items'] if i['selectable']]
            response = self.post('import', admin, selection=json.dumps({ready['id']: ready['hash']}))
        self.assertEqual(response.status_code, 201, response.content[:500])
        self.assertEqual(response.json()['counts'], {'added': 1, 'review': 0, 'updated': 0})
        self.assertEqual(self.links(response.json()['papers'][0]['paperId']), {page.SAMI: 1})
        self.assertEqual(self.run_sql('SELECT "UserID" FROM "AuditLog" WHERE "Action" = %s AND "TenantID" = %s',
                                      'wos_import.completed', page.TENANT), [(page.ADMIN,)])
        history = Client().get(URL, **admin)
        self.assertEqual([h['files'] for h in history.json()['imports']], [['export.xls']])

    def test_without_a_valid_token_or_the_permission(self):
        for headers, status in (({}, 401), ({'HTTP_AUTHORIZATION': 'Bearer not.a.token'}, 401), (self.token(page.SAMI), 403)):
            for action in ('preview', 'export', 'import'):
                with self.subTest(status=status, action=action):
                    self.assertEqual(self.post(action, headers, selection='{"a": "b"}').status_code, status)


if __name__ == '__main__':
    unittest.main()
