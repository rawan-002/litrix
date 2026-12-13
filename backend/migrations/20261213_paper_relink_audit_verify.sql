-- Verification for 20261213_paper_relink_audit.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. "PaperRelinkAudit" exists with exactly the requested columns.
-- expect: 8 rows -- RelinkAuditID, RunID, PaperID, OldJournalID,
-- NewJournalID, CreatedNewJournal, AppliedAt, RevertedAt.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'PaperRelinkAudit'
ORDER BY ordinal_position;

-- 2. The 2 FKs (PaperID -> ResearchPaper, NewJournalID -> Journals) and
-- all 3 indexes exist.
SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'PaperRelinkAudit' AND con.contype = 'f';

SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'PaperRelinkAudit';

-- 3. Row count -- expect: 0 immediately after this migration is first
-- applied (no apply_paper_relink.py run yet); nonzero after.
SELECT COUNT(*) AS paperrelinkaudit_row_count FROM "PaperRelinkAudit";
