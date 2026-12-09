-- Read-only. Confirms v_paper_citations picked up the exclusion and
-- v_researcher_h_index (unchanged, inherits via the join) reflects it.

-- 1. No row for an excluded PaperID should survive in v_paper_citations.
SELECT vpc."PaperID"
  FROM v_paper_citations vpc
  JOIN "ResearchPaper" rp ON rp."PaperID" = vpc."PaperID"
 WHERE rp."ExcludedReason" IS NOT NULL;  -- expect ZERO rows

-- 2. Row-count delta: how many ResearchPaper rows disappeared from
--    v_paper_citations due to the exclusion (0 until ExcludedReason is
--    actually backfilled by apply_non_paper_exclusion_fix.py).
SELECT
    (SELECT COUNT(*) FROM "ResearchPaper") AS researchpaper_total,
    (SELECT COUNT(*) FROM v_paper_citations) AS v_paper_citations_total,
    (SELECT COUNT(*) FROM "ResearchPaper" WHERE "ExcludedReason" IS NOT NULL) AS excluded_total;

-- 3. Definition round-trips through pg_get_viewdef (confirms CREATE OR
--    REPLACE succeeded and didn't silently no-op).
SELECT 'v_paper_citations' AS view_name, pg_get_viewdef('v_paper_citations'::regclass, true) AS definition
UNION ALL
SELECT 'v_researcher_h_index', pg_get_viewdef('v_researcher_h_index'::regclass, true);
