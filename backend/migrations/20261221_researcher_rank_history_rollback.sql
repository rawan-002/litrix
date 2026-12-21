-- Rollback for 20261221_researcher_rank_history.sql.
--
-- Drops the history table ONLY -- run this ONLY if
-- 20261221b_normalize_academic_rank_labels.sql has NOT been applied yet
-- (or its own rollback already ran first); dropping this table while the
-- data-fix migration's rows still reference it loses that audit trail
-- permanently. Never touches "Researcher"."AcademicRank" itself -- this
-- only removes the HISTORY of changes, not any live rank value.
DROP TABLE IF EXISTS "ResearcherRankHistory";
