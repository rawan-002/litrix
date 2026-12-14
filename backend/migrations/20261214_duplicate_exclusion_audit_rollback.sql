-- Rollback for 20261214_duplicate_exclusion_audit.sql.
--
-- Drops the audit table AND the "DuplicateOfPaperID" column. Run this
-- ONLY after confirming (via apply_duplicate_exclusion.py --revert, or
-- manual review of every row) that no applied exclusion still needs to
-- be revertible -- dropping "DuplicateExclusionAudit" permanently loses
-- every repointed-author/inserted-external-author/citations-before
-- record, and dropping "DuplicateOfPaperID" permanently loses the
-- exclusion-pointer itself, with no way to recover either afterward.
-- "ExcludedReason"='duplicate' on any loser row is NOT cleared here --
-- that is the pre-existing, already-shared column; clear it explicitly
-- first if that is also intended.
DROP TABLE IF EXISTS "DuplicateExclusionAudit";
ALTER TABLE "ResearchPaper" DROP COLUMN IF EXISTS "DuplicateOfPaperID";
