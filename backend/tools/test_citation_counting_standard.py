"""Fixture test for 20261208_citation_counting_standard.sql (Slice 1).

Everything -- stand-in views, the migration, the fixture rows, the
rollback -- runs inside ONE transaction on litrix_mt_test that is ALWAYS
rolled back at the end, so this script never leaves anything behind and
never touches production.

v_paper_citations and v_researcher_h_index don't exist on litrix_mt_test
(they're production/Neon-only, no CREATE VIEW anywhere in this repo) and
v_department_stats/v_publication_trends/v_researcher_stats don't exist
there either (only department_for_paper() does) -- this script creates
best-inference stand-ins for the two phantom views, then applies the
ROLLBACK file first (giving it the pre-migration shape), then the
migration, then the rollback again, to prove the round-trip.

Usage: python tools/test_citation_counting_standard.py
"""
import os
import re
import sys

import psycopg2  # noqa: E402
import sqlparse  # noqa: E402


def raw_conn():
    """2026-12-12 -- hardcoded local DSN, never DATABASE_URL/.env (same
    convention as test_apply_preprint_doi_replacement.py and friends;
    see litrix_db.py's _load_dotenv_once() docstring for the incident
    that prompted this)."""
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")

MIGRATIONS_DIR = os.path.join(os.path.dirname(__file__), '..', 'analytics', 'migrations')
MIGRATION_FILE = os.path.join(MIGRATIONS_DIR, '20261208_citation_counting_standard.sql')
ROLLBACK_FILE = os.path.join(MIGRATIONS_DIR, '20261208_citation_counting_standard_rollback.sql')

STANDIN_PHANTOM_VIEWS_SQL = '''
CREATE VIEW v_paper_citations AS
SELECT rp."PaperID", rp."PubYear", rp."JournalID",
       COALESCE((rp."RawData_Log"->'cited_by'->>'value')::int,
                 (rp."RawData_Log"->>'cited_by_count')::int, 0) AS citations
  FROM "ResearchPaper" rp;

CREATE VIEW v_researcher_h_index AS
SELECT r."UserID", COALESCE(r."H_Index", 0) AS h_index
  FROM "Researcher" r;
'''

passed = 0
failed = 0


def check(label, actual, expected):
    global passed, failed
    if actual == expected:
        passed += 1
        print(f'  PASS  {label}: {actual!r}')
    else:
        failed += 1
        print(f'  FAIL  {label}: expected {expected!r}, got {actual!r}')


# v_department_stats' FROM clause joins v_researcher_stats -- on
# production both already exist, so CREATE OR REPLACE's textual order in
# the migration/rollback files doesn't matter there. Here they're being
# CREATEd for the first time, so v_researcher_stats must exist before
# v_department_stats is created, regardless of the file's own statement
# order.
VIEW_CREATION_ORDER = ['v_researcher_stats', 'v_department_stats', 'v_publication_trends']


def exec_file_statements(cur, path, skip_txn_control=True):
    """Run every statement of a migration-style .sql file (which wraps
    itself in BEGIN;/COMMIT;) inside the CALLER's already-open transaction
    -- skips the file's own BEGIN/COMMIT so it never closes our outer one,
    and reorders the three CREATE OR REPLACE VIEW statements per
    VIEW_CREATION_ORDER so first-time creation never hits a forward
    reference (CREATE OR REPLACE itself doesn't care about order once a
    view already exists, as it always does on production)."""
    with open(path, encoding='utf-8') as f:
        sql = f.read()
    statements = []
    by_view = {}
    for stmt in sqlparse.split(sql):
        stmt = stmt.strip()
        if not stmt:
            continue
        if skip_txn_control and re.match(r'^(BEGIN|COMMIT)\s*;?$', stmt, re.IGNORECASE):
            continue
        m = re.match(r'^CREATE OR REPLACE VIEW (\w+)', stmt, re.IGNORECASE)
        if m and m.group(1) in VIEW_CREATION_ORDER:
            by_view[m.group(1)] = stmt
        else:
            statements.append(stmt)
    for stmt in statements:
        cur.execute(stmt)
    for view in VIEW_CREATION_ORDER:
        if view in by_view:
            cur.execute(by_view[view])


def viewdefs(cur, views):
    out = {}
    for v in views:
        cur.execute("SELECT pg_get_viewdef(%s::regclass, true)", (v,))
        out[v] = cur.fetchone()[0]
    return out


def main():
    conn = raw_conn()
    cur = conn.cursor()
    try:
        cur.execute(STANDIN_PHANTOM_VIEWS_SQL)

        # Apply the rollback file FIRST so the three target views exist in
        # their pre-migration shape -- this also gives us a baseline to
        # prove the rollback round-trips back to later.
        exec_file_statements(cur, ROLLBACK_FILE)
        baseline_old = viewdefs(cur, ['v_department_stats', 'v_publication_trends', 'v_researcher_stats'])

        # --- Fixture -------------------------------------------------------
        # Two departments, two researchers, one cross-department co-authored
        # paper (P1), one Dept-A-only paper (P2), one Dept-B-only paper with
        # AffiliationVerified = FALSE (P3, must be fully excluded), one
        # Dept-A-only paper with AffiliationVerified = NULL (P4, must also
        # be excluded -- "TRUE only", NULL is not proof of Al-Baha).
        # P1's journal has TWO JournalRankings rows (2020 Q2, 2024 Q1) to
        # prove the LATEST ranking year wins and citations are never
        # fanned out by the extra ranking row.
        cur.execute(
            'INSERT INTO "Department" ("DepartmentName") VALUES (%s) RETURNING "DepartmentID"',
            ('TEST Dept A (citation-counting fixture)',),
        )
        dept_a = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "Department" ("DepartmentName") VALUES (%s) RETURNING "DepartmentID"',
            ('TEST Dept B (citation-counting fixture)',),
        )
        dept_b = cur.fetchone()[0]

        def make_researcher(label, dept_id):
            cur.execute(
                'INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID") '
                'VALUES (%s, %s, %s, %s) RETURNING "UserID"',
                (label, 'Fixture', 'Researcher', f'TEST-CCS-{label}'),
            )
            uid = cur.fetchone()[0]
            cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', (uid,))
            cur.execute(
                'INSERT INTO "Works_In" ("UserID", "DepartmentID", "StartDate", "IsCurrentPosition") '
                "VALUES (%s, %s, '2020-01-01', TRUE)",
                (uid, dept_id),
            )
            return uid

        r1 = make_researcher('R1', dept_a)  # current member of Dept A only
        r2 = make_researcher('R2', dept_b)  # current member of Dept B only

        cur.execute(
            'INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"',
            ('TEST Journal (citation-counting fixture)',),
        )
        journal_id = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile") '
            "VALUES (%s, 2020, 'TestSrc', 'Q2')",
            (journal_id,),
        )
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile") '
            "VALUES (%s, 2024, 'TestSrc', 'Q1')",
            (journal_id,),
        )

        def make_paper(title, journal_id, citations, affil_verified):
            cur.execute(
                'INSERT INTO "ResearchPaper" '
                '("Title", "PubYear", "JournalID", "AffiliationVerified", "RawData_Log") '
                'VALUES (%s, 2024, %s, %s, %s::jsonb) RETURNING "PaperID"',
                (title, journal_id, affil_verified, f'{{"cited_by": {{"value": {citations}}}}}'),
            )
            return cur.fetchone()[0]

        p1 = make_paper('P1 cross-dept co-authored, Q1 journal', journal_id, 100, True)
        p2 = make_paper('P2 Dept-A-only', None, 50, True)
        p3 = make_paper('P3 Dept-B-only, NOT verified (FALSE)', None, 9999, False)
        p4 = make_paper('P4 Dept-A-only, NOT yet verified (NULL)', None, 500, None)

        cur.execute('INSERT INTO "Authors" ("UserID", "PaperID") VALUES (%s, %s), (%s, %s)', (r1, p1, r2, p1))
        cur.execute('INSERT INTO "Authors" ("UserID", "PaperID") VALUES (%s, %s)', (r1, p2))
        cur.execute('INSERT INTO "Authors" ("UserID", "PaperID") VALUES (%s, %s)', (r2, p3))
        cur.execute('INSERT INTO "Authors" ("UserID", "PaperID") VALUES (%s, %s)', (r1, p4))

        # --- Apply the migration, then assert the NEW behavior -------------
        exec_file_statements(cur, MIGRATION_FILE)

        migrated = viewdefs(cur, ['v_department_stats', 'v_publication_trends', 'v_researcher_stats'])
        for v in migrated:
            check(f'migration changed {v}', migrated[v] != baseline_old[v], True)

        print('\n-- v_department_stats (new) --')
        cur.execute(
            'SELECT department_id, total_papers, total_citations, total_q1_papers '
            'FROM v_department_stats WHERE department_id IN (%s, %s) ORDER BY department_id',
            (dept_a, dept_b),
        )
        rows = {r[0]: r[1:] for r in cur.fetchall()}
        # Dept A: P1 + P2 (P4 excluded, NULL verification). Citations 100+50=150.
        # P1 is Q1 under the LATEST (2024) ranking, not the 2020 Q2 one.
        check('Dept A total_papers',    rows[dept_a][0], 2)
        check('Dept A total_citations', rows[dept_a][1], 150)
        check('Dept A total_q1_papers', rows[dept_a][2], 1)
        # Dept B: P1 only (P3 excluded, AffiliationVerified = FALSE).
        check('Dept B total_papers',    rows[dept_b][0], 1)
        check('Dept B total_citations', rows[dept_b][1], 100)
        check('Dept B total_q1_papers', rows[dept_b][2], 1)

        print('\n-- v_publication_trends (new) --')
        cur.execute(
            'SELECT department_id, papers, citations, q1_papers '
            'FROM v_publication_trends WHERE department_id IN (%s, %s) AND year = 2024 ORDER BY department_id',
            (dept_a, dept_b),
        )
        trows = {r[0]: r[1:] for r in cur.fetchall()}
        check('Trends Dept A papers',    trows[dept_a][0], 2)
        check('Trends Dept A citations', trows[dept_a][1], 150)
        check('Trends Dept A q1_papers', trows[dept_a][2], 1)
        check('Trends Dept B papers',    trows[dept_b][0], 1)
        check('Trends Dept B citations', trows[dept_b][1], 100)
        check('Trends Dept B q1_papers', trows[dept_b][2], 1)

        print('\n-- Audit script logic vs. NEW view output (same corrected_papers CTE shape\n'
              '   as citation_counting_audit_2026-12-07_department_totals.sql STEP 1) --')
        cur.execute(
            '''
            WITH corrected_papers AS (
                SELECT DISTINCT
                       department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
                       rp."PaperID",
                       COALESCE((rp."RawData_Log"->'cited_by'->>'value')::int,
                                 (rp."RawData_Log"->>'cited_by_count')::int, 0) AS citations,
                       (lr."Quartile" = 'Q1'
                        AND (COALESCE(rp."VenueType", j."VenueType") IS NULL
                             OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE 'Conference%%'
                                 AND COALESCE(rp."VenueType", j."VenueType") NOT IN ('Book', 'Preprint')))
                       ) AS is_q1
                  FROM "Works_In" w
                  JOIN "Authors" a ON a."UserID" = w."UserID"
                  JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                  LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                  LEFT JOIN LATERAL (
                      SELECT "Quartile" FROM "JournalRankings"
                      WHERE "JournalID" = rp."JournalID"
                      ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1
                  ) lr ON TRUE
                 WHERE w."IsCurrentPosition" = TRUE
                   AND rp."AffiliationVerified" = TRUE
                   AND rp."PaperID" IN (%s, %s, %s, %s)
            )
            SELECT department_id, COUNT(*), COALESCE(SUM(citations), 0), COUNT(*) FILTER (WHERE is_q1)
              FROM corrected_papers
             WHERE department_id IN (%s, %s)
             GROUP BY department_id ORDER BY department_id
            ''',
            (p1, p2, p3, p4, dept_a, dept_b),
        )
        audit_rows = {r[0]: r[1:] for r in cur.fetchall()}
        check('Audit logic == v_department_stats, Dept A', audit_rows[dept_a], (rows[dept_a][0], rows[dept_a][1], rows[dept_a][2]))
        check('Audit logic == v_department_stats, Dept B', audit_rows[dept_b], (rows[dept_b][0], rows[dept_b][1], rows[dept_b][2]))

        print('\n-- Cross-department + university-total dedup --')
        # Naive sum across departments double-counts P1 (shared): 2 + 1 = 3.
        naive_sum_papers = rows[dept_a][0] + rows[dept_b][0]
        check('Naive per-dept sum (expected to OVER-count)', naive_sum_papers, 3)
        cur.execute(
            'SELECT COUNT(DISTINCT "PaperID") FROM (SELECT DISTINCT '
            '   department_for_paper(w."DepartmentID", rp."PubYear") AS dept, rp."PaperID" '
            '  FROM "Works_In" w '
            '  JOIN "Authors" a ON a."UserID" = w."UserID" '
            '  JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID" '
            '  WHERE w."IsCurrentPosition" = TRUE AND rp."AffiliationVerified" = TRUE '
            '    AND rp."PaperID" IN (%s, %s, %s, %s)'
            ') x',
            (p1, p2, p3, p4),
        )
        university_papers = cur.fetchone()[0]
        check('University total (each paper counted ONCE)', university_papers, 2)

        print('\n-- v_researcher_stats (new): no fan-out, verified_* columns --')
        cur.execute(
            'SELECT user_id, total_papers, total_citations, verified_total_papers, verified_total_citations '
            'FROM v_researcher_stats WHERE user_id IN (%s, %s) ORDER BY user_id',
            (r1, r2),
        )
        rsrows = {r[0]: r[1:] for r in cur.fetchall()}
        # R1: ALL their papers (P1, P2, P4), any verification status -- meaning
        # unchanged. Citations 100 + 50 + 500 = 650, NOT fanned out to 750 by
        # P1's two JournalRankings rows (the old bug would have double-counted
        # P1's 100 citations once per ranking row).
        check('R1 total_papers (unchanged meaning: all papers)', rsrows[r1][0], 3)
        check('R1 total_citations (no fan-out)',                 rsrows[r1][1], 650)
        check('R1 verified_total_papers (P1+P2 only)',            rsrows[r1][2], 2)
        check('R1 verified_total_citations (100+50)',             rsrows[r1][3], 150)
        # R2: P1 + P3, any status -- citations 100 + 9999 = 10099.
        check('R2 total_papers',               rsrows[r2][0], 2)
        check('R2 total_citations',             rsrows[r2][1], 10099)
        check('R2 verified_total_papers (P1 only, P3 is FALSE)', rsrows[r2][2], 1)
        check('R2 verified_total_citations (P1 = 100)',           rsrows[r2][3], 100)

        # --- Rollback round-trip -------------------------------------------
        exec_file_statements(cur, ROLLBACK_FILE)
        restored = viewdefs(cur, ['v_department_stats', 'v_publication_trends', 'v_researcher_stats'])
        for v in restored:
            check(f'Rollback restores {v} byte-for-byte', restored[v], baseline_old[v])

    finally:
        conn.rollback()
        conn.close()

    print(f'\n=== {passed} passed, {failed} failed ===')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
