# Publication dates, the Web of Science badge, printed addresses and the month filter,
# through the real views. The important one: no public endpoint, and no endpoint without
# the review_affiliation permission, may return a printed address.
#
# Every fixture row lives inside one transaction that is always rolled back.
# Connects ONLY to ::1:5433/litrix_mt_test via settings_local_test.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_wos_enrichment_endpoints.py
import inspect
import io
import json
import os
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

from litrix_backend.settings_local_test import PassthroughAuthentication  # noqa: E402
from analytics import (  # noqa: E402
    affiliation_review_views, campaign_views, exports, my_reports_views, public_views, researcher_views, views,
)

TENANT, OTHER_TENANT = 9909001, 9909002
SLUG = 'wos-endpoint-test'
DEPT, ALI, STRANGER = 9909010, 9909101, 9909102
SECRET = 'Secret Printed Address 77, Al Baha'
PRINTED = 'Zprinted, Name A.'
URL = 'https://www.webofscience.com/wos/woscc/full-record/WOS:ENDPOINT1'
P_DAY, P_MONTH, P_YEAR, P_NONE, P_MISMATCH, P_OLD, P_OTHER = range(9909201, 9909208)
YEAR = 2025


class FakeUser:
    is_authenticated = is_active = True
    user_type, litrix_id = 'Admin', None

    def __init__(self, tenant_id, *permissions, user_id=ALI):
        self.tenant_id, self.permissions, self.user_id, self.pk = tenant_id, permissions, user_id, user_id

    def has_litrix_perm(self, code):
        return code in self.permissions


REVIEWER = FakeUser(TENANT, 'review_affiliation', 'view_all_researchers', 'view_dept_researchers', 'manage_campaigns')
RESEARCHER = FakeUser(TENANT)


class EndpointTests(unittest.TestCase):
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
        cursor = connection.cursor()
        self.addCleanup(cursor.close)
        self.run_sql = run = cursor.execute
        self.one = lambda: cursor.fetchone()[0]
        for tid, slug in ((TENANT, SLUG), (OTHER_TENANT, SLUG + '-b')):
            run('INSERT INTO "Tenant" ("TenantID","Name","Slug") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)', [tid, slug, slug])
        run('INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") OVERRIDING SYSTEM VALUE '
            "VALUES (%s,%s,'Computer Science')", [DEPT, TENANT])
        for uid, tenant in ((ALI, TENANT), (STRANGER, OTHER_TENANT)):
            run('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType","IsActive",'
                "\"Litrix_ID\") OVERRIDING SYSTEM VALUE VALUES (%s,'علي','Ali','Alharbi',%s,%s,'Researcher',TRUE,%s)",
                [uid, f'p{uid}@example.com', tenant, f'Lit-{uid}'])
            run('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,\'Professor\')', [uid])
        run('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
            "VALUES (%s,%s,'2020-01-01',TRUE)", [ALI, DEPT])
        for pid, year, value, precision, verified, tenant, uid in (
                (P_DAY, YEAR, '2025-12-08', 'day', True, TENANT, ALI),
                (P_MONTH, YEAR, '2025-03-01', 'month', True, TENANT, ALI),
                (P_YEAR, YEAR, '2025-01-01', 'year', True, TENANT, ALI),
                (P_NONE, YEAR, None, None, None, TENANT, ALI),
                (P_MISMATCH, YEAR, '2024-06-05', 'day', True, TENANT, ALI),
                (P_OLD, 2023, None, None, True, TENANT, ALI),
                (P_OTHER, YEAR, '2025-12-08', 'day', None, OTHER_TENANT, STRANGER)):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","AffiliationVerified",'
                '"PubDate","PubDatePrecision","PubDateSource") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,'Journal',%s,%s,%s,CASE WHEN %s::text IS NOT NULL THEN 'wos' END)",
                [pid, f'Zebrafish endpoint paper {pid}', tenant, year, verified, value, precision, precision])
            run('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,1,%s)',
                [uid, pid, 'A Alharbi'])
        members = json.dumps([{'user_id': ALI, 'printed_name': PRINTED, 'addresses': [SECRET]},
                              {'user_id': STRANGER, 'printed_name': 'Not linked', 'addresses': ['Elsewhere']}])
        for pid, tenant, ut in ((P_DAY, TENANT, 'WOS:ENDPOINT1'), (P_NONE, TENANT, 'WOS:ENDPOINT2'),
                                (P_OTHER, OTHER_TENANT, 'WOS:ENDPOINT3')):
            run('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","IndexNames","DocumentType","MemberAddresses",'
                "\"ExportDate\") VALUES (%s,%s,%s,'{SCIE,CPCI-S,IC}','Article',%s::jsonb,'2026-12-23')",
                [tenant, pid, ut, members])

    def get(self, view, user=None, params=None, **kwargs):
        request = RequestFactory().get('/', params or {})
        if user:
            request.user = user
        return view(request, **kwargs)

    def assert_private(self, content):
        text = content if isinstance(content, str) else json.dumps(content, default=str, ensure_ascii=False)
        for secret in (SECRET, PRINTED, 'printed_name', 'MemberAddresses', 'wosEvidence'):
            self.assertNotIn(secret, text)

    @staticmethod
    def sheets(response):
        book = load_workbook(io.BytesIO(response.content))
        return {ws.title: [list(r) for r in ws.iter_rows(values_only=True)] for ws in book}

    # -- public --------------------------------------------------------------

    def test_public_endpoints_never_return_printed_addresses(self):
        kwargs = {'tenant_slug': SLUG, 'litrix_id': f'Lit-{ALI}', 'paper_id': P_DAY}
        names = ['overview', 'departments_list', 'researchers_list', 'researcher_profile', 'papers_list', 'paper_detail',
                 'kpis', 'trends']
        # A new public view must be added here.
        found = [n for n, f in inspect.getmembers(public_views, callable)
                 if hasattr(f, 'cls') and getattr(f, '__module__', '') == public_views.__name__]
        self.assertEqual(sorted(found), sorted(names + ['export_excel']))
        for name in names:
            view = getattr(public_views, name)
            accepted = inspect.signature(inspect.unwrap(view)).parameters
            if not {'request', 'tenant_slug'} <= set(accepted):
                accepted = {'tenant_slug': 0, **({'litrix_id': 0} if name == 'researcher_profile' else {}),
                            **({'paper_id': 0} if name == 'paper_detail' else {})}
            with self.subTest(name):
                resp = self.get(view, params={'years': str(YEAR)}, **{k: v for k, v in kwargs.items() if k in accepted})
                self.assertEqual(resp.status_code, 200)
                self.assert_private(resp.data)
        resp = self.get(public_views.export_excel, params={'years': str(YEAR)}, tenant_slug=SLUG)
        self.assert_private(json.dumps(self.sheets(resp), default=str, ensure_ascii=False))

    def test_public_date_and_badge(self):
        wos = {'indexes': ['SCIE', 'CPCI'], 'url': URL}
        detail = self.get(public_views.paper_detail, tenant_slug=SLUG, paper_id=P_DAY).data
        self.assertEqual((detail['pub_date_display'], detail['wos'], detail['pub_year']), ('8 Dec 2025', wos, YEAR))
        profile = self.get(public_views.researcher_profile, tenant_slug=SLUG, litrix_id=f'Lit-{ALI}').data
        shown = {p['paper_id']: (p['pub_date_display'], p['wos']) for p in profile['papers']}
        self.assertEqual({k: v for k, v in shown.items() if k != P_NONE}, {
            P_DAY: ('8 Dec 2025', wos), P_MONTH: ('Mar 2025', None), P_YEAR: ('2025', None),
            P_MISMATCH: ('2025', None), P_OLD: ('2023', None)})
        rows = self.sheets(self.get(public_views.export_excel, params={'years': str(YEAR), 'sheets': 'journals'},
                                    tenant_slug=SLUG))
        journals = next(v for k, v in rows.items() if 'ournal' in k)
        self.assertEqual(journals[0][-3:], ['Publication Date', 'Web of Science (ISI)', 'Web of Science Record'])
        by_title = {r[1]: r[-3:] for r in journals[1:]}
        self.assertEqual(by_title[f'Zebrafish endpoint paper {P_DAY}'], ['8 Dec 2025', 'SCIE, CPCI', URL])
        self.assertEqual(by_title[f'Zebrafish endpoint paper {P_MONTH}'], ['Mar 2025', None, None])

    # -- signed in -----------------------------------------------------------

    def test_signed_in_paper_endpoints(self):
        profile = researcher_views.ResearcherViewSet.as_view({'get': 'profile'})
        papers = researcher_views.ResearcherViewSet.as_view({'get': 'papers'})
        top = views.TopPaperViewSet.as_view({'get': 'list'})
        for name, resp in (
                ('detail', self.get(views.paper_detail, REVIEWER, paper_id=P_DAY)),
                ('search', self.get(views.universal_search, REVIEWER, {'q': 'zebrafish'})),
                ('overview', self.get(views.overview, REVIEWER, {'years': str(YEAR)})),
                ('yearly', self.get(views.yearly_breakdown, REVIEWER, {'year': str(YEAR)})),
                ('classified', self.get(views.classified_papers, REVIEWER, {'years': str(YEAR)})),
                ('top', self.get(top, REVIEWER)),
                ('profile', self.get(profile, REVIEWER, pk=str(ALI))),
                ('papers', self.get(papers, REVIEWER, pk=str(ALI)))):
            with self.subTest(name):
                self.assertEqual(resp.status_code, 200)
                self.assert_private(resp.data)
                text = json.dumps(resp.data, default=str)
                self.assertIn('8 Dec 2025', text)
                self.assertIn(URL, text)

    def test_excel_exports(self):
        for name, view in (('excel', exports.export_excel), ('mine', exports.export_my_papers)):
            with self.subTest(name):
                sheets = self.sheets(self.get(view, REVIEWER, {'years': str(YEAR)}))
                self.assert_private(json.dumps(sheets, default=str, ensure_ascii=False))
                rows = next(v for v in sheets.values() if v[0][-1] == 'Web of Science Record')
                self.assertEqual(rows[0][-4], 'DOI')
                cells = {tuple(r[-3:]) for r in rows[1:]}
                self.assertIn(('8 Dec 2025', 'SCIE, CPCI', URL), cells)
                self.assertIn(('Mar 2025', None, None), cells)
                self.assertTrue(all(len(r) == len(rows[0]) for r in rows))
        for kind in ('csv', 'json'):
            text = self.get(exports.export_my_papers, REVIEWER, {'years': str(YEAR), 'filetype': kind}).content.decode('utf-8-sig')
            self.assertIn('8 Dec 2025', text)
            self.assert_private(text)

    # -- affiliation evidence ------------------------------------------------

    def test_evidence_is_for_reviewers_of_the_same_tenant(self):
        view = affiliation_review_views.wos_evidence
        evidence = self.get(view, REVIEWER, paper_id=P_DAY).data['evidence']
        self.assertEqual((evidence['wosId'], evidence['url']), ('WOS:ENDPOINT1', URL))
        self.assertEqual(evidence['members'], [
            {'userId': ALI, 'member': 'Ali Alharbi', 'printedName': PRINTED, 'addresses': [SECRET]}])
        self.assertIsNone(self.get(view, REVIEWER, paper_id=P_MONTH).data['evidence'])
        self.assertIsNone(self.get(view, REVIEWER, paper_id=P_OTHER).data['evidence'])
        refused = self.get(view, RESEARCHER, paper_id=P_DAY)
        self.assertEqual(refused.status_code, 403)
        self.assert_private(refused.data)
        with mock.patch.object(PassthroughAuthentication, 'authenticate_header', create=True, return_value=None):
            self.assertEqual(self.get(view, paper_id=P_DAY).status_code, 403)

    def test_evidence_in_the_review_queue(self):
        papers = self.get(affiliation_review_views.null_affiliation_papers, REVIEWER).data['papers']
        self.assertEqual([p['paperId'] for p in papers], [P_NONE])
        self.assertEqual(papers[0]['pubDateDisplay'], '2025')
        self.assertEqual(papers[0]['wosEvidence']['members'][0]['addresses'], [SECRET])
        self.assertEqual(self.get(affiliation_review_views.null_affiliation_papers, RESEARCHER).status_code, 403)

    def test_evidence_does_not_change_the_verdict(self):
        self.run_sql('SELECT "AffiliationVerified" FROM "ResearchPaper" WHERE "PaperID"=%s', [P_NONE])
        self.get(affiliation_review_views.wos_evidence, REVIEWER, paper_id=P_NONE)
        with connection.cursor() as cur:
            cur.execute('SELECT "AffiliationVerified" FROM "ResearchPaper" WHERE "PaperID"=%s', [P_NONE])
            self.assertIsNone(cur.fetchone()[0])

    # -- month filter --------------------------------------------------------

    def search(self, **params):
        resp = self.get(views.universal_search, REVIEWER, {'q': 'zebrafish', **params})
        self.assertEqual(resp.status_code, 200, resp.data)
        return {p['paper_id'] for p in resp.data['papers']}, resp.data.get('month_unknown_count')

    def test_month_filter(self):
        only_year = {P_YEAR, P_NONE, P_MISMATCH}
        for name, params, expected in (
                ('no filter', {}, (only_year | {P_DAY, P_MONTH, P_OLD}, None)),
                ('empty values', {'from': '', 'to': ''}, (only_year | {P_DAY, P_MONTH, P_OLD}, None)),
                ('part of the year', {'from': '2025-02', 'to': '2025-06'}, ({P_MONTH}, 3)),
                ('one month', {'from': '2025-12', 'to': '2025-12'}, ({P_DAY}, 3)),
                ('whole year', {'from': '2025-01', 'to': '2025-12'}, (only_year | {P_DAY, P_MONTH}, 0)),
                ('from only', {'from': '2025-04'}, ({P_DAY}, 3)),
                ('to only', {'to': '2025-03'}, ({P_MONTH, P_OLD}, 3)),
                ('both years partly', {'from': '2023-05', 'to': '2025-06'}, ({P_MONTH}, 4)),
                ('another year', {'from': '2024-01', 'to': '2024-12'}, (set(), 0))):
            with self.subTest(name):
                self.assertEqual(self.search(**params), expected)

    def test_month_filter_rejects_bad_input(self):
        for params in ({'from': '2025'}, {'from': '2025-13'}, {'to': "2025-01' OR 1=1"}, {'from': '2025-06', 'to': '2025-05'}):
            with self.subTest(params):
                self.assertEqual(self.get(views.universal_search, REVIEWER, {'q': 'zebrafish', **params}).status_code, 400)

    def test_search_without_months_is_unchanged(self):
        plain = self.get(views.universal_search, REVIEWER, {'q': 'zebrafish'}).data
        self.assertEqual(set(plain), {'profiles', 'papers', 'papers_has_more', 'has_full_access', 'counts'})

    # -- reports -------------------------------------------------------------

    def test_kpis_ignore_dates_and_records(self):
        before = [public_views._compute_kpis(TENANT, y) for y in (2023, 2024, YEAR)]
        self.run_sql('DELETE FROM "PaperWosRecord" WHERE "TenantID"=%s', [TENANT])
        self.run_sql('UPDATE "ResearchPaper" SET "PubDate"=NULL,"PubDatePrecision"=NULL,"PubDateSource"=NULL '
                     'WHERE "TenantID"=%s', [TENANT])
        self.assertEqual([public_views._compute_kpis(TENANT, y) for y in (2023, 2024, YEAR)], before)

    def test_report_campaigns(self):
        self.run_sql('INSERT INTO "ReportCampaign" ("TenantID","Title","TargetYears","OpensAt","ClosesAt","Status") VALUES '
                     "(%s,'C',%s,now() - interval '1 day',now() + interval '1 day','active') RETURNING \"CampaignID\"",
                     [TENANT, [YEAR]])
        campaign = self.one()
        self.run_sql('INSERT INTO "ReportSubmission" ("CampaignID","UserID") VALUES (%s,%s) RETURNING "SubmissionID"',
                     [campaign, ALI])
        submission = self.one()
        for pid, decision in ((P_DAY, 'confirmed'), (P_MONTH, 'not_mine')):
            self.run_sql('INSERT INTO "ReportPaperDecision" ("SubmissionID","PaperID","Decision") VALUES (%s,%s,%s)',
                         [submission, pid, decision])
        for name, resp in (
                ('admin', self.get(campaign_views.campaign_submission_detail, REVIEWER, campaign_id=campaign,
                                   submission_id=submission)),
                ('member', self.get(my_reports_views.submission_detail, RESEARCHER, submission_id=submission))):
            with self.subTest(name):
                self.assertEqual(resp.status_code, 200, resp.data)
                self.assert_private(resp.data)
                shown = {p['paper_id']: (p['pub_date_display'], p['wos']) for p in resp.data['papers']}
                self.assertEqual(shown[P_DAY], ('8 Dec 2025', {'indexes': ['SCIE', 'CPCI'], 'url': URL}))
                self.assertEqual(shown[P_MONTH], ('Mar 2025', None))
        sheets = self.sheets(self.get(campaign_views.campaign_export, REVIEWER, campaign_id=campaign))
        self.assert_private(json.dumps(sheets, default=str, ensure_ascii=False))
        self.assertEqual([r[-3:] for r in sheets['Confirmed Papers'][1:]], [['8 Dec 2025', 'SCIE, CPCI', URL]])
        self.assertEqual([r[-3:] for r in sheets['Not Mine'][1:]], [['Mar 2025', None, None]])


if __name__ == '__main__':
    unittest.main(verbosity=1)
