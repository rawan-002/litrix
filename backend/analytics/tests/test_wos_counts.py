# The "Web of Science" counts (the API still calls them isi_papers) come from
# PaperWosRecord, through paper_in_wos(). Every place that returns the count is
# checked on the same fixture, and nothing else may change when records appear.
#
# Every fixture row and every view change lives inside one transaction that is
# always rolled back. Connects ONLY to ::1:5433/litrix_mt_test via
# settings_local_test. Needs migrations/20261224_wos_counts.sql applied there.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_wos_counts.py
import copy
import os
import re
import sys
import unittest

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402

from analytics import ai_tools, public_views, researcher_views, views  # noqa: E402
from analytics.stats import _dept_cards_windowed  # noqa: E402
from wos_export import _BADGE_NAMES, badge_names  # noqa: E402

TENANT, OTHER_TENANT = 9908001, 9908002
DEPT_A, DEPT_B = 9908010, 9908011
ALI, BOB, CARA = 9908101, 9908102, 9908103
JOURNAL = 9908301
(TWO_INDEXES, ESCI_2024, HIDDEN_INDEX, UNDECIDED, EXCLUDED, OTHER_TENANT_RECORD, OLD_ISI, NOT_OURS,
 TWO_DEPTS) = range(9908201, 9908210)
RECORDS = ((TWO_INDEXES, TENANT, '{SCIE,CPCI-S}'), (ESCI_2024, TENANT, '{ESCI}'), (HIDDEN_INDEX, TENANT, '{IC,CCR-EXPANDED}'),
           (UNDECIDED, TENANT, '{SCIE}'), (EXCLUDED, TENANT, '{SCIE}'), (OTHER_TENANT_RECORD, OTHER_TENANT, '{SCIE}'),
           (NOT_OURS, TENANT, '{SCIE}'), (TWO_DEPTS, TENANT, '{SSCI}'))
NONE = {'SCIE': 0, 'SSCI': 0, 'AHCI': 0, 'ESCI': 0, 'CPCI': 0, 'BKCI': 0}
WOS_FIELDS = {'isi_papers', 'total_isi_papers', 'wos_breakdown', 'web_of_science_papers', 'wos'}


class FakeUser:
    is_authenticated = is_active = True
    user_type, litrix_id = 'Admin', None

    def __init__(self, *permissions, user_id=ALI):
        self.tenant_id, self.permissions, self.user_id, self.pk = TENANT, permissions, user_id, user_id

    def has_litrix_perm(self, code):
        return code in self.permissions


ADMIN = FakeUser('view_all_researchers', 'view_dept_researchers')
HOD_A = FakeUser('view_dept_researchers')


def without_wos(value):
    """A copy without the fields that are supposed to change."""
    if isinstance(value, dict):
        return {k: without_wos(v) for k, v in value.items() if k not in WOS_FIELDS}
    return [without_wos(v) for v in value] if isinstance(value, (list, tuple)) else value


class WosCountTests(unittest.TestCase):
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
        run = self.cur.execute
        for tid in (TENANT, OTHER_TENANT):
            run('INSERT INTO "Tenant" ("TenantID","Name","Slug") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
                [tid, f'wos-count-{tid}', f'wos-count-{tid}'])
        for did, name in ((DEPT_A, 'Computer Science'), (DEPT_B, 'Information Systems')):
            run('INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s)', [did, TENANT, name])
        for uid, dept in ((ALI, DEPT_A), (BOB, DEPT_A), (CARA, DEPT_B)):
            run('INSERT INTO "Users" ("UserID","FullName_Ar","FirstName","LastName","Email","TenantID","UserType","IsActive",'
                "\"Litrix_ID\") OVERRIDING SYSTEM VALUE VALUES (%s,'اختبار','Test','Person',%s,%s,'Researcher',TRUE,%s)",
                [uid, f'c{uid}@example.com', TENANT, f'Lit-{uid}'])
            run('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,\'Professor\')', [uid])
            run('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                "VALUES (%s,%s,'2020-01-01',TRUE)", [uid, dept])
        run('INSERT INTO "Journals" ("JournalID","JournalName") OVERRIDING SYSTEM VALUE VALUES (%s,\'wos count journal\')',
            [JOURNAL])
        run('INSERT INTO "JournalRankings" ("JournalID","RankingYear","Source","Quartile") VALUES '
            "(%s,2025,'SCImago','Q1'),(%s,2024,'SCImago','Q2')", [JOURNAL, JOURNAL])
        for pid, year, journal, verified, excluded, indexing, authors in (
                (TWO_INDEXES, 2025, JOURNAL, True, None, None, (ALI, BOB)),
                (ESCI_2024, 2024, JOURNAL, True, None, None, (CARA,)),
                (HIDDEN_INDEX, 2025, None, True, None, None, (ALI,)),
                (UNDECIDED, 2025, None, None, None, None, (ALI,)),
                (EXCLUDED, 2025, None, True, 'EDITORIAL', None, (ALI,)),
                (OTHER_TENANT_RECORD, 2025, None, True, None, 'Scopus', (ALI,)),
                (OLD_ISI, 2025, None, True, None, 'ISI', (ALI,)),
                (NOT_OURS, 2025, None, False, None, None, (ALI,)),
                (TWO_DEPTS, 2025, None, True, None, None, (ALI, CARA))):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","JournalID",'
                '"AffiliationVerified","ExcludedReason","Indexing") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,'Journal',%s,%s,%s,%s)",
                [pid, f'Wos count paper {pid}', TENANT, year, journal, verified, excluded, indexing])
            for order, uid in enumerate(authors, 1):
                run('INSERT INTO "Authors" ("UserID","PaperID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,\'T\')',
                    [uid, pid, order])

    def add_records(self):
        for pid, tenant, codes in RECORDS:
            self.cur.execute('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","IndexNames") VALUES (%s,%s,%s,%s)',
                             [tenant, pid, f'WOS:COUNT{pid}', codes])

    def get(self, view, user, params=None, **kwargs):
        request = RequestFactory().get('/', {'affiliation': 'albaha', **(params or {})})
        request.user = user
        resp = view(request, **kwargs)
        self.assertEqual(resp.status_code, 200)
        return copy.deepcopy(resp.data)

    def overview(self, user=ADMIN, **params):
        data = self.get(views.overview, user, params)
        return data['totals'], {d['department_id']: d for d in data['departments']}

    def rows(self, sql, params=None):
        self.cur.execute(sql, params)
        names = [c[0] for c in self.cur.description]
        return [dict(zip(names, r)) for r in self.cur.fetchall()]

    # -- the definition ------------------------------------------------------

    def test_the_function_counts_exactly_the_displayed_indexes(self):
        for code in [c for c, _ in _BADGE_NAMES] + ['IC', 'CCR-EXPANDED']:
            with self.subTest(code):
                self.cur.execute('DELETE FROM "PaperWosRecord" WHERE "PaperID" = %s', [TWO_INDEXES])
                self.cur.execute('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","IndexNames") '
                                 "VALUES (%s,%s,'WOS:COUNTX',%s)", [TENANT, TWO_INDEXES, [code]])
                self.cur.execute('SELECT paper_in_wos(%s,%s), paper_in_wos(%s,%s), paper_in_wos(%s,NULL)',
                                 [TWO_INDEXES, TENANT, TWO_INDEXES, OTHER_TENANT, TWO_INDEXES])
                self.assertEqual(self.cur.fetchone(), (bool(badge_names([code])), False, False))

    # -- the counts ----------------------------------------------------------

    def test_overview_college_total_and_departments(self):
        self.add_records()
        totals, depts = self.overview()
        # Counted: TWO_INDEXES (two indexes, two authors), ESCI_2024 and TWO_DEPTS, once each.
        self.assertEqual(totals['isi_papers'], 3)
        self.assertEqual(totals['wos_breakdown'], {**NONE, 'SCIE': 1, 'CPCI': 1, 'ESCI': 1, 'SSCI': 1})
        self.assertEqual({d: v['total_isi_papers'] for d, v in depts.items()}, {DEPT_A: 2, DEPT_B: 2})
        self.assertEqual(depts[DEPT_A]['wos_breakdown'], {**NONE, 'SCIE': 1, 'CPCI': 1, 'SSCI': 1})
        self.assertEqual(depts[DEPT_B]['wos_breakdown'], {**NONE, 'ESCI': 1, 'SSCI': 1})
        self.assertNotIn('wos_paper_ids', depts[DEPT_A])

    def test_overview_follows_the_year_window(self):
        self.add_records()
        totals, depts = self.overview(year='2024')
        self.assertEqual((totals['isi_papers'], totals['wos_breakdown']), (1, {**NONE, 'ESCI': 1}))
        self.assertEqual({d: v['total_isi_papers'] for d, v in depts.items()}, {DEPT_A: 0, DEPT_B: 1})
        totals, _ = self.overview(year='2019')
        self.assertEqual((totals['isi_papers'], totals['wos_breakdown']), (0, NONE))

    def test_overview_follows_the_hod_scope(self):
        self.add_records()
        totals, depts = self.overview(HOD_A)
        self.assertEqual((totals['isi_papers'], list(depts)), (2, [DEPT_A]))
        self.assertEqual(totals['wos_breakdown'], {**NONE, 'SCIE': 1, 'CPCI': 1, 'SSCI': 1})
        self.assertEqual(depts[DEPT_A]['total_isi_papers'], 2)

    def test_department_of_this_tenant_with_a_paper_of_another_tenant(self):
        # The department table counts it like its other totals do; it must not fail.
        self.add_records()
        self.cur.execute('UPDATE "ResearchPaper" SET "TenantID" = %s WHERE "PaperID" = %s', [OTHER_TENANT, OTHER_TENANT_RECORD])
        totals, depts = self.overview()
        self.assertEqual((totals['isi_papers'], depts[DEPT_A]['total_isi_papers']), (3, 3))

    def test_department_cards_ai_tool_and_researcher_profile(self):
        self.add_records()
        cards = _dept_cards_windowed(list(range(2011, 2027)), True)
        self.assertEqual((cards[DEPT_A]['total_isi_papers'], cards[DEPT_B]['total_isi_papers']), (2, 2))
        self.assertEqual(ai_tools.get_overview_stats(tenant_id=TENANT)['web_of_science_papers'], 3)
        self.assertEqual(ai_tools.get_overview_stats(tenant_id=TENANT, department_id=DEPT_A)['web_of_science_papers'], 2)
        # The profile follows the Al-Baha filter: UNDECIDED and NOT_OURS count for an Admin without it.
        profile = researcher_views.ResearcherViewSet.as_view({'get': 'profile'})
        self.assertEqual(self.get(profile, ADMIN, pk=str(ALI))['stats']['isi_papers'], 2)
        self.assertEqual(self.get(profile, ADMIN, {'affiliation': 'all'}, pk=str(ALI))['stats']['isi_papers'], 4)

    def test_views(self):
        self.add_records()
        depts = self.rows('SELECT department_id, total_isi_papers FROM v_department_stats WHERE department_id = ANY(%s) '
                          'ORDER BY 1', [[DEPT_A, DEPT_B]])
        self.assertEqual([r['total_isi_papers'] for r in depts], [2, 2])
        people = self.rows('SELECT user_id, isi_papers FROM v_researcher_stats WHERE user_id = ANY(%s) ORDER BY 1',
                           [[ALI, BOB, CARA]])
        self.assertEqual([r['isi_papers'] for r in people], [4, 1, 2])

    # -- nothing else changes ------------------------------------------------

    def snapshot(self):
        tiers = self.get(views.classified_papers, ADMIN)
        return {
            'overview': self.get(views.overview, ADMIN),
            'hod': self.get(views.overview, HOD_A),
            'cards': _dept_cards_windowed([2024, 2025], True),
            'tiers': {p['paper_id']: p['tier'] for p in tiers['papers']},
            'kpis': [public_views._compute_kpis(TENANT, y, d) for y in (2024, 2025) for d in (None, DEPT_A, DEPT_B)],
            'ai': [ai_tools.get_overview_stats(tenant_id=TENANT), ai_tools.get_department_stats(tenant_id=TENANT)],
            'views': [self.rows(f'SELECT * FROM {v} ORDER BY 1') for v in ('v_department_stats', 'v_researcher_stats')],
        }

    def test_records_change_only_the_wos_fields(self):
        before = self.snapshot()
        self.assertEqual(before['overview']['totals']['isi_papers'], 0)  # OLD_ISI alone is not counted
        self.add_records()
        after = self.snapshot()
        self.assertNotEqual(before, after)
        self.assertEqual(without_wos(before), without_wos(after))
        totals = after['overview']['totals']
        self.assertEqual((totals['q1_papers'], totals['q2_papers'], totals['scopus_papers']), (1, 1, 3))
        self.assertEqual(after['tiers'][TWO_DEPTS], 'Other')  # not moved to another bucket

    def test_migration_changes_only_the_isi_columns(self):
        self.add_records()
        names = ('v_department_stats', 'v_researcher_stats')

        def apply(filename):
            with open(os.path.join(BACKEND, 'migrations', filename), encoding='utf-8') as f:
                connection.connection.cursor().execute(re.sub(r'^(BEGIN|COMMIT);$', '', f.read(), flags=re.M))

        def state():
            columns = self.rows('SELECT table_name, ordinal_position, column_name, udt_name FROM information_schema.columns '
                                'WHERE table_name = ANY(%s) ORDER BY 1, 2', [list(names)])
            return columns, [self.rows(f'SELECT * FROM {v} ORDER BY 1') for v in names]

        apply('20261224_wos_counts_rollback.sql')
        self.cur.execute("SELECT COUNT(*) FROM pg_proc WHERE proname = 'paper_in_wos'")
        self.assertEqual(self.cur.fetchone()[0], 0)
        old_columns, old_rows = state()
        self.assertEqual([r['total_isi_papers'] for r in old_rows[0] if r['department_id'] == DEPT_A], [1])  # OLD_ISI
        apply('20261224_wos_counts.sql')
        new_columns, new_rows = state()
        self.assertEqual(old_columns, new_columns)
        self.assertEqual([r['total_isi_papers'] for r in new_rows[0] if r['department_id'] == DEPT_A], [2])
        self.assertEqual(without_wos(old_rows), without_wos(new_rows))


if __name__ == '__main__':
    unittest.main()
