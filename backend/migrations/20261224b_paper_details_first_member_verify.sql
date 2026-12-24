-- Verification for 20261224b_paper_details_first_member.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. Official papers with a linked member in a current department, but an empty
--    department in the view. expect: 0.
SELECT COUNT(DISTINCT v.paper_id) AS official_papers_without_department
FROM v_paper_details v JOIN "ResearchPaper" rp ON rp."PaperID" = v.paper_id
WHERE rp."AffiliationVerified" = TRUE AND v.department_id IS NULL
  AND EXISTS (SELECT 1 FROM "Authors" a
              JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
              WHERE a."PaperID" = v.paper_id);

-- 2. The papers behind query 1, if any: the first linked member has no current
--    department, but a later member has one. expect: no rows.
SELECT v.paper_id, v.pub_year, v.title, v.first_author_user_id
FROM v_paper_details v JOIN "ResearchPaper" rp ON rp."PaperID" = v.paper_id
WHERE rp."AffiliationVerified" = TRUE AND v.department_id IS NULL
  AND EXISTS (SELECT 1 FROM "Authors" a
              JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = TRUE
              WHERE a."PaperID" = v.paper_id)
ORDER BY v.paper_id;

-- 3. Papers that appear more than once, because the first linked member has two
--    current departments. expect: 0.
SELECT COUNT(*) AS repeated_papers
FROM (SELECT paper_id FROM v_paper_details GROUP BY paper_id HAVING COUNT(*) > 1) x;

-- 4. The columns did not change. expect: 19.
SELECT COUNT(*) AS columns FROM information_schema.columns
WHERE table_schema = 'public' AND table_name = 'v_paper_details';
