-- Verification for 20261208_wrong_doi_audit.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. The table exists with exactly the requested columns.
-- expect: 9 rows -- WrongDoiAuditID, PaperID, WrongDoi, Verdict,
-- DetectedAt, AuditRunFile, PreviousAffiliationVerified,
-- PreviousVerificationSource, RevertedAt.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'WrongDoiAudit'
ORDER BY ordinal_position;

-- 2. The FK to ResearchPaper and both indexes exist.
-- expect: 1 FK row ("PaperID" -> "ResearchPaper") and 2 index rows
-- (idx_wrongdoiaudit_paperid, idx_wrongdoiaudit_unreverted).
SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'WrongDoiAudit' AND con.contype = 'f';

SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'WrongDoiAudit';

-- 3. Row count -- expect: 0 immediately after this migration is first
-- applied (no apply_wrong_doi_fix.py run yet); nonzero afterward.
SELECT COUNT(*) AS wrongdoiaudit_row_count FROM "WrongDoiAudit";
