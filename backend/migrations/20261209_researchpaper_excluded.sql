-- Reversible exclusion for non-paper records imported from Google Scholar
-- profiles (committee/editorial-board listings, call-for-papers
-- announcements, reviewer-acknowledgement notices, book front/back
-- matter, a journal/conference's own name scraped in as a "paper"
-- title, IEEE copyright-footer text scraped in as a title, garbled OCR
-- records, erratum/corrigendum notices) -- 2026-12-09.
--
-- "ExcludedReason" IS NULL means "included" (every existing row, and
-- every real paper going forward) -- this is additive and changes the
-- meaning of NOTHING that already reads "ResearchPaper" until each site
-- is updated to add the new filter (tracked separately; see
-- reports/non_paper_scholar_records_audit_2026-12-09.sql's site list).
-- Rows are NEVER deleted -- apply_non_paper_exclusion_fix.py only ever
-- sets/clears these two columns, driven by a human-approved CSV.
ALTER TABLE "ResearchPaper" ADD COLUMN IF NOT EXISTS "ExcludedReason" VARCHAR(60);
ALTER TABLE "ResearchPaper" ADD COLUMN IF NOT EXISTS "ExcludedAt"     TIMESTAMPTZ;

-- Every read site that lists/counts "included" papers filters on
-- "ExcludedReason" IS NULL -- a partial index on the excluded rows
-- themselves (the rare case) keeps that filter cheap without bloating
-- the index with the overwhelming majority of included rows.
CREATE INDEX IF NOT EXISTS "idx_researchpaper_excludedreason"
    ON "ResearchPaper" ("ExcludedReason") WHERE "ExcludedReason" IS NOT NULL;
