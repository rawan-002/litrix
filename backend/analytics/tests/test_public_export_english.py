# Public (no-login) Excel export: English names and ranks, no email address,
# and no author lost or merged by the switch from FullName_Ar.
#
# Every fixture row lives inside one transaction that is always rolled back.
# Connects ONLY to ::1:5433/litrix_mt_test via settings_local_test.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_public_export_english.py
import io
import os
import re
import sys
import unittest
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from openpyxl import load_workbook  # noqa: E402
from rest_framework.throttling import SimpleRateThrottle  # noqa: E402

from analytics import public_views  # noqa: E402

TENANT = 9906001
SLUG = 'public-export-test'
DEPT, DEPT_2 = 9906010, 9906011
YEAR = 2026
# UserID: (FullName_Ar, FirstName, LastName, ScholarDisplayName, rank)
USERS = {
    9906101: ('محمد الغامدي', 'Mohammed', 'Alghamdi', 'M. A. Alghamdi', 'أستاذ'),
    9906102: ('سعد علي', 'Same', 'Name', None, 'AssociateProfessor'),
    9906103: (None, 'Same', 'Name', None, 'Lecturer'),               # no Arabic name: used to be dropped
    9906104: ('هاني حرب', 'هاني', 'حرب', None, 'Visiting Fellow'),     # no English name at all
}
JOURNAL_PAPER, CONFERENCE_PAPER = 9906201, 9906202
ALL_AUTHORS = 'Lit-9906104, M. A. Alghamdi, Same Name, Same Name'


class PublicExportTests(unittest.TestCase):
    def setUp(self):
        atomic = transaction.atomic()
        atomic.__enter__()

        def undo():
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
        self.addCleanup(undo)

        with connection.cursor() as cur:
            cur.execute('INSERT INTO "Tenant" ("TenantID","Name","Slug") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
                        [TENANT, 'Public export test', SLUG])
            for dept in (DEPT, DEPT_2):
                cur.execute('INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") '
                            'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)', [dept, TENANT, f'Dept {dept}'])
            for uid, (ar, first, last, scholar, rank) in USERS.items():
                cur.execute('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","ScholarDisplayName",'
                            '"Email","TenantID","UserType","IsActive","Litrix_ID") OVERRIDING SYSTEM VALUE '
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,'Researcher',TRUE,%s)",
                            [uid, ar, first, last, scholar, f'private{uid}@example.com', TENANT, f'Lit-{uid}'])
                cur.execute('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,%s)', [uid, rank])
                cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                            "VALUES (%s,%s,'2020-01-01',TRUE)", [uid, DEPT])
            # A second current position must not list the person twice.
            cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                        "VALUES (9906101,%s,'2021-01-01',TRUE)", [DEPT_2])
            for pid, venue in ((JOURNAL_PAPER, 'Journal'), (CONFERENCE_PAPER, 'Conference')):
                cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType",'
                            '"AffiliationVerified") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,TRUE)',
                            [pid, f'Paper {pid}', TENANT, YEAR, venue])
                for uid in USERS:
                    cur.execute('INSERT INTO "Authors" ("UserID","PaperID") VALUES (%s,%s)', [uid, pid])

    def workbook(self):
        request = RequestFactory().get('/', {'years': str(YEAR), 'sheets': 'researchers,journals,conferences'})
        with mock.patch.object(SimpleRateThrottle, 'allow_request', return_value=True), \
                mock.patch.object(SimpleRateThrottle, 'get_rate', return_value=None):
            resp = public_views.export_excel(request, tenant_slug=SLUG)
        self.assertEqual(resp.status_code, 200)
        return load_workbook(io.BytesIO(resp.content))

    def test_researchers_sheet(self):
        rows = list(self.workbook()['Researchers'].values)
        self.assertEqual(rows[0][0], 'Researcher')
        self.assertEqual({(r[0], r[2]) for r in rows[1:]}, {
            ('M. A. Alghamdi', 'Professor'), ('Same Name', 'Associate Professor'),
            ('Same Name', 'Lecturer'), ('Lit-9906104', 'Visiting Fellow')})

    def test_every_author_is_listed_once_on_each_paper(self):
        wb = self.workbook()
        for sheet in (f'Journals {YEAR}', f'Conferences {YEAR}'):
            rows = list(wb[sheet].values)
            self.assertEqual(len(rows), 2, sheet)
            self.assertEqual(rows[1][2], ALL_AUTHORS, sheet)

    def test_no_arabic_and_no_email_anywhere(self):
        text = ' '.join(str(v) for ws in self.workbook() for row in ws.values for v in row if v is not None)
        self.assertIsNone(re.search('[\u0600-\u06ff]', text))
        self.assertNotIn('@', text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
