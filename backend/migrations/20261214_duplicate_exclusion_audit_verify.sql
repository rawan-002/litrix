-- Verification for 20261214_duplicate_exclusion_audit.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. "ResearchPaper"."DuplicateOfPaperID" exists, nullable, integer.
-- expect: 1 row -- DuplicateOfPaperID, integer, YES.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'ResearchPaper' AND column_name = 'DuplicateOfPaperID';

-- 2. "DuplicateExclusionAudit" exists with exactly the requested columns.
-- expect: 10 rows -- ExclusionAuditID, RunID, SurvivorPaperID, LoserPaperID,
-- InsertedAuthorLinkIds, InsertedExternalAuthorIds, SurvivorCitationsBefore,
-- LoserCitationsAtMerge, LoserExcludedReasonBefore, AppliedAt, RevertedAt.
-- (note: 11 including RevertedAt -- same count style as JournalMergeAudit's
-- own verify file, which lists 9 for 9 real columns.)
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'DuplicateExclusionAudit'
ORDER BY ordinal_position;

-- 3. The 2 FKs to ResearchPaper (Survivor + Loser) and the 1 FK for
-- DuplicateOfPaperID, plus all indexes, exist.
-- expect: 2 FK rows for DuplicateExclusionAudit, 1 FK row for
-- ResearchPaper.DuplicateOfPaperID, and 4 index rows on
-- DuplicateExclusionAudit (runid, loser, unreverted, pkey).
SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'DuplicateExclusionAudit' AND con.contype = 'f';

SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'ResearchPaper' AND con.conname LIKE '%DuplicateOfPaperID%';

SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'DuplicateExclusionAudit';

-- 4. Row count -- expect: 0 immediately after this migration is first
-- applied (no apply_duplicate_exclusion.py run yet); nonzero after.
SELECT COUNT(*) AS duplicateexclusionaudit_row_count FROM "DuplicateExclusionAudit";
