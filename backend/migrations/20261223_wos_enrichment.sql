-- Web of Science enrichment (2026-12-23): full publication dates and one
-- Web of Science record per paper. Written by tools/enrich_from_wos.py.
--
-- Additive only: no existing column, view or function changes. "PubYear" stays
-- the only year used by KPIs, quartiles and reports, and "Indexing" is untouched.
--
-- ResearchPaper."PubDate": the unknown part is stored as 1 and never displayed;
-- "PubDatePrecision" says how much of the date is real. The tool owns only the
-- dates whose "PubDateSource" is wos, crossref-print or crossref-online. It never
-- changes any other source; 'manual' is reserved for a date entered by hand.
--
-- PaperWosRecord."MemberAddresses": [{"user_id", "printed_name", "addresses": [...]}]
-- for the members linked to the paper. For reviewers only: never sent by a public
-- endpoint. No abstracts, emails or full records are stored.
--
-- The foreign key to ResearchPaper has no ON DELETE rule on purpose: deleting a
-- paper that still has a record fails instead of losing the evidence.
--
-- Idempotent on re-run. Apply BEFORE deploying the code that reads these columns.
BEGIN;

ALTER TABLE "ResearchPaper"
    ADD COLUMN IF NOT EXISTS "PubDate"          DATE NULL,
    ADD COLUMN IF NOT EXISTS "PubDatePrecision" VARCHAR(5) NULL,
    ADD COLUMN IF NOT EXISTS "PubDateSource"    VARCHAR(20) NULL;

ALTER TABLE "ResearchPaper" DROP CONSTRAINT IF EXISTS "chk_researchpaper_pubdate";
ALTER TABLE "ResearchPaper" ADD CONSTRAINT "chk_researchpaper_pubdate" CHECK (
    ("PubDate" IS NULL AND "PubDatePrecision" IS NULL AND "PubDateSource" IS NULL)
    OR (
        "PubDate" IS NOT NULL AND "PubDatePrecision" IS NOT NULL AND "PubDateSource" IS NOT NULL
        AND "PubDatePrecision" IN ('year', 'month', 'day')
        AND "PubDateSource" IN ('wos', 'crossref-print', 'crossref-online', 'manual')
        AND ("PubDatePrecision" = 'day' OR EXTRACT(DAY FROM "PubDate") = 1)
        AND ("PubDatePrecision" <> 'year' OR EXTRACT(MONTH FROM "PubDate") = 1)
    )
);

CREATE TABLE IF NOT EXISTS "PaperWosRecord" (
    "RecordID"        SERIAL PRIMARY KEY,
    "TenantID"        INTEGER NOT NULL REFERENCES "Tenant"("TenantID"),
    "PaperID"         INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "WosID"           VARCHAR(40) NOT NULL,
    "IndexNames"      TEXT[] NOT NULL DEFAULT '{}',
    "DocumentType"    VARCHAR(120) NULL,
    "MemberAddresses" JSONB NOT NULL DEFAULT '[]'::jsonb,
    "ExportDate"      DATE NULL,
    "ImportDate"      DATE NOT NULL DEFAULT CURRENT_DATE,
    CONSTRAINT "uq_paperwosrecord_tenant_wosid" UNIQUE ("TenantID", "WosID"),
    CONSTRAINT "uq_paperwosrecord_tenant_paper" UNIQUE ("TenantID", "PaperID")
);

CREATE INDEX IF NOT EXISTS "idx_paperwosrecord_paperid" ON "PaperWosRecord" ("PaperID");

COMMIT;
