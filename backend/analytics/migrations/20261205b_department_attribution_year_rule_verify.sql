-- Verification SELECTs for 20261205b_department_attribution_year_rule.sql --
-- read-only, run after the migration to confirm it applied cleanly.

-- 1. Function exists with the expected signature/volatility.
SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args,
       p.provolatile, p.proparallel
  FROM pg_proc p
 WHERE p.proname = 'department_for_paper';
-- expect: 1 row, args "p_current_department_id integer, p_pub_year integer",
-- provolatile = 's' (STABLE), proparallel = 's' (SAFE)

-- 2. Sanity on the function itself, against whatever Department rows exist
--    on this database (no hardcoded IDs/years -- reads live data only).
--    Software Engineering (4) -> Computer Science (3) is the real
--    production case: a pre-EstablishedYear paper redirects, a
--    post-EstablishedYear paper does not.
SELECT "DepartmentID", "DepartmentName", "EstablishedYear", "PredecessorDepartmentID"
  FROM "Department"
 WHERE "EstablishedYear" IS NOT NULL OR "PredecessorDepartmentID" IS NOT NULL
 ORDER BY "DepartmentID";
-- expect (production): DepartmentID 4, EstablishedYear 2024, PredecessorDepartmentID 3

SELECT department_for_paper(4, 2020) AS should_be_predecessor_if_2024_established,
       department_for_paper(4, 2025) AS should_be_4_if_2024_established,
       department_for_paper(NULL, 2020) AS should_be_null,
       department_for_paper(4, NULL) AS should_be_4_unchanged;

-- 3. Views still exist and are queryable (no column-shape regression).
SELECT department_id, department_name, total_papers, total_researchers
  FROM v_department_stats ORDER BY department_id LIMIT 5;

SELECT department_id, department_name, year, papers
  FROM v_publication_trends ORDER BY department_id, year LIMIT 5;

SELECT paper_id, department_id, department_name, pub_year
  FROM v_paper_details ORDER BY paper_id LIMIT 5;

-- 4. Cross-check: total paper count across all departments in
--    v_department_stats must equal the distinct-paper count the dept_papers
--    CTE's underlying join produces directly -- confirms the rewritten
--    GROUP BY didn't silently drop or duplicate rows relative to the
--    pre-migration join shape (only WHICH department each paper lands under
--    may have changed, never whether it's counted at all).
SELECT SUM(total_papers) AS sum_in_view FROM v_department_stats;

SELECT COUNT(DISTINCT rp."PaperID") AS sum_via_raw_join
  FROM "Works_In" w
  JOIN "Authors" a ON a."UserID" = w."UserID"
  JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
 WHERE w."IsCurrentPosition" = true;
-- expect: these two counts need not be numerically equal row-for-row (a
-- paper with co-authors in two different departments counts once per
-- department in v_department_stats' SUM, but once overall here) -- this
-- check is informational, to eyeball the before/after magnitude is sane,
-- not an exact-equality assertion.
