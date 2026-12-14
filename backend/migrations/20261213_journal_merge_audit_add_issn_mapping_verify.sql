-- Verification for 20261213_journal_merge_audit_add_issn_mapping.sql --
-- read-only. Run via tools/run_readonly_sql.py.

-- 1. "JournalMergeAudit"."RepointedIssnMappings" exists, NOT NULL, jsonb,
-- default '[]'.
-- expect: 1 row -- RepointedIssnMappings, jsonb, NO, '[]'::jsonb.
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 'JournalMergeAudit' AND column_name = 'RepointedIssnMappings';

-- 2. Every existing row defaulted to an empty array (no NULLs slipped in
-- despite the NOT NULL DEFAULT).
-- expect: rows_with_null = 0.
SELECT COUNT(*) FILTER (WHERE "RepointedIssnMappings" IS NULL) AS rows_with_null,
       COUNT(*) AS total_rows
FROM "JournalMergeAudit";
