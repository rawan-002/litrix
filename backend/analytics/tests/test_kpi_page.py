# The Accreditation KPIs page (analytics/kpi_views.py, kpi_excel.py) and the shared
# definition behind it (analytics/kpi_queries.py).
#
# Every fixture row lives in one transaction that is always rolled back. Connects only
# to ::1:5433/litrix_mt_test, via litrix_backend.settings_local_test.
#
#   cd backend
#   python analytics/tests/test_kpi_page.py
import io
import json
import os
import random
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
from openpyxl import load_workbook  # noqa: E402

from analytics import public_views  # noqa: E402

TENANT, OTHER_TENANT = 9906001, 9906002
OLD, NEW, THIRD, OTHER_DEPT = 9906010, 9906011, 9906012, 9906013   # NEW came out of OLD in 2024
DEPARTMENTS = (OLD, NEW, THIRD)
YEAR = 2026
YEARS = (2023, 2025, 2026)
HEAD, FORMER, UNKNOWN, LECTURER, TWO_POSITIONS, FOREIGN = 9906101, 9906102, 9906103, 9906104, 9906105, 9906106
FACULTY = range(9906110, 9906128)
EVIL = '=HYPERLINK("http://evil.test","x")'

# What analytics.public_views._compute_kpis() returned for this data BEFORE the
# queries moved to kpi_queries.py (main at b18d492):
# {(year, department): (faculty, published, P-09, papers, P-10, journal papers, citations,
#                       P-11, citations this year, journal papers this year, citations per paper)}
BEFORE = {
    (2023, OLD): (7, 5, 71.4, 4, 0.57, 24, 346, 49.43, 0, 2, 14.42),
    (2023, NEW): (7, 0, 0.0, 0, 0.0, 9, 179, 25.57, 0, 0, 19.89),
    (2023, THIRD): (7, 3, 42.9, 4, 0.57, 21, 338, 48.29, 0, 3, 16.1),
    (2023, None): (20, 7, 35.0, 6, 0.3, 39, 584, 29.2, 0, 4, 14.97),
    (2025, OLD): (7, 6, 85.7, 9, 1.29, 24, 346, 49.43, 39, 3, 14.42),
    (2025, NEW): (7, 4, 57.1, 7, 1.0, 9, 179, 25.57, 39, 1, 19.89),
    (2025, THIRD): (7, 3, 42.9, 5, 0.71, 21, 338, 48.29, 39, 2, 16.1),
    (2025, None): (20, 12, 60.0, 13, 0.65, 39, 584, 29.2, 39, 3, 14.97),
    (2026, OLD): (7, 4, 57.1, 7, 1.0, 24, 346, 49.43, 34, 4, 14.42),
    (2026, NEW): (7, 4, 57.1, 7, 1.0, 9, 179, 25.57, 21, 2, 19.89),
    (2026, THIRD): (7, 5, 71.4, 8, 1.14, 21, 338, 48.29, 0, 4, 16.1),
    (2026, None): (20, 12, 60.0, 15, 0.75, 39, 584, 29.2, 55, 7, 14.97),
}

_atomic = transaction.atomic()


def seed(cur):
    rng = random.Random(7)
    for tenant, slug in ((TENANT, 'kpi-page-test'), (OTHER_TENANT, 'kpi-page-other')):
        cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                    "VALUES (%s,%s,%s,'active')", [tenant, slug, slug])
    for dept, name, tenant, founded, predecessor in (
            (OLD, 'Computer Science', TENANT, None, None), (NEW, 'Artificial Intelligence', TENANT, 2024, OLD),
            (THIRD, 'Information Systems', TENANT, None, None), (OTHER_DEPT, 'Foreign', OTHER_TENANT, None, None)):
        cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID","EstablishedYear",'
                    '"PredecessorDepartmentID") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s)',
                    [dept, name, tenant, founded, predecessor])

    def user(uid, first, last, rank, positions, tenant=TENANT, active=True):
        cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","FullName_Ar","Email","TenantID","UserType",'
                    '"IsActive") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,%s,%s,\'Researcher\',%s)',
                    [uid, first, last, 'اسم عربي', f'kpi{uid}@example.com', tenant, active])
        cur.execute('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,%s)', [uid, rank])
        for dept, current, start in positions:
            cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
                        "VALUES (%s,%s,%s,'Faculty',%s)", [uid, dept, current, start])

    user(HEAD, 'Hana', 'Head', 'Professor', [(NEW, True, '2015-01-01')])
    user(FORMER, 'Fadi', 'Former', 'Professor', [(OLD, False, '2010-01-01'), (THIRD, False, '2016-01-01')], active=False)
    user(UNKNOWN, 'Una', 'Unknown', 'Some Weird Rank', [(THIRD, True, '2015-01-01')])
    user(LECTURER, 'Lina', 'Lecturer', 'محاضر', [(OLD, True, '2015-01-01')])
    user(TWO_POSITIONS, 'Tariq', 'Two', 'أستاذ مشارك', [(OLD, True, '2015-01-01'), (THIRD, True, '2018-01-01')])
    user(FOREIGN, 'Faris', 'Foreign', 'Professor', [(OTHER_DEPT, True, '2015-01-01')], tenant=OTHER_TENANT)
    ranks = ('Professor', 'أستاذ مساعد', 'Associate Professor')
    for i, uid in enumerate(FACULTY):
        user(uid, f'Member{i:02}', 'Test', ranks[i % 3], [(DEPARTMENTS[i % 3], True, '2015-01-01')])

    cur.execute('INSERT INTO "Journals" ("JournalName","VenueType") VALUES (\'KPI Page Conf\',\'Conference\') '
                'RETURNING "JournalID"')
    conference = cur.fetchone()[0]
    writers = [HEAD, FORMER, UNKNOWN, LECTURER, TWO_POSITIONS, *list(FACULTY)[:13]]     # the rest never published
    for i in range(160):
        pid = 9906200 + i
        title = f'Paper {i:03}'
        if i % 23 == 0:
            title = f'RETRACTED: {title}'
        verified = rng.choice([True, True, True, True, False, None])
        cur.execute(
            'INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source","AffiliationVerified",'
            '"VenueType","JournalID","ExcludedReason","RawData_Log") OVERRIDING SYSTEM VALUE VALUES '
            "(%s,%s,%s,%s,%s,'Manual',%s,%s,%s,%s,%s::jsonb)",
            [pid, title, f'10.9999/kpi.{pid}' if i % 4 else None, rng.choice([2019, 2022, 2023, 2024, 2025, 2026, 2026, None]),
             TENANT, verified, rng.choice([None, 'Journal', 'Journal', 'Conference', 'BookChapter', 'Preprint']),
             conference if i % 11 == 0 else None, 'part_of_counted_book' if i % 29 == 0 else None,
             json.dumps({'publication': f'Venue {i % 7}', 'link': rng.choice(['https://scholar.test/x', 'javascript:alert(1)']),
                         **rng.choice([{'cited_by': {'value': rng.randrange(60)}}, {'cited_by_count': rng.randrange(60)}, {}])})])
        for order, uid in enumerate(rng.sample(writers, rng.choice([1, 1, 2, 3])), 1):
            cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,%s)', [pid, uid, order])
    # Fixed cases.
    for pid, title, year, uids in (
            (9906400, EVIL, YEAR, [HEAD, TWO_POSITIONS]), (9906401, 'Only a former member', YEAR, [FORMER]),
            (9906402, 'Only a lecturer', YEAR, [LECTURER]), (9906403, 'Next year', YEAR + 1, [HEAD]),
            (9906404, 'Before the department was founded', 2023, [HEAD])):
        cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source","AffiliationVerified") '
                    "OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,'Manual',TRUE)", [pid, title, year, TENANT])
        for order, uid in enumerate(uids, 1):
            cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,%s)', [pid, uid, order])
    cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source","AffiliationVerified") '
                "OVERRIDING SYSTEM VALUE VALUES (9906405,'Foreign paper',%s,%s,'Manual',TRUE)", [YEAR, OTHER_TENANT])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (9906405,%s,1)', [FOREIGN])


def setUpModule():
    _atomic.__enter__()
    with connection.cursor() as cur:
        seed(cur)


def tearDownModule():
    transaction.set_rollback(True)
    _atomic.__exit__(None, None, None)


def user(*permissions, user_id=1, tenant_id=TENANT, signed_in=True):
    return SimpleNamespace(is_authenticated=signed_in, user_id=user_id, tenant_id=tenant_id,
                           has_litrix_perm=lambda code: code in permissions, get_full_name=lambda: 'Dana Dean')


DEAN = user('view_all_researchers')
HOD = user('view_dept_researchers', user_id=HEAD)


def get(path='', who=DEAN, method='get', **params):
    url = f'/accreditation-kpis/{path}'
    request = getattr(RequestFactory(), method)(url, params)
    request.user = who
    match = resolve(url, urlconf='analytics.urls')
    return match.func(request, *match.args, **match.kwargs)


def public(name, **params):
    request = RequestFactory().get('/', params)
    return getattr(public_views, name)(request, tenant_slug='kpi-page-test').data


def flat(data):
    a, b, c = (data[k] for k in ('kpi_13_percent_faculty_published', 'kpi_14_avg_publications_per_faculty',
                                 'kpi_15_avg_citations_per_publication'))
    return (a['total_faculty'], a['published_count'], a['value'], b['total_publications'], b['value'],
            c['total_publications'], c['total_citations'], c['value'], c['citations_this_year'],
            c['publications_this_year'], c['citations_per_paper'])


def scope(department_id):
    return {'department_id': department_id} if department_id else {}


class DefinitionTests(unittest.TestCase):
    def test_public_numbers_are_the_same_as_before_the_refactor(self):
        self.assertEqual(len(BEFORE), len(YEARS) * 4)
        for (year, dept), expected in BEFORE.items():
            with self.subTest(year=year, department=dept):
                self.assertEqual(flat(public('kpis', year=year, **scope(dept))), expected)

    def test_page_equals_public_dashboard(self):
        for year in YEARS:
            for row in get(year=year).data['rows']:
                with self.subTest(year=year, row=row['name']):
                    data = public('kpis', year=year, **scope(row['department_id']))
                    self.assertEqual(flat(data), tuple(row[k] for k in (
                        'eligible_faculty', 'published', 'p09', 'papers', 'p10', 'journal_papers', 'citations', 'p11',
                        'citations_this_year', 'journal_papers_this_year', 'citations_per_paper')))

    def test_history_equals_the_same_year_opened_alone(self):
        history = get(year=YEAR).data['history']
        for year in range(YEAR - 4, YEAR + 1):
            alone = {r['department_id']: r for r in get(year=year).data['rows']}
            for h in history:
                value = next(v for v in h['values'] if v['year'] == year)
                for key in ('p09', 'p10', 'published_outside_faculty'):
                    self.assertEqual(value[key], alone[h['department_id']][key], (year, h['name'], key))


class ListTests(unittest.TestCase):
    def test_every_list_is_as_long_as_its_number(self):
        for year in YEARS:
            for row in get(year=year).data['rows']:
                where = scope(row['department_id'])
                with self.subTest(year=year, row=row['name']):
                    p09 = get('list/', kpi='p09', year=year, **where).data
                    self.assertEqual(len(p09['published']), row['published'])
                    listed = [p for p in p09['published'] + p09['not_published'] if p['in_faculty_list']]
                    self.assertEqual(len(listed), row['eligible_faculty'])
                    self.assertEqual(sum(not p['in_faculty_list'] for p in p09['published']),
                                     row['published_outside_faculty'])
                    p10 = get('list/', kpi='p10', year=year, **where).data['papers']
                    self.assertEqual(len({p['paper_id'] for p in p10}), row['papers'])
                    self.assertEqual({p['year'] for p in p10} - {year}, set())
                    p11 = get('list/', kpi='p11', year=year, **where).data['papers']
                    self.assertEqual((len(p11), sum(p['citations'] for p in p11)), (row['journal_papers'], row['citations']))
                    everything = get('list/', kpi='all', year=year, **where).data['papers']
                    self.assertEqual(len(everything), row['all_official_papers'])
                    self.assertLessEqual({p['paper_id'] for p in p10}, {p['paper_id'] for p in everything})
                    for p in p10 + p11:
                        self.assertTrue(any(a['counted'] for a in p['authors']), p)

    def test_shared_paper_counts_once_in_the_college(self):
        rows = {r['department_id']: r for r in get(year=YEAR).data['rows']}
        self.assertLess(rows[None]['papers'], sum(rows[d]['papers'] for d in DEPARTMENTS))
        shared = next(p for p in get('list/', kpi='p10', year=YEAR).data['papers'] if p['paper_id'] == 9906400)
        self.assertEqual(sorted(shared['departments']), ['Artificial Intelligence', 'Computer Science', 'Information Systems'])

    def test_all_official_papers_has_former_members_and_other_ranks(self):
        def ids(kpi, **where):
            return {p['paper_id'] for p in get('list/', kpi=kpi, year=YEAR, **where).data['papers']}
        self.assertTrue({9906401, 9906402} <= ids('all'))
        self.assertFalse({9906401, 9906402} & ids('p10'))
        self.assertIn(9906401, ids('all', department_id=THIRD))     # their last department
        self.assertNotIn(9906401, ids('all', department_id=OLD))
        college = get(year=YEAR).data['rows'][-1]
        self.assertEqual(college['all_official_papers'], public('overview', year=YEAR)['total_papers'])

    def test_old_years_say_who_is_not_in_the_faculty_list(self):
        row = next(r for r in get(year=2023).data['rows'] if r['department_id'] == OLD)
        self.assertGreater(row['published_outside_faculty'], 0)
        people = get('list/', kpi='p09', year=2023, department_id=OLD).data['published']
        head = next(p for p in people if p['user_id'] == HEAD)
        self.assertEqual((head['in_faculty_list'], head['departments']), (False, ['Artificial Intelligence']))
        old = next(h for h in get(year=YEAR).data['history'] if h['department_id'] == OLD)
        marks = {v['year']: v['published_outside_faculty'] > 0 for v in old['values']}
        self.assertEqual((marks[2023], marks[2024], marks[2026]), (True, False, False))

    def test_percent_above_100_is_not_cut(self):
        with transaction.atomic():
            with connection.cursor() as cur:    # only one person is left in the old department
                cur.execute('UPDATE "Works_In" SET "DepartmentID" = %s WHERE "DepartmentID" = %s AND "UserID" <> %s',
                            [NEW, OLD, list(FACULTY)[0]])
            value = next(h for h in get(year=2023).data['history'] if h['department_id'] == OLD)['values'][-1]
            self.assertGreater(value['p09'], 100)
            self.assertGreater(value['published_outside_faculty'], 0)
            transaction.set_rollback(True)

    def test_names_are_english_and_links_are_safe(self):
        data = get(year=YEAR).data
        self.assertEqual([(p['name'], p['rank'], p['departments']) for p in data['unknown_rank']],
                         [('Una Unknown', 'Some Weird Rank', ['Information Systems'])])
        papers = get('list/', kpi='p11', year=YEAR).data['papers']
        self.assertTrue(any(p['link'] is None for p in papers))
        self.assertTrue(all(p['link'] is None or p['link'].startswith('https://') for p in papers))
        lists = json.dumps([get(year=YEAR).data, papers, get('list/', kpi='p09', year=YEAR).data], ensure_ascii=False)
        self.assertNotRegex(lists, '[\u0600-\u06ff]')
        self.assertNotIn('@example.com', lists)


class AccessTests(unittest.TestCase):
    def test_who_may_open_it(self):
        for who in (user(), user('view_dashboard'), user('view_all_researchers', signed_in=False)):
            for path in ('', 'list/', 'export/'):
                self.assertIn(get(path, who, kpi='p10').status_code, (401, 403))
        self.assertEqual(get(who=user('view_dept_researchers', user_id=999)).status_code, 403)   # no department

    def test_head_of_department_sees_only_the_own_department(self):
        data = get(who=HOD, year=YEAR).data
        self.assertEqual([r['department_id'] for r in data['rows']], [NEW])
        self.assertEqual([h['department_id'] for h in data['history']], [NEW])
        self.assertEqual(data['unknown_rank'], [])
        self.assertEqual(data['rows'][0], next(r for r in get(year=YEAR).data['rows'] if r['department_id'] == NEW))
        self.assertEqual(get('list/', HOD, kpi='p10', year=YEAR, department_id=NEW).status_code, 200)
        for where in ({}, {'department_id': OLD}):
            for kpi in ('p09', 'p10', 'p11', 'all'):
                self.assertEqual(get('list/', HOD, kpi=kpi, year=YEAR, **where).status_code, 403)
        book = load_workbook(io.BytesIO(get('export/', HOD, year=YEAR).content))
        text = '\n'.join(str(c.value) for ws in book for row in ws.iter_rows() for c in row if c.value is not None)
        self.assertNotIn('Computer Science', text)
        self.assertNotIn('College total', text)

    def test_other_tenant(self):
        foreign = user('view_all_researchers', tenant_id=OTHER_TENANT)
        rows = get(who=foreign, year=YEAR).data['rows']
        self.assertEqual([(r['name'], r['papers']) for r in rows], [('Foreign', 1), ('College total', 1)])
        self.assertEqual(get('list/', foreign, kpi='p10', year=YEAR, department_id=OLD).status_code, 404)
        self.assertNotIn(9906405, {p['paper_id'] for p in get('list/', kpi='all', year=YEAR).data['papers']})

    def test_years_and_bad_input(self):
        this_year = datetime.now().year
        data = get().data
        self.assertEqual(data['year'], this_year)
        self.assertEqual((data['years'][0], max(data['years'])), (this_year, this_year))
        self.assertIn(2019, data['years'])
        for bad in (this_year + 1, 'abc', '-1', 1800):
            self.assertEqual(get(year=bad).status_code, 400)
        self.assertEqual(get('list/', kpi='x', year=YEAR).status_code, 400)
        self.assertEqual(get('list/', kpi='p10', year=YEAR, department_id='1 OR 1').status_code, 400)

    def test_read_only(self):
        for path in ('', 'list/', 'export/'):
            self.assertEqual(get(path, method='post').status_code, 405)


class ExcelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.response = get('export/', year=YEAR)
        cls.book = load_workbook(io.BytesIO(cls.response.content))
        cls.data = get(year=YEAR).data

    def test_sheets_and_numbers(self):
        self.assertEqual(self.book.sheetnames,
                         ['Summary', 'KPI-P-09 Faculty', 'KPI-P-10 Papers', 'KPI-P-11 Citations', 'Notes'])
        self.assertIn(f'accreditation_kpis_{YEAR}.xlsx', self.response['Content-Disposition'])
        rows = list(self.book['Summary'].iter_rows(min_row=5, max_row=8, max_col=8, values_only=True))
        self.assertEqual(rows, [tuple(r[k] for k in ('name', 'eligible_faculty', 'published', 'p09', 'papers', 'p10',
                                                     'citations', 'p11')) for r in self.data['rows']])
        college = self.data['rows'][-1]
        people = [r for r in self.book['KPI-P-09 Faculty'].iter_rows(min_row=5, values_only=True)]
        self.assertEqual((len(people), sum(r[3] == 'Yes' for r in people)), (college['eligible_faculty'], college['published']))
        self.assertEqual(self.book['KPI-P-10 Papers'].max_row - 4, college['papers'])
        journal = [r[5] for r in self.book['KPI-P-11 Citations'].iter_rows(min_row=5, values_only=True)]
        self.assertEqual((len(journal), sum(journal)), (college['journal_papers'], college['citations']))

    def test_web_of_science_column(self):
        names = ('KPI-P-10 Papers', 'KPI-P-11 Citations')
        lists = [get('list/', kpi=kpi, year=YEAR).data['papers'] for kpi in ('p10', 'p11')]
        ids = [p['paper_id'] for p in lists[0]] + [p['paper_id'] for p in lists[1]]

        def cells(book, name):
            return [list(r) for r in book[name].iter_rows(min_row=4, values_only=True)]
        for name in names:
            rows = cells(self.book, name)
            self.assertEqual(rows[0][5:], ['Citations', 'Web of Science (ISI)', 'DOI', 'Link'])
            self.assertEqual({r[6] for r in rows[1:]} - {None, ''}, set())
        with transaction.atomic():
            with connection.cursor() as cur:
                for pid in dict.fromkeys(ids):
                    cur.execute('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","IndexNames") VALUES (%s,%s,%s,%s)',
                                [TENANT, pid, f'WOS:KPI{pid}', ['SCIE', 'SSCI'] if pid % 2 else ['ESCI']])
            book = load_workbook(io.BytesIO(get('export/', year=YEAR).content))
            data = get(year=YEAR).data
            lists_after = [get('list/', kpi=kpi, year=YEAR).data['papers'] for kpi in ('p10', 'p11')]
            transaction.set_rollback(True)
        self.assertEqual((data, lists_after), (self.data, lists))       # no KPI value and no evidence changes
        for name, papers in zip(names, (lists[0], sorted(lists[1], key=lambda p: -p['citations']))):
            rows = cells(book, name)[1:]
            self.assertEqual([r[6] for r in rows], ['SCIE, SSCI' if p['paper_id'] % 2 else 'ESCI' for p in papers])
            self.assertEqual([r[:6] + r[7:] for r in rows], [r[:6] + r[7:] for r in cells(self.book, name)[1:]])
        self.assertEqual(cells(book, 'Summary'), cells(self.book, 'Summary'))

    def test_notes_and_marks(self):
        notes = [c.value for row in self.book['Notes'].iter_rows() for c in row if c.value]
        self.assertTrue({str(YEAR), 'Dana Dean', *self.data['how_calculated']} <= set(notes))
        summary = self.book['Summary']
        marked = [c for row in summary.iter_rows() for c in row if '*' in c.number_format]
        expected = sum(v['published_outside_faculty'] > 0 for h in self.data['history'] for v in h['values'])
        self.assertGreater(expected, 0)
        self.assertEqual(len(marked), expected * 2)     # P-09 and P-10
        text = [c.value for row in summary.iter_rows() for c in row if c.value]
        self.assertIn("* Includes people who are not in today's faculty list of this department.", text)
        self.assertIn('Una Unknown', text)
        self.assertIn('Not available yet: needs the student list', text)

    def test_text_never_runs_as_a_formula(self):
        cells = [c for ws in self.book for row in ws.iter_rows() for c in row if c.value is not None]
        self.assertEqual([c.coordinate for c in cells if c.data_type == 'f'], [])
        evil = [c for c in cells if c.value == EVIL]
        self.assertTrue(evil)
        self.assertTrue(all(c.data_type == 's' and c.quotePrefix for c in evil))

    def test_no_arabic_and_no_email(self):
        text = '\n'.join(str(c.value) for ws in self.book for row in ws.iter_rows() for c in row if c.value is not None)
        self.assertNotRegex(text, '[\u0600-\u06ff]')
        self.assertNotIn('@example.com', text)

    def test_a_year_without_papers(self):
        book = load_workbook(io.BytesIO(get('export/', year=2001).content))
        self.assertEqual(book['KPI-P-10 Papers']['A5'].value, 'Nothing to list for this year.')


if __name__ == '__main__':
    unittest.main()
