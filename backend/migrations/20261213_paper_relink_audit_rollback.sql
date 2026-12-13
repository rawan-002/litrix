-- Rollback for 20261213_paper_relink_audit.sql.
--
-- Drops the audit table ONLY. Run this ONLY after confirming (via
-- apply_paper_relink.py --revert, or manual review of every row) that
-- no applied relink still needs to be revertible -- dropping
-- "PaperRelinkAudit" permanently loses every OldJournalID, with no way
-- to recover it afterward. Never touches "Journals"/"JournalRankings"/
-- "ResearchPaper" -- this tool never deletes a Journals row or its
-- rankings, so there is nothing of theirs to roll back here.
DROP TABLE IF EXISTS "PaperRelinkAudit";
