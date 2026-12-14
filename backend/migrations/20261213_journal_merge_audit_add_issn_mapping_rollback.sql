-- Rollback for 20261213_journal_merge_audit_add_issn_mapping.sql.
--
-- Run this ONLY after confirming (via apply_journal_merge.py --revert, or
-- manual review) that no applied merge still needs its ISSN_Mapping
-- repoints to be revertible -- dropping this column permanently loses
-- that record, with no way to recover it afterward.
ALTER TABLE "JournalMergeAudit" DROP COLUMN IF EXISTS "RepointedIssnMappings";
