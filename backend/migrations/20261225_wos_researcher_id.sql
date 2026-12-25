-- Web of Science ResearcherID of a member (2026-12-25), for example F-6616-2012.
--
-- Lives on "Users" next to "Scholar_ID", "Orcid_ID" and "Scopus_ID". This is the
-- only copy: never add the same identifier to "Researcher".
--
-- Additive only: no existing column, view or function changes, and no values are
-- loaded. An administrator enters the ID in Users > Edit user.
-- tools/enrich_from_wos.py uses it to find the member among the printed authors.
--
-- Unique inside a tenant; two tenants may hold the same ID.
--
-- Idempotent on re-run. Apply BEFORE deploying the code that reads the column.
BEGIN;

ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "WosResearcherID" VARCHAR(20) NULL;

ALTER TABLE "Users" DROP CONSTRAINT IF EXISTS "chk_users_wosresearcherid";
ALTER TABLE "Users" ADD CONSTRAINT "chk_users_wosresearcherid"
    CHECK ("WosResearcherID" ~ '^[A-Z]{1,3}-[0-9]{4}-[0-9]{4}$');

ALTER TABLE "Users" DROP CONSTRAINT IF EXISTS "uq_users_tenant_wosresearcherid";
ALTER TABLE "Users" ADD CONSTRAINT "uq_users_tenant_wosresearcherid"
    UNIQUE ("TenantID", "WosResearcherID");

COMMIT;
