-- Rollback for 20261225_wos_researcher_id.sql.
--
-- Revert the deployed code FIRST: it reads this column.
-- Permanently removes every ResearcherID that was entered. To keep them, save the
-- result of this query before running the rollback:
--   SELECT "UserID", "TenantID", "WosResearcherID" FROM "Users" WHERE "WosResearcherID" IS NOT NULL;
BEGIN;

ALTER TABLE "Users" DROP CONSTRAINT IF EXISTS "uq_users_tenant_wosresearcherid";
ALTER TABLE "Users" DROP CONSTRAINT IF EXISTS "chk_users_wosresearcherid";
ALTER TABLE "Users" DROP COLUMN IF EXISTS "WosResearcherID";

COMMIT;
