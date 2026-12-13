-- Verification for 20261212_journal_rename_in_place.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. "Journals"."IssnL" exists, nullable.
-- expect: 1 row -- IssnL, character varying, YES.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'Journals' AND column_name = 'IssnL';

-- 2. "JournalRenameAudit" exists with exactly the requested columns.
-- expect: 9 rows -- RenameAuditID, JournalID, OldName, NewName,
-- OldIssnL, NewIssnL, AppliedAt, AuditRunFile, RevertedAt.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'JournalRenameAudit'
ORDER BY ordinal_position;

-- 3. The FK to Journals and both indexes exist.
-- expect: 1 FK row ("JournalID" -> "Journals") and 2 index rows
-- (idx_journalrenameaudit_journalid, idx_journalrenameaudit_unreverted).
SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'JournalRenameAudit' AND con.contype = 'f';

SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'JournalRenameAudit';

-- 4. Row count -- expect: 0 immediately after this migration is first
-- applied (no apply_journal_rename_in_place.py run yet); nonzero after.
SELECT COUNT(*) AS journalrenameaudit_row_count FROM "JournalRenameAudit";
