-- Rollback for 20261209_researchpaper_excluded.sql.
--
-- Run ONLY after confirming (via apply_non_paper_exclusion_fix.py
-- --revert, or manual review) that no row's exclusion still needs to be
-- revertible -- dropping these columns permanently loses which rows
-- were excluded and why, with no way to recover it afterward. Never
-- touches any other column, and never deletes a "ResearchPaper" row.
ALTER TABLE "ResearchPaper" DROP COLUMN IF EXISTS "ExcludedReason";
ALTER TABLE "ResearchPaper" DROP COLUMN IF EXISTS "ExcludedAt";
