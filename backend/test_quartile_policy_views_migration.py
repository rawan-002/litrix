"""Integration test for migrations/20261212_quartile_policy_views.sql
against litrix_mt_test.

Builds the "litrix_mt_test view harness": creates v_paper_citations/
v_researcher_h_index (the two views that have no CREATE VIEW anywhere in
the repo -- production/Neon-only, see backend/reports/
neon_only_view_definitions_2026-12-07.sql) plus the 5 target views in
their EXACT pre-quartile-policy form (migrations/
20261212_quartile_policy_views_rollback.sql -- rebased verbatim on the
production dump, so "applying the rollback" IS "recreating the dump's
baseline"), inserts a small fixture dataset tagged [TEST-VIEWS], captures
"BEFORE" results from all 5 views, applies the real forward migration
file, captures "AFTER" results, and asserts:

  1. Every view returns the SAME SET of fixture rows before vs after
     (the migration must never change which rows a view returns, only
     what a quartile column computes).
  2. The quartile-derived values actually CHANGE the way the new policy
     predicts -- not just "still compiles" -- by exploiting a case the
     old LATERAL rule and paper_quartile() must disagree on: the old
     rule picks whichever JournalRankings row sorts first by
     RankingYear DESC NULLS LAST, Source ASC, with NO regard for the
     paper's own PubYear; paper_quartile() looks up the SCImago row for
     the paper's OWN (clamped) PubYear. A journal with a 2026/Scopus/Q4
     row AND separate 2025/SCImago/Q1 and 2020/SCImago/Q3 rows makes the
     old rule return 'Q4' for every paper linked to it regardless of
     PubYear, while the new rule returns 'Q1' for a 2025 paper and 'Q3'
     for a 2020 paper -- a real, visible disagreement, not an
     edge case that happens to coincide.

Fixture data is tagged with MARKER_PREFIX and deleted at the end;
unlike the data, the VIEW DEFINITIONS are deliberately left in the
post-migration (paper_quartile()) state when this script finishes --
that is the whole point of "applying this migration to litrix_mt_test".

Requires migrations/20261212_paper_quartile_function.sql already applied
(for paper_quartile() itself) and migrations/
20261205b_department_attribution_year_rule.sql (for department_for_paper()).

How to run this file:
    cd backend
    python test_quartile_policy_views_migration.py
"""
import os
import sys

import psycopg2

MARKER_PREFIX = '[TEST-VIEWS]'
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

# v_paper_citations / v_researcher_h_index: no CREATE VIEW anywhere else
# in the repo (production/Neon-only) -- current definitions, verbatim
# from analytics/migrations/20261209_paper_citations_exclude_nonpaper.sql
# and reports/neon_only_view_definitions_2026-12-07.sql respectively.
DEPENDENCY_VIEWS_SQL = '''
CREATE OR REPLACE VIEW v_paper_citations AS
 SELECT "PaperID",
    "Title",
    "PubYear",
    "DOI",
    "Source",
    "JournalID",
    "CitationsByYear" AS citations_by_year,
    COALESCE((("RawData_Log" -> 'cited_by'::text) ->> 'value'::text)::integer, ("RawData_Log" ->> 'cited_by_count'::text)::integer, 0) AS citations
   FROM "ResearchPaper" rp
  WHERE rp."ExcludedReason" IS NULL;

CREATE OR REPLACE VIEW v_researcher_h_index AS
 WITH ranked AS (
         SELECT a."UserID",
            pc.citations,
            row_number() OVER (PARTITION BY a."UserID" ORDER BY pc.citations DESC, pc."PaperID") AS rnk
           FROM "Authors" a
             JOIN v_paper_citations pc ON pc."PaperID" = a."PaperID"
        )
 SELECT "UserID",
    COALESCE(max(LEAST(citations, rnk::integer)), 0) AS h_index
   FROM ranked
  GROUP BY "UserID";
'''


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def read_sql(filename):
    with open(os.path.join(BACKEND_DIR, 'migrations', filename), encoding='utf-8') as f:
        return f.read()


# Dependency order for creating all 5 views FROM SCRATCH (litrix_mt_test
# has none of them yet): v_department_stats LEFT JOINs v_researcher_stats,
# so the latter must already exist first. The migration FILES themselves
# don't need this ordering -- on production every view already exists
# before CREATE OR REPLACE runs, so statement order there is irrelevant
# -- this is purely a from-scratch test-harness-bootstrap concern.
VIEW_CREATE_ORDER = (
    'v_top_papers', 'v_paper_details', 'v_researcher_stats',
    'v_publication_trends', 'v_department_stats',
)


def split_view_statements(sql_text):
    """{view_name: 'CREATE OR REPLACE VIEW <name> AS ...;'} by splitting
    on each top-level CREATE OR REPLACE VIEW boundary."""
    marker = 'CREATE OR REPLACE VIEW '
    chunks = sql_text.split(marker)[1:]  # drop the BEGIN; preamble
    out = {}
    for chunk in chunks:
        name = chunk.split(' ', 1)[0]
        out[name] = marker + chunk.rsplit(';', 1)[0].rstrip() + ';'
    return out


def apply_views_in_dependency_order(cur, sql_text):
    statements = split_view_statements(sql_text)
    for name in VIEW_CREATE_ORDER:
        cur.execute(statements[name])


def main():
    conn = raw_conn()
    cur = conn.cursor()
    results = {}
    jid = user_id = dept_id = college_id = p_2020 = p_2025 = None

    try:
        # --- Harness setup: dependency views + original (pre-policy) views ---
        cur.execute(DEPENDENCY_VIEWS_SQL)
        apply_views_in_dependency_order(cur, read_sql('20261212_quartile_policy_views_rollback.sql'))
        conn.commit()

        # --- Fixture data ---
        cur.execute('''INSERT INTO "College" ("CollegeName") VALUES (%s) RETURNING "CollegeID"''',
                    (f'{MARKER_PREFIX} College',))
        college_id = cur.fetchone()[0]

        cur.execute(
            '''INSERT INTO "Department" ("DepartmentName", "CollegeID") VALUES (%s, %s)
               RETURNING "DepartmentID"''',
            (f'{MARKER_PREFIX} Dept', college_id),
        )
        dept_id = cur.fetchone()[0]

        cur.execute(
            '''INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID")
               VALUES (%s, %s, 'Researcher', %s) RETURNING "UserID"''',
            (f'{MARKER_PREFIX}', 'Researcher', f'{MARKER_PREFIX}-U1'),
        )
        user_id = cur.fetchone()[0]
        cur.execute('''INSERT INTO "Researcher" ("UserID") VALUES (%s)''', (user_id,))
        cur.execute(
            '''INSERT INTO "Works_In" ("UserID", "DepartmentID", "StartDate", "IsCurrentPosition")
               VALUES (%s, %s, '2020-01-01', TRUE)''',
            (user_id, dept_id),
        )

        # Journal with a year-sensitive disagreement between the old rule
        # and paper_quartile(): 2026/Scopus sorts first under the OLD
        # LATERAL rule (highest RankingYear, regardless of PubYear) --
        # paper_quartile() ignores it entirely (Source <> 'SCImago').
        cur.execute('''INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"''',
                    (f'{MARKER_PREFIX} Journal',))
        jid = cur.fetchone()[0]
        cur.execute(
            '''INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile")
               VALUES (%s, 2026, 'Scopus', 'Q4'), (%s, 2025, 'SCImago', 'Q1'),
                      (%s, 2020, 'SCImago', 'Q3')''',
            (jid, jid, jid),
        )

        def make_paper(pub_year, suffix):
            cur.execute(
                '''INSERT INTO "ResearchPaper"
                       ("Title", "JournalID", "PubYear", "AffiliationVerified", "ExcludedReason")
                   VALUES (%s, %s, %s, TRUE, NULL) RETURNING "PaperID"''',
                (f'{MARKER_PREFIX} paper {suffix}', jid, pub_year),
            )
            pid = cur.fetchone()[0]
            cur.execute('''INSERT INTO "Authors" ("UserID", "PaperID") VALUES (%s, %s)''',
                        (user_id, pid))
            return pid

        p_2020 = make_paper(2020, '2020')  # OLD: Q4 (via 2026/Scopus). NEW: Q3 (2020/SCImago).
        p_2025 = make_paper(2025, '2025')  # OLD: Q4 (via 2026/Scopus). NEW: Q1 (2025/SCImago).
        conn.commit()

        fixture_paper_ids = (p_2020, p_2025)

        def snapshot():
            cur.execute(
                '''SELECT paper_id, quartile FROM v_top_papers
                    WHERE paper_id = ANY(%s) ORDER BY paper_id''',
                (list(fixture_paper_ids),),
            )
            top_papers = cur.fetchall()

            cur.execute(
                '''SELECT paper_id, quartile FROM v_paper_details
                    WHERE paper_id = ANY(%s) ORDER BY paper_id''',
                (list(fixture_paper_ids),),
            )
            paper_details = cur.fetchall()

            cur.execute(
                '''SELECT total_papers, total_q1_papers FROM v_department_stats
                    WHERE department_id = %s''',
                (dept_id,),
            )
            dept_stats = cur.fetchone()

            cur.execute(
                '''SELECT total_papers, q1_papers FROM v_researcher_stats WHERE user_id = %s''',
                (user_id,),
            )
            researcher_stats = cur.fetchone()

            cur.execute(
                '''SELECT year, q1_papers FROM v_publication_trends
                    WHERE department_id = %s ORDER BY year''',
                (dept_id,),
            )
            pub_trends = cur.fetchall()

            return {
                'top_papers': top_papers, 'paper_details': paper_details,
                'dept_stats': dept_stats, 'researcher_stats': researcher_stats,
                'pub_trends': pub_trends,
            }

        before = snapshot()

        # --- Apply the real forward migration ---
        apply_views_in_dependency_order(cur, read_sql('20261212_quartile_policy_views.sql'))
        conn.commit()

        after = snapshot()

        # --- Assertions ---
        results['t1_row_sets_unchanged_top_papers'] = (
            [r[0] for r in before['top_papers']] == [r[0] for r in after['top_papers']]
        )
        results['t2_row_sets_unchanged_paper_details'] = (
            [r[0] for r in before['paper_details']] == [r[0] for r in after['paper_details']]
        )
        results['t3_row_sets_unchanged_pub_trends'] = (
            [r[0] for r in before['pub_trends']] == [r[0] for r in after['pub_trends']]
        )

        before_top = dict(before['top_papers'])
        after_top = dict(after['top_papers'])
        results['t4_old_rule_ignored_pubyear_both_q4'] = (
            before_top[p_2020] == 'Q4' and before_top[p_2025] == 'Q4'
        )
        results['t5_new_rule_is_pubyear_sensitive'] = (
            after_top[p_2020] == 'Q3' and after_top[p_2025] == 'Q1'
        )

        before_pd = dict(before['paper_details'])
        after_pd = dict(after['paper_details'])
        results['t6_paper_details_matches_top_papers_before'] = (before_pd == before_top)
        results['t7_paper_details_matches_top_papers_after'] = (after_pd == after_top)

        results['t8_dept_q1_count_increases_by_one'] = (
            before['dept_stats'][1] == 0 and after['dept_stats'][1] == 1
            and before['dept_stats'][0] == after['dept_stats'][0] == 2
        )
        results['t9_researcher_q1_count_increases_by_one'] = (
            before['researcher_stats'][1] == 0 and after['researcher_stats'][1] == 1
            and before['researcher_stats'][0] == after['researcher_stats'][0] == 2
        )

        before_trends = dict(before['pub_trends'])
        after_trends = dict(after['pub_trends'])
        results['t10_pub_trends_2025_q1_increases_by_one'] = (
            before_trends.get(2025, 0) == 0 and after_trends.get(2025, 0) == 1
        )
        results['t11_pub_trends_2020_q1_stays_zero'] = (
            before_trends.get(2020, 0) == 0 and after_trends.get(2020, 0) == 0
        )

        # Cross-check against paper_quartile() directly -- the migration's
        # own intent, independent of this test's hand-computed expectations.
        cur.execute('SELECT paper_quartile(%s, 2020), paper_quartile(%s, 2025)', (jid, jid))
        pq_2020, pq_2025 = cur.fetchone()
        results['t12_matches_paper_quartile_function_directly'] = (
            after_top[p_2020] == pq_2020 and after_top[p_2025] == pq_2025
        )

    finally:
        # Clean up fixture DATA only -- the view definitions stay in the
        # post-migration state, which is the intended end state. Clear
        # any aborted-transaction state first (e.g. a failed CREATE VIEW
        # above) so the cleanup deletes themselves can still run.
        conn.rollback()
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', ([p_2020, p_2025],))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "JournalID" = %s', (jid,))
        cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = %s', (jid,))
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = %s', (jid,))
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = %s', (user_id,))
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = %s', (user_id,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = %s', (user_id,))
        cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = %s', (dept_id,))
        cur.execute('DELETE FROM "College" WHERE "CollegeID" = %s', (college_id,))
        conn.commit()
        cur.close()
        conn.close()

    all_passed = all(results.values())
    for name, passed in results.items():
        print(f'{"PASS" if passed else "FAIL"}: {name}')
    print()
    print('ALL PASSED' if all_passed else 'SOME FAILED')
    sys.exit(0 if all_passed else 1)


if __name__ == '__main__':
    main()
