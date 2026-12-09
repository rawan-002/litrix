-- Verification for 20261209_researchpaper_excluded.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py.

-- 1. Both columns exist with the right types/nullability.
-- expect: 2 rows, both nullable.
SELECT column_name, data_type, character_maximum_length, is_nullable
FROM information_schema.columns
WHERE table_name = 'ResearchPaper' AND column_name IN ('ExcludedReason', 'ExcludedAt')
ORDER BY column_name;

-- 2. The partial index exists.
-- expect: 1 row, idx_researchpaper_excludedreason.
SELECT indexname, indexdef FROM pg_indexes
WHERE tablename = 'ResearchPaper' AND indexname = 'idx_researchpaper_excludedreason';

-- 3. Row counts -- expect: excluded_count = 0 immediately after this
-- migration is first applied (no apply_non_paper_exclusion_fix.py run
-- yet); nonzero afterward, reasons grouped below.
SELECT COUNT(*) FILTER (WHERE "ExcludedReason" IS NOT NULL) AS excluded_count,
       COUNT(*) FILTER (WHERE "ExcludedReason" IS NULL)     AS included_count
FROM "ResearchPaper";

SELECT "ExcludedReason", COUNT(*)
FROM "ResearchPaper"
WHERE "ExcludedReason" IS NOT NULL
GROUP BY "ExcludedReason"
ORDER BY "ExcludedReason";
