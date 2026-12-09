-- Read-only. Confirms v_top_papers/v_paper_details picked up the
-- exclusion, and that v_paper_details' department attribution/venue_type
-- still match the production-rebased logic (department_for_paper() year
-- rule, COALESCE(rp."VenueType", j."VenueType")) rather than silently
-- reverting to the repo's pre-2026-12-09 drifted text.

-- 1. No excluded PaperID should survive in either view.
SELECT 'v_top_papers' AS view_name, vt.paper_id
  FROM v_top_papers vt
  JOIN "ResearchPaper" rp ON rp."PaperID" = vt.paper_id
 WHERE rp."ExcludedReason" IS NOT NULL
UNION ALL
SELECT 'v_paper_details', vd.paper_id
  FROM v_paper_details vd
  JOIN "ResearchPaper" rp ON rp."PaperID" = vd.paper_id
 WHERE rp."ExcludedReason" IS NOT NULL;
-- expect ZERO rows

-- 2. venue_type still prefers rp."VenueType" over the journal's, and a
--    paper with neither set surfaces NULL (not silently misclassified).
SELECT paper_id, venue_type
  FROM v_paper_details
 WHERE paper_id IN (
     SELECT "PaperID" FROM "ResearchPaper" ORDER BY "PaperID" LIMIT 5
 );

-- 3. Definitions round-trip through pg_get_viewdef.
SELECT 'v_top_papers' AS view_name, pg_get_viewdef('v_top_papers'::regclass, true) AS definition
UNION ALL
SELECT 'v_paper_details', pg_get_viewdef('v_paper_details'::regclass, true);
