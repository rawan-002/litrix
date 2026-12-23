-- Rollback for 20261223_wos_enrichment.sql.
--
-- Revert the deployed code FIRST: it reads these columns and this table.
-- Permanently removes the stored publication dates and Web of Science records.
-- tools/enrich_from_wos.py can rebuild them, except dates whose source is
-- 'manual'. "PubYear", "Indexing" and every other column are untouched.
BEGIN;

DROP TABLE IF EXISTS "PaperWosRecord";

ALTER TABLE "ResearchPaper" DROP CONSTRAINT IF EXISTS "chk_researchpaper_pubdate";
ALTER TABLE "ResearchPaper"
    DROP COLUMN IF EXISTS "PubDate",
    DROP COLUMN IF EXISTS "PubDatePrecision",
    DROP COLUMN IF EXISTS "PubDateSource";

COMMIT;
