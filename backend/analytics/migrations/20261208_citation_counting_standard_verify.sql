-- Verification SELECTs for 20261208_citation_counting_standard.sql --
-- read-only, run after the migration to confirm it applied cleanly.
-- Multi-statement -- run via tools/run_readonly_sql.py, not the Neon
-- SQL editor (which only shows the first statement's result).

-- 1. All three views are still queryable and have the expected columns.
SELECT department_id, department_name, total_papers, total_citations, total_q1_papers,
       total_researchers, avg_h_index
  FROM v_department_stats ORDER BY department_id;
-- expect: same row count/department set as before the migration; total_papers/
-- total_citations/total_q1_papers now LOWER than pre-migration for any
-- department that had unverified papers or double-counted citations;
-- total_researchers/avg_h_index unchanged.

SELECT department_id, department_name, year, papers, citations, q1_papers
  FROM v_publication_trends ORDER BY department_id, year LIMIT 20;

SELECT user_id, full_name_en, total_papers, total_citations, avg_citations_per_paper,
       q1_papers, verified_total_papers, verified_total_citations
  FROM v_researcher_stats ORDER BY user_id LIMIT 20;
-- expect: verified_total_papers <= total_papers and verified_total_citations
-- <= total_citations for every row (verified is always a subset).

-- 2. Per-department corrected totals, straight from the new views, should
--    now equal the audit's hand-computed "corrected" numbers from
--    citation_counting_audit_2026-12-07_department_totals.sql's STEP 1
--    (confirmed against production on 2026-12-07: CS 814/18,733/204,
--    IT 198/5,477/49, NS 70/811/13, SE 76/979/29).
SELECT department_id, department_name, total_papers, total_citations, total_q1_papers
  FROM v_department_stats
 WHERE department_name IN ('Computer Science', 'Information Technology', 'Network Systems', 'Software Engineering')
 ORDER BY department_name;

-- 3. University-wide sum across v_department_stats' new total_citations
--    must be <= the pre-migration sum (it can only shrink or stay equal --
--    verified-only + per-paper-dedup never adds citations that weren't
--    already counted somewhere).
SELECT SUM(total_papers) AS university_papers_sum,
       SUM(total_citations) AS university_citations_sum,
       SUM(total_q1_papers) AS university_q1_sum
  FROM v_department_stats;
-- expect: university_papers_sum = 1091, university_citations_sum = 23584,
-- university_q1_sum = 284 (the audit's confirmed university total, each
-- paper counted once).

-- 4. No NULL "AffiliationVerified" or FALSE row can have contributed to
--    total_citations -- spot-check by independently recomputing one
--    department's citations the long way and comparing to the view.
WITH independent AS (
    SELECT DISTINCT
           department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
           rp."PaperID",
           pc.citations
      FROM "Works_In" w
      JOIN "Authors" a ON a."UserID" = w."UserID"
      JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
      JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
     WHERE w."IsCurrentPosition" = true
       AND rp."AffiliationVerified" = TRUE
)
SELECT department_id, COALESCE(SUM(citations), 0) AS independent_total_citations
  FROM independent
 GROUP BY department_id
 ORDER BY department_id;
-- expect: byte-for-byte equal to v_department_stats.total_citations per
-- department (statement 1's output) -- this independent recomputation is
-- the exact same logic the view now runs, written out again from scratch
-- to catch a transcription error in the view body itself.

-- 5. v_researcher_stats.total_citations must have shrunk or stayed equal
--    for every researcher relative to pre-migration (the JournalRankings
--    fan-out could only inflate it, never deflate it) -- spot-check the
--    five researchers with the highest total_citations today.
SELECT user_id, full_name_en, total_papers, total_citations, avg_citations_per_paper
  FROM v_researcher_stats
 ORDER BY total_citations DESC
 LIMIT 5;
-- expect: no researcher's avg_citations_per_paper is wildly out of line with
-- total_citations / total_papers (confirms the division itself, not just
-- the sum, survived the CTE restructuring).
