-- Verification SELECTs for 20261212_quartile_policy_views.sql.
--
-- Run this BOTH before and after applying the migration (e.g. via
-- tools/run_readonly_sql.py) and diff the two outputs: every row count
-- here must be IDENTICAL before vs after -- this migration only changes
-- what a quartile column COMPUTES, never which rows a view returns or
-- how many. A row-count change of any kind means something besides the
-- intended substitution happened; stop and investigate before trusting
-- the migration.

SELECT 'v_top_papers' AS view_name, count(*) FROM v_top_papers
UNION ALL
SELECT 'v_paper_details', count(*) FROM v_paper_details
UNION ALL
SELECT 'v_department_stats', count(*) FROM v_department_stats
UNION ALL
SELECT 'v_researcher_stats', count(*) FROM v_researcher_stats
UNION ALL
SELECT 'v_publication_trends', count(*) FROM v_publication_trends;

-- The one check that CAN only run AFTER the migration (paper_quartile()
-- is the new choke point, so comparing against it is meaningless before
-- applying): every quartile column the two paper-level views expose must
-- equal paper_quartile() for the same (JournalID, PubYear) -- confirms
-- the substitution was wired correctly, not just that it compiles.

SELECT count(*) AS mismatches_v_top_papers
  FROM v_top_papers tp
  JOIN "ResearchPaper" rp ON rp."PaperID" = tp.paper_id
 WHERE tp.quartile IS DISTINCT FROM paper_quartile(rp."JournalID", rp."PubYear");
-- expect: 0

SELECT count(*) AS mismatches_v_paper_details
  FROM v_paper_details pd
  JOIN "ResearchPaper" rp ON rp."PaperID" = pd.paper_id
 WHERE pd.quartile IS DISTINCT FROM paper_quartile(rp."JournalID", rp."PubYear");
-- expect: 0
