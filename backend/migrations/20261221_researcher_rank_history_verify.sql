-- Verification for 20261221_researcher_rank_history.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. "ResearcherRankHistory" exists with exactly the requested columns.
-- expect: 8 rows -- HistoryID, TenantID, UserID, OldRank, NewRank,
-- EffectiveDate, ChangedByUserID, ChangedAt.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'ResearcherRankHistory'
ORDER BY ordinal_position;

-- 2. The 3 FKs (UserID, ChangedByUserID -> Users; TenantID -> Tenant) and
-- both indexes exist.
SELECT con.conname, con.contype
FROM pg_constraint con
JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'ResearcherRankHistory' AND con.contype = 'f';

SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'ResearcherRankHistory';

-- 3. Row count -- expect: 0 immediately after this migration is first
-- applied (no rank change yet); nonzero after.
SELECT COUNT(*) AS researcherrankhistory_row_count FROM "ResearcherRankHistory";
