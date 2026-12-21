-- Rollback for 20261221b_normalize_academic_rank_labels.sql.
--
-- Restores every rank this migration changed back to its OLD (English)
-- value, using the migration's own ChangedByUserID IS NULL history rows
-- as the source of truth -- safe to run even if other, unrelated rank
-- changes (via the admin rank-change endpoint) happened afterward, since
-- those wrote their OWN ChangedByUserID-set rows and are left untouched.
-- Run this ONLY if nothing has since changed that same AcademicRank value
-- again (check "ResearcherRankHistory" for a later row on the same
-- UserID first) -- this restores the OldRank unconditionally, with no
-- re-check against the current value.
BEGIN;

UPDATE "Researcher" r
SET "AcademicRank" = h."OldRank"
FROM "ResearcherRankHistory" h
WHERE h."UserID" = r."UserID"
  AND h."ChangedByUserID" IS NULL
  AND h."NewRank" = r."AcademicRank";

DELETE FROM "ResearcherRankHistory"
WHERE "ChangedByUserID" IS NULL;

COMMIT;
