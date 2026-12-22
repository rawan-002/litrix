# NCAAA research KPI report (2026-12-17) -- real-DB tests for
# tools/kpi_report.py. Exercises the library functions directly (never
# main(), so the real backend/reports/ directory is never touched -- every
# CSV goes to a tempfile.TemporaryDirectory()). NO WRITES beyond this
# suite's own fixture rows, created and torn down per test via explicit
# commit + DELETE (this script's functions open their own psycopg2
# connection via litrix_db.db(), so -- unlike the Django-based
# analytics/tests/test_kpi_ncaaa_fix.py -- a transaction.atomic() rollback
# from a different connection wouldn't be visible to it; same reason
# tools/test_department_attribution_dry_run.py uses commit+cleanup too).
#
# Hard requirement: DATABASE_URL is pinned to ::1:5433/litrix_mt_test
# before anything is imported -- never production, never Neon.
#
# How to run this file:
#   cd backend
#   python tools/test_kpi_report.py
import csv
import os
import sys
import tempfile
import unittest

os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402

import academic_rank  # noqa: E402
import kpi_report as script  # noqa: E402

TENANT = 9902001
DEPT_A = 9902010
DEPT_B = 9902011  # EstablishedYear=2024, PredecessorDepartmentID=DEPT_A

YEAR = 2026

PROF_A1 = 9902101      # eligible, DEPT_A
ASSOC_A2 = 9902102     # eligible (Arabic rank), DEPT_A
LECTURER_A3 = 9902103  # excluded, DEPT_A
UNKNOWN_A4 = 9902104   # unknown rank, DEPT_A
PROF_B1 = 9902105      # eligible, DEPT_B

PAPER_JOURNAL = 9902201      # PROF_A1, YEAR, verified, journal venue, cites=10
PAPER_CONFERENCE = 9902202   # PROF_A1, YEAR, verified, Conference venue, cites=100
PAPER_LECTURER = 9902203     # LECTURER_A3 only, YEAR, verified
PAPER_PRE_REDIRECT = 9902204  # PROF_B1, PubYear=2020 -> redirects to DEPT_A


def raw_conn():
    return psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')


class KpiReportTests(unittest.TestCase):
    def setUp(self):
        self.conn = raw_conn()
        self.cur = self.conn.cursor()

        self.cur.execute(
            'INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") '
            'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s)',
            [TENANT, 'kpi-report-test', 'KPI Report Test', 'active'])
        self.cur.execute(
            'INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
            '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
            'VALUES (%s,%s,%s,NULL,NULL)', [DEPT_A, 'Dept A Test', TENANT])
        self.cur.execute(
            'INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
            '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
            'VALUES (%s,%s,%s,2024,%s)', [DEPT_B, 'Dept B Test', TENANT, DEPT_A])

        for uid, dept, rank in [
            (PROF_A1, DEPT_A, 'Professor'),
            (ASSOC_A2, DEPT_A, 'أستاذ مشارك'),
            (LECTURER_A3, DEPT_A, 'Lecturer'),
            (UNKNOWN_A4, DEPT_A, 'Some Weird Rank'),
            (PROF_B1, DEPT_B, 'Assistant Professor'),
        ]:
            self.cur.execute(
                'INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','User',%s,%s,'Researcher',TRUE)",
                [uid, f'test{uid}@example.com', TENANT])
            self.cur.execute('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,%s)', [uid, rank])
            self.cur.execute(
                'INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
                "VALUES (%s,%s,TRUE,'Faculty','2015-01-01')", [uid, dept])

        for pid, pub_year, venue, cites in [
            (PAPER_JOURNAL, YEAR, None, 10),
            (PAPER_CONFERENCE, YEAR, 'Conference', 100),
            (PAPER_LECTURER, YEAR, None, 5),
            (PAPER_PRE_REDIRECT, 2020, None, 7),
        ]:
            self.cur.execute(
                'INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source",'
                '"AffiliationVerified","VenueType","RawData_Log") OVERRIDING SYSTEM VALUE VALUES '
                "(%s,%s,%s,%s,%s,'Manual',TRUE,%s,%s::jsonb)",
                [pid, f'Paper {pid}', f'10.9999/{pid}', pub_year, TENANT, venue,
                 '{"cited_by": {"value": %d}}' % cites])

        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                          [PAPER_JOURNAL, PROF_A1])
        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                          [PAPER_CONFERENCE, PROF_A1])
        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                          [PAPER_LECTURER, LECTURER_A3])
        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                          [PAPER_PRE_REDIRECT, PROF_B1])
        self.conn.commit()

        self.eligible_user_ids = script.fetch_tenant_wide_eligible_user_ids(self.conn, TENANT)

    def tearDown(self):
        self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)',
                          [[PAPER_JOURNAL, PAPER_CONFERENCE, PAPER_LECTURER, PAPER_PRE_REDIRECT]])
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)',
                          [[PAPER_JOURNAL, PAPER_CONFERENCE, PAPER_LECTURER, PAPER_PRE_REDIRECT]])
        self.cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)',
                          [[PROF_A1, ASSOC_A2, LECTURER_A3, UNKNOWN_A4, PROF_B1]])
        self.cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)',
                          [[PROF_A1, ASSOC_A2, LECTURER_A3, UNKNOWN_A4, PROF_B1]])
        self.cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)',
                          [[PROF_A1, ASSOC_A2, LECTURER_A3, UNKNOWN_A4, PROF_B1]])
        self.cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', [[DEPT_A, DEPT_B]])
        self.cur.execute('DELETE FROM "Tenant" WHERE "TenantID" = %s', [TENANT])
        self.conn.commit()
        self.cur.close()
        self.conn.close()

    def test_tenant_wide_eligible_user_ids_excludes_lecturer_and_unknown(self):
        self.assertEqual(
            set(self.eligible_user_ids),
            {PROF_A1, ASSOC_A2, PROF_B1},
        )

    def test_dept_roster_scoped_to_current_department(self):
        roster = script.fetch_dept_roster(self.conn, TENANT, DEPT_A)
        self.assertEqual({m['UserID'] for m in roster}, {PROF_A1, ASSOC_A2})

    def test_unknown_rank_faculty_reported(self):
        unknown = script.fetch_unknown_rank_faculty(self.conn, TENANT, DEPT_A)
        self.assertEqual([f['UserID'] for f in unknown], [UNKNOWN_A4])

    def test_compute_department_kpi_counts_dept_a(self):
        kpi = script.compute_department_kpi_counts(self.conn, TENANT, self.eligible_user_ids, DEPT_A, YEAR)
        # P-10 population: PAPER_JOURNAL + PAPER_CONFERENCE (PAPER_LECTURER
        # has no eligible author, excluded).
        self.assertEqual(kpi['pubs_in_year'], 2)
        self.assertEqual(kpi['published_count'], 1)  # only PROF_A1
        # P-11 population (journal-venue only, all years): PAPER_JOURNAL
        # (10) + PAPER_PRE_REDIRECT (7, redirected from DEPT_B) = 2 papers,
        # 17 citations. PAPER_CONFERENCE excluded (venue).
        self.assertEqual(kpi['journal_papers_all'], 2)
        self.assertEqual(kpi['journal_citations_all'], 17)

    def test_compute_department_kpi_counts_dept_b_excludes_redirected_paper(self):
        kpi = script.compute_department_kpi_counts(self.conn, TENANT, self.eligible_user_ids, DEPT_B, YEAR)
        self.assertEqual(kpi['journal_papers_all'], 0)  # PAPER_PRE_REDIRECT moved to DEPT_A

    def test_build_summary_row_values(self):
        roster = script.fetch_dept_roster(self.conn, TENANT, DEPT_A)
        unknown = script.fetch_unknown_rank_faculty(self.conn, TENANT, DEPT_A)
        kpi = script.compute_department_kpi_counts(self.conn, TENANT, self.eligible_user_ids, DEPT_A, YEAR)
        row = script.build_summary_row(DEPT_A, 'Dept A Test', roster, unknown, kpi)
        self.assertEqual(row['EligibleFaculty'], 2)
        self.assertEqual(row['KPI_P09_PercentPublished'], 50.0)  # 1/2*100
        self.assertEqual(row['KPI_P11_AvgCitationsPerFaculty'], 8.5)  # 17/2
        self.assertEqual(row['KPI_PG12_Students'], '')
        self.assertEqual(row['KPI_PG12_Note'], 'needs student list and enrolment totals')

    def test_faculty_evidence_matches_roster(self):
        evidence = script.fetch_faculty_evidence(self.conn, [PROF_A1, ASSOC_A2], YEAR)
        self.assertEqual(evidence[PROF_A1]['PapersInYear'], 2)  # JOURNAL + CONFERENCE
        self.assertEqual(evidence[PROF_A1]['CitationsAllTimeJournal'], 10)  # journal-only
        self.assertEqual(evidence[ASSOC_A2]['PapersInYear'], 0)

    def test_dept_papers_evidence_lists_redirected_paper(self):
        rows = script.fetch_dept_papers_evidence(self.conn, TENANT, self.eligible_user_ids, DEPT_A, YEAR)
        paper_ids = {r['PaperID'] for r in rows}
        self.assertEqual(paper_ids, {PAPER_JOURNAL, PAPER_CONFERENCE, PAPER_PRE_REDIRECT})

    def test_run_report_and_write_outputs_end_to_end(self):
        departments = [{'DepartmentID': DEPT_A, 'DepartmentName': 'Dept A Test'},
                        {'DepartmentID': DEPT_B, 'DepartmentName': 'Dept B Test'}]
        summary_rows, faculty_by_dept, papers_by_dept = script.run_report(self.conn, TENANT, YEAR, departments)
        self.assertEqual(len(summary_rows), 3)  # DEPT_A, DEPT_B, College Total
        names = {r['DepartmentName'] for r in summary_rows}
        self.assertEqual(names, {'Dept A Test', 'Dept B Test', 'College Total'})

        with tempfile.TemporaryDirectory() as tmp_dir:
            script.write_outputs(summary_rows, faculty_by_dept, papers_by_dept, tmp_dir)
            with open(os.path.join(tmp_dir, 'summary.csv'), newline='', encoding='utf-8') as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 3)
            self.assertTrue(os.path.exists(os.path.join(tmp_dir, f'evidence_dept_{DEPT_A}_faculty.csv')))
            self.assertTrue(os.path.exists(os.path.join(tmp_dir, f'evidence_dept_{DEPT_A}_papers.csv')))

    def test_paper_evidence_columns_reconcile_with_summary(self):
        # Make the fixture earn it: a paper shared by both departments, a
        # second eligible DEPT_A author on it, a non-eligible co-author,
        # and distinguishable names.
        for uid, last in [(PROF_A1, 'Aone'), (ASSOC_A2, 'Atwo'), (LECTURER_A3, 'Athree'), (PROF_B1, 'Bone')]:
            self.cur.execute('UPDATE "Users" SET "LastName" = %s WHERE "UserID" = %s', [last, uid])
        for order, uid in enumerate([ASSOC_A2, PROF_B1, LECTURER_A3], 2):
            self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,%s)',
                              [PAPER_JOURNAL, uid, order])
        self.conn.commit()

        departments = [{'DepartmentID': DEPT_A, 'DepartmentName': 'Dept A Test'},
                        {'DepartmentID': DEPT_B, 'DepartmentName': 'Dept B Test'}]
        with tempfile.TemporaryDirectory() as tmp_dir:
            script.write_outputs(*script.run_report(self.conn, TENANT, YEAR, departments), tmp_dir)

            def read(name):
                with open(os.path.join(tmp_dir, name), newline='', encoding='utf-8') as f:
                    return list(csv.DictReader(f))
            summary = {r['DepartmentID']: r for r in read('summary.csv')}
            papers = {d: read(f'evidence_dept_{d}_papers.csv') for d in (DEPT_A, DEPT_B)}

        for dept, rows in papers.items():
            with self.subTest(dept=dept):
                want = summary[str(dept)]
                p10 = [r for r in rows if r['CountsForP10'] == 'yes']
                p11 = [r for r in rows if r['CountsForP11'] == 'yes']
                both = [r for r in p10 if r['CountsForP11'] == 'yes']
                self.assertTrue(all(r[c] in ('yes', 'no') for r in rows for c in ('CountsForP10', 'CountsForP11')))
                self.assertEqual(len(p10), int(want['Papers']))
                self.assertEqual(sum(int(r['Citations']) for r in p11), int(want['Citations']))
                self.assertEqual(len(both), int(want['PublicationsThisYear']))
                self.assertEqual(sum(int(r['Citations']) for r in both), int(want['CitationsThisYear']))
                names = {n for r in p10 for n in r['EligibleAuthors'].split('; ')}
                self.assertEqual(len(names), int(want['PublishedFaculty']))

        # Pin the absolute values too, so two equal wrongs can't pass.
        a = {int(r['PaperID']): r for r in papers[DEPT_A]}
        flags = {pid: (r['CountsForP10'], r['CountsForP11']) for pid, r in a.items()}
        self.assertEqual(flags, {PAPER_JOURNAL: ('yes', 'yes'), PAPER_CONFERENCE: ('yes', 'no'),
                                 PAPER_PRE_REDIRECT: ('no', 'yes')})
        # Lecturer (not eligible) and the DEPT_B professor are not named in DEPT_A's file.
        self.assertEqual(a[PAPER_JOURNAL]['EligibleAuthors'], 'Test Aone; Test Atwo')
        self.assertEqual([(int(r['PaperID']), r['EligibleAuthors']) for r in papers[DEPT_B]],
                         [(PAPER_JOURNAL, 'Test Bone')])

    def test_evidence_shows_english_names_and_ranks_only(self):
        # Every fallback step: Scholar name, Latin first+last, then email
        # when the only name on file is Arabic (same as analytics/exports.py).
        self.cur.execute('UPDATE "Users" SET "FullName_Ar" = %s, "ScholarDisplayName" = %s WHERE "UserID" = %s',
                         ['محمد أحمد الغامدي', 'M. A. Alghamdi', PROF_A1])
        self.cur.execute('UPDATE "Users" SET "FullName_Ar" = %s, "FirstName" = %s, "LastName" = %s '
                         'WHERE "UserID" = %s', ['سعد علي', 'سعد', 'علي', ASSOC_A2])
        self.cur.execute('UPDATE "Researcher" SET "AcademicRank" = %s WHERE "UserID" = %s', ['أستاذ', PROF_A1])
        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,2)',
                         [PAPER_JOURNAL, ASSOC_A2])
        self.conn.commit()

        email = f'test{ASSOC_A2}@example.com'
        roster = {m['UserID']: (m['Name'], m['AcademicRank'])
                  for m in script.fetch_dept_roster(self.conn, TENANT, DEPT_A)}
        self.assertEqual(roster, {PROF_A1: ('M. A. Alghamdi', 'Professor'),
                                  ASSOC_A2: (email, 'Associate Professor')})
        rows = script.fetch_dept_papers_evidence(self.conn, TENANT, self.eligible_user_ids, DEPT_A, YEAR)
        by_id = {r['PaperID']: r['EligibleAuthors'] for r in rows}
        self.assertEqual(by_id[PAPER_JOURNAL], f'M. A. Alghamdi; {email}')
        self.assertEqual(by_id[PAPER_PRE_REDIRECT], 'Test User')
        # An unrecognized rank is reported as it is stored.
        self.assertEqual(script.fetch_unknown_rank_faculty(self.conn, TENANT, DEPT_A),
                         [{'UserID': UNKNOWN_A4, 'Name': 'Test User', 'AcademicRank': 'Some Weird Rank'}])

    def test_same_named_eligible_authors_are_both_listed(self):
        self.cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,2)',
                          [PAPER_JOURNAL, ASSOC_A2])  # both are named "Test User"
        self.conn.commit()
        rows = script.fetch_dept_papers_evidence(self.conn, TENANT, self.eligible_user_ids, DEPT_A, YEAR)
        row = next(r for r in rows if r['PaperID'] == PAPER_JOURNAL)
        self.assertEqual(row['EligibleAuthors'], 'Test User; Test User')


class AcademicRankSharedWithScriptTests(unittest.TestCase):
    """academic_rank.py is the one shared definition -- confirm the script
    module and the Django-side module agree (same import, same object)."""

    def test_same_module_object(self):
        self.assertIs(script.academic_rank, academic_rank)


if __name__ == '__main__':
    unittest.main(verbosity=2)
