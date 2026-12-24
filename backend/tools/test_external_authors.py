# External co-authors are "Authors" rows without a UserID. They are not members, so
# they must not hide a paper's department, count as a shared author between two
# duplicates, or be doubled by a merge.
#
# Every fixture row and the view change live inside one transaction that is always
# rolled back. Connects ONLY to ::1:5433/litrix_mt_test via settings_local_test.
#
# Usage (from backend/):  python tools/test_external_authors.py
import copy
import io
import os
import re
import sys
import unittest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, 'tools'))
os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import dedup_papers as dp  # noqa: E402
import merge_execution_safety as safety  # noqa: E402
import merge_plan_generator as planner  # noqa: E402
from analytics import ai_tools, exports, public_views, views  # noqa: E402
from analytics.diagnostics import author_linkage_diagnostic as diagnostic  # noqa: E402
from analytics.stats import _dept_cards_windowed  # noqa: E402

TENANT, DEPT_A, DEPT_B, JOURNAL = 9909001, 9909010, 9909011, 9909301
ALI, BOB, LEFT = 9909101, 9909102, 9909103  # LEFT is a member without a current department
EXTERNAL_FIRST, MEMBER_FIRST, TWO_MEMBERS, ALL_EXTERNAL, CONFERENCE, NO_AUTHORS, LEFT_FIRST = PAPERS = range(9909201, 9909208)
KEEP, LOSER, LOSER_2 = 9909251, 9909252, 9909253
TITLE = 'Reliable routing for external author fixtures in wireless networks'
VIEW = '20261224b_paper_details_first_member'
VIEW_COLUMNS = {'first_author_user_id', 'department_id', 'department_name'}


class FakeUser:
    is_authenticated = is_active = True
    user_type, litrix_id, tenant_id, user_id, pk = 'Admin', None, TENANT, ALI, ALI

    def __init__(self, *permissions):
        self.permissions = permissions

    def has_litrix_perm(self, code):
        return code in self.permissions


ADMIN = FakeUser('view_all_researchers', 'view_dept_researchers')
HOD_A = FakeUser('view_dept_researchers')


def rows_of(*authors):
    return [{'UserID': uid, 'AuthorNameRaw': name} for uid, name in authors]


class ExternalAuthorTests(unittest.TestCase):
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
        self.apply(f'{VIEW}.sql')
        run = self.cur.execute
        run('INSERT INTO "Tenant" ("TenantID","Name","Slug") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
            [TENANT, 'External authors', 'external-authors-test'])
        for did, name in ((DEPT_A, 'Computer Science'), (DEPT_B, 'Information Systems')):
            run('INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s)', [did, TENANT, name])
        for uid, dept in ((ALI, DEPT_A), (BOB, DEPT_B), (LEFT, None)):
            run('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive","Litrix_ID") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','Person',%s,%s,'Researcher',TRUE,%s)",
                [uid, f'm{uid}@example.invalid', TENANT, f'Lit-{uid}'])
            run('INSERT INTO "Researcher" ("UserID") VALUES (%s)', [uid])
            if dept:
                run('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                    "VALUES (%s,%s,'2020-01-01',TRUE)", [uid, dept])
        run('INSERT INTO "Journals" ("JournalID","JournalName") OVERRIDING SYSTEM VALUE VALUES (%s,%s)',
            [JOURNAL, 'external author journal'])
        run('INSERT INTO "JournalRankings" ("JournalID","RankingYear","Source","Quartile") '
            "VALUES (%s,2025,'SCImago','Q1')", [JOURNAL])
        for pid, authors in (
                (EXTERNAL_FIRST, ((None, 'Smith, J'), (ALI, 'Ali'))),
                (MEMBER_FIRST, ((ALI, 'Ali'), (None, 'Smith, J'))),
                (TWO_MEMBERS, ((None, 'Smith, J'), (BOB, 'Bob'), (ALI, 'Ali'))),
                (ALL_EXTERNAL, ((None, 'Smith, J'), (None, 'Jones, K'))),
                (CONFERENCE, ((None, 'Smith, J'), (ALI, 'Ali'))),
                (NO_AUTHORS, ()),
                (LEFT_FIRST, ((LEFT, 'Left'), (ALI, 'Ali')))):
            self.add_paper(pid, f'External author fixture {pid}', authors,
                           venue='Conference' if pid == CONFERENCE else 'Journal', doi=f'10.9909/{pid}')
        for pid in PAPERS:
            run('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","IndexNames") VALUES (%s,%s,%s,%s)',
                [TENANT, pid, f'WOS:EXT{pid}', '{SCIE}'])

    def apply(self, filename):
        with open(os.path.join(BACKEND, 'migrations', filename), encoding='utf-8') as f:
            connection.connection.cursor().execute(re.sub(r'^(BEGIN|COMMIT);$', '', f.read(), flags=re.M))

    def add_paper(self, pid, title, authors, venue='Journal', doi=None):
        self.cur.execute(
            'INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID","PubYear","VenueType","JournalID","DOI",'
            '"AffiliationVerified","IsVerified") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,2025,%s,%s,%s,TRUE,TRUE)',
            [pid, title, TENANT, venue, JOURNAL, doi])
        for order, (uid, name) in enumerate(authors, 1):
            self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","AuthorNameRaw") VALUES (%s,%s,%s,%s)',
                             [pid, uid, order, name])

    def rows(self, sql, params=None):
        self.cur.execute(sql, params)
        names = [c[0] for c in self.cur.description]
        return [dict(zip(names, r)) for r in self.cur.fetchall()]

    # -- v_paper_details -----------------------------------------------------

    def details(self):
        return {r['paper_id']: r for r in self.rows(
            'SELECT * FROM v_paper_details WHERE paper_id = ANY(%s) ORDER BY 1', [list(PAPERS)])}

    def test_the_department_comes_from_the_first_member(self):
        got = {pid: (r['first_author_user_id'], r['department_id']) for pid, r in self.details().items()}
        self.assertEqual(got, {
            EXTERNAL_FIRST: (ALI, DEPT_A), MEMBER_FIRST: (ALI, DEPT_A), TWO_MEMBERS: (BOB, DEPT_B),
            CONFERENCE: (ALI, DEPT_A), ALL_EXTERNAL: (None, None), NO_AUTHORS: (None, None),
            LEFT_FIRST: (LEFT, None)})

    def test_verify_file_finds_only_the_member_without_a_department(self):
        with open(os.path.join(BACKEND, 'migrations', f'{VIEW}_verify.sql'), encoding='utf-8') as f:
            queries = [q for q in re.sub(r'--.*', '', f.read()).split(';') if q.strip()]
        self.assertEqual(len(queries), 4)
        self.assertEqual([r['paper_id'] for r in self.rows(queries[1]) if r['paper_id'] in PAPERS], [LEFT_FIRST])
        self.assertEqual(self.rows(queries[3]), [{'columns': 19}])

    def sheet_titles(self, user, sheet):
        request = RequestFactory().get('/', {'affiliation': 'albaha', 'years': '2025', 'sheets': sheet.lower()})
        request.user = user
        resp = exports.export_excel(request)
        self.assertEqual(resp.status_code, 200)
        content = resp.content if not resp.streaming else b''.join(resp.streaming_content)
        ws = load_workbook(io.BytesIO(content))[f'{sheet} 2025']
        return {row[1]: row[0] for row in ws.iter_rows(min_row=2, values_only=True)
                if row[1] and row[1].startswith('External author fixture')}

    def test_export_shows_the_department_and_the_head_gets_the_paper(self):
        def titles(*pids):
            return {f'External author fixture {p}' for p in pids}
        self.assertEqual(self.sheet_titles(ADMIN, 'Journals')[f'External author fixture {EXTERNAL_FIRST}'], 'Computer Science')
        self.assertEqual(set(self.sheet_titles(HOD_A, 'Journals')), titles(EXTERNAL_FIRST, MEMBER_FIRST))
        self.assertEqual(set(self.sheet_titles(HOD_A, 'Conferences')), titles(CONFERENCE))

    def counts(self):
        def get(view, user, **params):
            request = RequestFactory().get('/', {'affiliation': 'albaha', **params})
            request.user = user
            resp = view(request)
            self.assertEqual(resp.status_code, 200)
            return copy.deepcopy(resp.data)
        return {
            'overview': [get(views.overview, u) for u in (ADMIN, HOD_A)],
            'tiers': get(views.classified_papers, ADMIN),
            'cards': _dept_cards_windowed([2024, 2025], True),
            'kpis': [public_views._compute_kpis(TENANT, 2025, d) for d in (None, DEPT_A, DEPT_B)],
            'ai': [ai_tools.get_overview_stats(tenant_id=TENANT), ai_tools.get_department_stats(tenant_id=TENANT)],
            'views': [self.rows(f'SELECT * FROM {v} ORDER BY 1') for v in ('v_department_stats', 'v_researcher_stats')],
        }

    def test_migration_changes_three_columns_and_no_count(self):
        def columns():
            return self.rows("SELECT column_name, udt_name, character_maximum_length FROM information_schema.columns "
                             "WHERE table_name = 'v_paper_details' ORDER BY ordinal_position")

        def others(details):
            return {p: {k: v for k, v in r.items() if k not in VIEW_COLUMNS} for p, r in details.items()}
        self.apply(f'{VIEW}_rollback.sql')
        old_columns, old_details, old_counts = columns(), self.details(), self.counts()
        self.assertIsNone(old_details[EXTERNAL_FIRST]['department_id'])
        self.apply(f'{VIEW}.sql')
        new_details = self.details()
        self.assertEqual(new_details[EXTERNAL_FIRST]['department_id'], DEPT_A)
        self.assertEqual(old_columns, columns())
        self.assertEqual(others(old_details), others(new_details))
        self.assertEqual(old_counts, self.counts())
        totals = old_counts['overview'][0]['totals']
        # Every fixture paper with any author, linked or not: that rule is unchanged.
        self.assertEqual((totals['q1_papers'], totals['scopus_papers'], totals['isi_papers']), (5, 6, 6))

    # -- duplicates ----------------------------------------------------------

    def pair(self, keep_authors, loser_authors):
        self.add_paper(KEEP, TITLE, keep_authors, doi='10.9909/keep')
        self.add_paper(LOSER, TITLE + '.', loser_authors)

    def confidence(self):
        loaded = dp.load_papers_for_tenant(self.cur, TENANT)
        planned = planner.build_papers_dict_for_pure_functions(self.cur, [KEEP, LOSER])
        for pid in (KEEP, LOSER):
            self.assertEqual(loaded[pid]['authors'], planned[pid]['authors'])
        # The simulation in merge_execution_safety builds its own paper dicts.
        state = safety.fetch_current_state(self.cur, KEEP, LOSER)
        winner_row, loser_row, winner_authors, loser_authors, w_cit, l_cit, _, _, w_year, l_year = state
        fingerprint = safety.compute_plan_fingerprint(
            KEEP, LOSER, winner_row, loser_row, winner_authors, loser_authors, w_cit, l_cit,
            winner_cites_per_year=w_year and w_year.get('CitesPerYear'),
            loser_cites_per_year=l_year and l_year.get('CitesPerYear'))
        simulated = safety.run_canary_simulation(self.cur, KEEP, LOSER, {'plan_fingerprint': fingerprint})
        return (dp.pair_confidence(KEEP, LOSER, loaded), dp.pair_confidence(KEEP, LOSER, planned),
                simulated['steps']['duplicate_safety_check']['pair_confidence'])

    def test_an_external_author_is_not_a_shared_author(self):
        self.pair([(None, 'Smith, J'), (ALI, 'Ali')], [(None, 'Jones, K'), (BOB, 'Bob')])
        loaded = dp.load_papers_for_tenant(self.cur, TENANT)
        self.assertEqual((loaded[KEEP]['authors'], loaded[LOSER]['authors']), ({ALI}, {BOB}))
        self.assertEqual(dp._author_indexed_candidate_pairs([KEEP, LOSER], loaded), [])
        self.assertEqual(self.confidence(), ('review',) * 3)

    def test_a_shared_member_still_counts(self):
        self.pair([(None, 'Smith, J'), (ALI, 'Ali')], [(None, 'Smith, J'), (ALI, 'Ali')])
        self.assertEqual(self.confidence(), ('high',) * 3)

    def test_authors_without_an_order_can_be_sorted(self):
        self.pair([(None, 'Smith, J'), (ALI, 'Ali')], [(ALI, 'Ali')])
        self.cur.execute('UPDATE "Authors" SET "AuthorOrder" = NULL WHERE "PaperID" = %s', [KEEP])
        planned = planner.build_papers_dict_for_pure_functions(self.cur, [KEEP, LOSER])
        self.assertEqual(planned[KEEP]['first_author'], ALI)

    def test_content_conflicts_only_between_the_same_member(self):
        conflicts = dp.author_content_conflicts
        self.assertEqual(conflicts(rows_of((None, 'Smith, J')), rows_of((None, 'Jones, K'))), [])
        self.assertEqual(conflicts(rows_of((None, 'A'), (ALI, 'Ali')), rows_of((ALI, 'Ali'), (None, 'B'))), [])
        self.assertEqual([c['UserID'] for c in conflicts(rows_of((None, 'A'), (ALI, 'Ali')),
                                                         rows_of((None, 'B'), (ALI, 'Ali H')))], [ALI])

    def test_fingerprint_order_does_not_matter_and_members_keep_theirs(self):
        normalize = safety._normalize_authors
        mixed = rows_of((BOB, 'Bob'), (None, 'Smith, J'), (ALI, 'Ali'), (None, 'Jones, K'), (None, None))
        self.assertEqual(normalize(mixed), normalize(mixed[::-1]))
        members = rows_of((BOB, 'Bob'), (ALI, 'Ali'))
        self.assertEqual(normalize(members), rows_of((ALI, 'Ali'), (BOB, 'Bob')))

    def merge(self, *losers):
        loaded = dp.load_papers_for_tenant(self.cur, TENANT)
        dp.merge_group(self.cur, KEEP, list(losers), loaded, dp.existing_child_tables(self.cur),
                       dp.authors_columns(self.cur), tenant_id=TENANT, executor_user_id=None)
        self.cur.execute('SELECT "UserID", "AuthorNameRaw" FROM "Authors" WHERE "PaperID" = %s', [KEEP])
        return sorted(self.cur.fetchall(), key=lambda r: (r[0] or 0, r[1] or ''))

    def test_merge_does_not_double_an_external_author(self):
        self.pair([(None, 'Smith, J'), (ALI, 'Ali')],
                  [(None, ' SMITH,  j '), (None, 'Jones, K'), (ALI, 'Ali'), (BOB, 'Bob')])
        self.add_paper(LOSER_2, TITLE + '!', [(None, 'jones, k'), (None, 'Lee, M')])
        self.assertEqual(self.merge(LOSER, LOSER_2), [
            (None, 'Jones, K'), (None, 'Lee, M'), (None, 'Smith, J'), (ALI, 'Ali'), (BOB, 'Bob')])

    def test_merge_keeps_unnamed_authors_and_same_names_within_one_paper(self):
        self.pair([(ALI, 'Ali'), (None, None)], [(None, None), (None, 'Li, W'), (None, 'Li, W')])
        self.assertEqual(self.merge(LOSER), [(None, None), (None, None), (None, 'Li, W'), (None, 'Li, W'), (ALI, 'Ali')])

    def test_merge_when_the_only_external_author_is_a_member_on_the_kept_paper(self):
        self.pair([(ALI, 'Harbi, Ali')], [(None, 'Harbi, Ali')])
        self.assertEqual(self.merge(LOSER), [(ALI, 'Harbi, Ali')])

    # -- diagnostic ----------------------------------------------------------

    def test_diagnostic_lists_only_papers_without_a_member(self):
        found = {r[0] for r in diagnostic._run(diagnostic.ORPHANED_PAPERS_SQL)} & set(PAPERS)
        self.assertEqual(found, {ALL_EXTERNAL, NO_AUTHORS})


if __name__ == '__main__':
    unittest.main()
