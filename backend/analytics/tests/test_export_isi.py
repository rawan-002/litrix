# Web of Science (ISI) papers in the admin and the public Excel export: the Summary
# count, the Departments column and the "Web of Science {year}" sheet agree with each
# other and with the number on the dashboard.
#
# Invented data. Every fixture row, and the views the local test database does not
# have, live in one transaction that is always rolled back. Connects only to
# ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_export_isi.py
import io
import json
import os
import re
import sys
import unittest
from types import SimpleNamespace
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

from analytics import exports, public_views, views  # noqa: E402
from analytics.tests import test_nonpaper_exclusion_view_migrations as base_views  # noqa: E402

TENANT, OTHER_TENANT, SLUG = 9913001, 9913002, 'export-isi-test'
DEPT_A, DEPT_B, DEPT_C = 9913010, 9913011, 9913012
NAMES = {DEPT_A: 'Dept A', DEPT_B: 'Dept B', DEPT_C: 'Dept C'}
ANN, BEN, CAL, EVE = 9913101, 9913102, 9913103, 9913104      # CAL has two current positions
JOURNAL, CONFERENCE = 9913301, 9913302
YEAR = 2025
# title: (year, venue type, journal, confirmed, excluded, citations, indexes or None, tenant, members)
PAPERS = {
    'Journal of two members': (YEAR, 'Journal', JOURNAL, True, None, 9, ['SCIE', 'SSCI'], TENANT, (ANN, BEN)),
    'Conference of two departments': (YEAR, 'Conference', CONFERENCE, True, None, 30, ['CPCI-S'], TENANT, (CAL, ANN)),
    'Book': (YEAR, 'Book', None, True, None, 2, ['BKCI-S'], TENANT, (BEN,)),
    'Nobody linked': (YEAR, 'Journal', None, True, None, 1, ['ESCI'], TENANT, (None,)),
    'No record': (YEAR, 'Journal', JOURNAL, True, None, 50, None, TENANT, (ANN,)),
    'Hidden index': (YEAR, 'Journal', None, True, None, 50, ['IC'], TENANT, (ANN,)),
    'Not checked': (YEAR, 'Journal', None, None, None, 50, ['SCIE'], TENANT, (ANN,)),
    'Another university': (YEAR, 'Journal', None, False, None, 50, ['SCIE'], TENANT, (ANN,)),
    'Excluded': (YEAR, 'Journal', None, True, 'EDITORIAL', 50, ['SCIE'], TENANT, (ANN,)),
    'Another year': (YEAR + 1, 'Journal', None, True, None, 50, ['SCIE'], TENANT, (ANN,)),
    'Another tenant': (YEAR, 'Journal', None, True, None, 50, ['SCIE'], OTHER_TENANT, (EVE, ANN)),
}
# Most cited first.
EXPECTED = ['Conference of two departments', 'Journal of two members', 'Book', 'Nobody linked']
ADMIN_HEADERS = ['Department', 'Title', 'Abstract', 'Al-Baha Researchers', 'All Authors (raw)', 'Journal or venue',
                 'Type', 'Quartile', 'Indexing', 'Citations', 'DOI', 'Publication Date', 'Web of Science (ISI)',
                 'Web of Science Record']
SUMMARY_ROW, SHEET = 'Web of Science (ISI) Papers', f'Web of Science {YEAR}'


class ExportIsiTests(unittest.TestCase):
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
        run = self.cur.execute
        for name in ('PAPER_CITATIONS', 'RESEARCHER_H_INDEX', 'RESEARCHER_STATS', 'DEPARTMENT_STATS',
                     'PUBLICATION_TRENDS', 'TOP_PAPERS', 'PAPER_DETAILS'):
            run(getattr(base_views, f'V_{name}_SQL'))
        for name in ('20261212_quartile_policy_views.sql', '20261224_wos_counts.sql',
                     '20261224b_paper_details_first_member.sql'):
            with open(os.path.join(BACKEND, 'migrations', name), encoding='utf-8') as f:
                run(re.sub(r'^(BEGIN|COMMIT);$', '', f.read(), flags=re.M))

        for tid, slug in ((TENANT, SLUG), (OTHER_TENANT, SLUG + '-b')):
            run('INSERT INTO "Tenant" ("TenantID","Name","Slug","Status") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        for dept, name in NAMES.items():
            run('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s)', [dept, name, TENANT])
        for uid, first, tenant, depts in ((ANN, 'Ann', TENANT, [DEPT_A]), (BEN, 'Ben', TENANT, [DEPT_A]),
                                          (CAL, 'Cal', TENANT, [DEPT_B, DEPT_C]), (EVE, 'Eve', OTHER_TENANT, [])):
            run('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType","IsActive",'
                "\"Litrix_ID\") OVERRIDING SYSTEM VALUE VALUES (%s,'اختبار',%s,'Example',%s,%s,'Researcher',TRUE,%s)",
                [uid, first, f'u{uid}@example.com', tenant, f'Lit-{uid}'])
            run('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,\'Professor\')', [uid])
            for dept in depts:
                run('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","StartDate") '
                    "VALUES (%s,%s,TRUE,'2020-01-01')", [uid, dept])
        for jid, name in ((JOURNAL, 'Export isi journal'), (CONFERENCE, 'Export isi meeting')):
            run('INSERT INTO "Journals" ("JournalID","JournalName") OVERRIDING SYSTEM VALUE VALUES (%s,%s)', [jid, name])
            run('INSERT INTO "JournalRankings" ("JournalID","RankingYear","Source","Quartile") VALUES '
                "(%s,%s,'SCImago','Q1')", [jid, YEAR])
        for pid, (title, (year, venue, journal, verified, excluded, cites, indexes, tenant, members)) in enumerate(
                PAPERS.items(), 9913201):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","JournalID",'
                '"AffiliationVerified","ExcludedReason","RawData_Log") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)',
                [pid, title, tenant, year, venue, journal, verified, excluded, json.dumps({'cited_by': {'value': cites}})])
            for order, uid in enumerate(members, 1):
                run('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,\'X\')',
                    [uid, pid, order])
            if indexes:
                run('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","IndexNames") VALUES (%s,%s,%s,%s)',
                    [tenant, pid, f'WOS:ISI{pid}', indexes])

    # -- requests --------------------------------------------------------------
    def request(self, head_of=None, **params):
        request = RequestFactory().get('/', {'years': str(YEAR), 'affiliation': 'albaha', **params})
        if head_of:
            self.cur.execute('UPDATE "Department" SET "HeadID" = CASE WHEN "DepartmentID" = %s THEN %s END '
                             'WHERE "TenantID" = %s', [head_of, BEN, TENANT])
        permission = 'view_dept_researchers' if head_of else 'view_all_researchers'
        request.user = SimpleNamespace(
            is_authenticated=True, user_id=BEN, tenant_id=TENANT, litrix_id=None,
            user_type='HoD' if head_of else 'Admin', has_litrix_perm=lambda code: code == permission)
        return request

    def book(self, response):
        self.assertEqual(response.status_code, 200)
        return {ws.title: [list(r) for r in ws.iter_rows(values_only=True)]
                for ws in load_workbook(io.BytesIO(response.content))}

    def admin(self, **params):
        return self.book(exports.export_excel(self.request(**params)))

    def public(self, **params):
        return self.book(public_views.export_excel(
            RequestFactory().get('/', {'years': str(YEAR), **params}), tenant_slug=SLUG))

    @staticmethod
    def column(rows, name):
        return [r[rows[0].index(name)] for r in rows[1:]]

    def departments(self, book):
        rows = book[f'Departments {YEAR}']
        self.assertEqual(rows[0][4:7], ['Total Papers', 'Web of Science (ISI)', 'Citations'])
        return {d: n for d, n in zip(self.column(rows, 'Department'), self.column(rows, 'Web of Science (ISI)'))
                if d in NAMES.values()}

    # -- tests -----------------------------------------------------------------
    def test_summary_departments_sheet_and_dashboard_agree(self):
        dashboard = views.overview(self.request()).data
        self.assertEqual(dashboard['totals']['isi_papers'], len(EXPECTED))
        for name, book in (('admin', self.admin()), ('public', self.public())):
            with self.subTest(name):
                summary = book[f'Summary {YEAR}']
                labels = [r[0] for r in summary]
                self.assertEqual(labels.index(SUMMARY_ROW), labels.index('Conference Papers') + 1)
                self.assertEqual(dict(summary)[SUMMARY_ROW], len(EXPECTED))
                self.assertEqual(self.column(book[SHEET], 'Title'), EXPECTED)
                self.assertEqual(self.departments(book), {'Dept A': 3, 'Dept B': 1, 'Dept C': 1})

    def test_the_sheet(self):
        for name, book, headers in (('admin', self.admin(), ADMIN_HEADERS),
                                    ('public', self.public(), [h for h in ADMIN_HEADERS if h != 'Abstract'])):
            with self.subTest(name):
                rows = book[SHEET]
                self.assertEqual(rows[0], headers)
                shown = {r[headers.index('Title')]: dict(zip(headers, r)) for r in rows[1:]}
                self.assertEqual(
                    [(p['Type'], p['Quartile'], p['Citations'], p['Web of Science (ISI)'], p['Journal or venue'])
                     for p in shown.values()],
                    # A quartile is a ranking of journals, not of a conference.
                    [('Conference', None, 30, 'CPCI', 'Export isi meeting'), ('Journal', 'Q1', 9, 'SCIE, SSCI', 'Export isi journal'),
                     ('Book', None, 2, 'BKCI', None), ('Journal', None, 1, 'ESCI', None)])
                self.assertEqual(shown['Journal of two members']['Al-Baha Researchers'], 'Ann Example, Ben Example')
                self.assertEqual(shown['Journal of two members']['Department'], 'Dept A')
                self.assertIn('WOS:ISI9913201', shown['Journal of two members']['Web of Science Record'])

    def test_sheets_that_are_asked_for(self):
        for name, export in (('admin', self.admin), ('public', self.public)):
            with self.subTest(name):
                self.assertEqual(list(export(sheets='wos')), [SHEET])
                self.assertNotIn(SHEET, export(sheets='summary,journals'))
                book, after = export(years=f'{YEAR},{YEAR + 1}'), f'Web of Science {YEAR + 1}'
                self.assertEqual(list(book)[-4:], [f'Conferences {YEAR}', f'Conferences {YEAR + 1}', SHEET, after])
                self.assertEqual(self.column(book[after], 'Title'), ['Another year'])

    def test_a_head_gets_the_own_department_only(self):
        for dept, expected in ((DEPT_A, EXPECTED[:3]), (DEPT_B, EXPECTED[:1])):
            with self.subTest(NAMES[dept]):
                book = self.admin(head_of=dept)
                self.assertEqual(self.column(book[SHEET], 'Title'), expected)
                self.assertEqual(set(self.column(book[SHEET], 'Department')), {NAMES[dept]})
                self.assertEqual(dict(book[f'Summary {YEAR}'])[SUMMARY_ROW], len(expected))
                self.assertEqual(self.departments(book), {NAMES[dept]: len(expected)})

    def test_my_papers_has_the_new_header_and_the_old_json_keys(self):
        rows = self.book(exports.export_my_papers(self.request()))['My Papers']
        self.assertEqual(rows[0][7:10], ['Publication Date', 'Web of Science (ISI)', 'Web of Science Record'])
        papers = json.loads(exports.export_my_papers(self.request(filetype='json')).content)
        self.assertEqual({p['title']: p['web_of_science'] for p in papers},
                         {'Journal of two members': 'SCIE, SSCI', 'Book': 'BKCI'})

    def test_an_admin_without_the_albaha_filter(self):
        # Like the other sheets then: every paper that is not excluded, still of the own tenant.
        book = self.admin(affiliation='all')
        titles = self.column(book[SHEET], 'Title')
        self.assertEqual(set(titles), {*EXPECTED, 'Not checked', 'Another university'})
        self.assertEqual(dict(book[f'Summary {YEAR}'])[SUMMARY_ROW], len(titles))


if __name__ == '__main__':
    unittest.main()
