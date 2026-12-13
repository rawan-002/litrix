-- Rollback for 20261212_journal_rename_in_place.sql.
--
-- Drops the audit table AND the "IssnL" column. Run this ONLY after
-- confirming (via apply_journal_rename_in_place.py --revert, or manual
-- review of every row) that no applied rename still needs to be
-- revertible -- dropping "JournalRenameAudit" permanently loses the old
-- names, and dropping "IssnL" permanently loses every stored ISSN-L,
-- with no way to recover either afterward.
DROP TABLE IF EXISTS "JournalRenameAudit";
ALTER TABLE "Journals" DROP COLUMN IF EXISTS "IssnL";
