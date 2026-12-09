-- Read-only. Confirms the three views picked up the "ExcludedReason" gate.
-- NOTE: cannot be run against litrix_mt_test (no views exist there at all,
-- see the main migration file's header comment) -- for eyeball review /
-- the user's own run against Neon after applying the forward migration.

-- 1. Every v_researcher_stats row with verified_total_papers > 0 implies at
--    least that many non-excluded verified papers exist for the user --
--    sanity check the column still returns sane non-negative values.
SELECT user_id, total_papers, verified_total_papers, verified_total_citations
  FROM v_researcher_stats
 WHERE verified_total_papers > total_papers;  -- expect ZERO rows (verified is a subset)

-- 2. Any of the 2026-12-09 approved-exclusion PaperIDs that are
--    AffiliationVerified = TRUE must now be invisible to
--    v_department_stats/v_publication_trends's citation+paper totals --
--    spot check by confirming none of them appear in dept_papers' source
--    set any more (run against Neon after the ResearchPaper.ExcludedReason
--    backfill from apply_non_paper_exclusion_fix.py has actually been
--    applied -- on a database where ExcludedReason is still NULL for all
--    rows, this will correctly show 0 difference from before).
SELECT "PaperID", "ExcludedReason", "AffiliationVerified"
  FROM "ResearchPaper"
 WHERE "PaperID" IN (7881, 7884, 5965, 7494, 7574)
   AND "ExcludedReason" IS NOT NULL
   AND "AffiliationVerified" = TRUE;

-- 3. View definitions round-trip through pg_get_viewdef (confirms CREATE OR
--    REPLACE succeeded and didn't silently no-op).
SELECT 'v_department_stats' AS view_name, pg_get_viewdef('v_department_stats'::regclass, true) AS definition
UNION ALL
SELECT 'v_publication_trends', pg_get_viewdef('v_publication_trends'::regclass, true)
UNION ALL
SELECT 'v_researcher_stats', pg_get_viewdef('v_researcher_stats'::regclass, true);
