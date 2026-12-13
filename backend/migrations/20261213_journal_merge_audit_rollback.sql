-- Rollback for 20261213_journal_merge_audit.sql.
--
-- Drops the audit table AND the "MergedIntoJournalID" column. Run this
-- ONLY after confirming (via apply_journal_merge.py --revert, or manual
-- review of every row) that no applied merge still needs to be
-- revertible -- dropping "JournalMergeAudit" permanently loses every
-- repointed-paper/moved-ranking/archived-ranking record, and dropping
-- "MergedIntoJournalID" permanently loses the merge-stamp itself, with
-- no way to recover either afterward.
DROP TABLE IF EXISTS "JournalMergeAudit";
ALTER TABLE "Journals" DROP COLUMN IF EXISTS "MergedIntoJournalID";
