-- Verification for 20261213_journal_merge_audit.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. "Journals"."MergedIntoJournalID" exists, nullable, references Journals.
-- expect: 1 row -- MergedIntoJournalID, integer, YES.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'Journals' AND column_name = 'MergedIntoJournalID';

-- 2. "JournalMergeAudit" exists with exactly the requested columns.
-- expect: 9 rows -- MergeAuditID, RunID, MemberJournalID, SurvivorJournalID,
-- RepointedPaperIds, MovedRankingIds, ArchivedRankings, AppliedAt, RevertedAt.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'JournalMergeAudit'
ORDER BY ordinal_position;

-- 3. The 2 FKs to Journals and both indexes exist.
-- expect: 2 FK rows ("MemberJournalID"/"SurvivorJournalID" -> "Journals")
-- and 3 index rows (runid, member, unreverted).
SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'JournalMergeAudit' AND con.contype = 'f';

SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'JournalMergeAudit';

-- 4. Row count -- expect: 0 immediately after this migration is first
-- applied (no apply_journal_merge.py run yet); nonzero after.
SELECT COUNT(*) AS journalmergeaudit_row_count FROM "JournalMergeAudit";
