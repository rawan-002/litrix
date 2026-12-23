-- Verification for 20261223_wos_enrichment.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. The three new columns. expect: 3 rows, all nullable.
SELECT column_name, data_type, character_maximum_length, is_nullable
FROM information_schema.columns
WHERE table_name = 'ResearchPaper' AND column_name IN ('PubDate', 'PubDatePrecision', 'PubDateSource')
ORDER BY column_name;

-- 2. The check constraint. expect: 1 row that lists wos, crossref-print, crossref-online and manual.
SELECT conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conname = 'chk_researchpaper_pubdate';

-- 3. The record table. expect: 9 rows.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'PaperWosRecord' ORDER BY ordinal_position;

-- 4. Its constraints. expect: 1 primary key, 2 unique, 2 foreign keys, no ON DELETE rule.
SELECT con.conname, con.contype, pg_get_constraintdef(con.oid) AS definition
FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid
WHERE rel.relname = 'PaperWosRecord' AND con.contype IN ('p', 'u', 'f') ORDER BY con.conname;

-- 5. Row counts. expect: 0 and 0 right after the migration; more after enrich_from_wos.py --apply.
SELECT (SELECT COUNT(*) FROM "PaperWosRecord") AS wos_records,
       (SELECT COUNT(*) FROM "ResearchPaper" WHERE "PubDate" IS NOT NULL) AS papers_with_date;

-- 6. Dates whose year disagrees with "PubYear". expect: 0. The site shows "PubYear" for them.
SELECT COUNT(*) AS date_year_mismatches FROM "ResearchPaper"
WHERE "PubDate" IS NOT NULL AND EXTRACT(YEAR FROM "PubDate") IS DISTINCT FROM "PubYear";
