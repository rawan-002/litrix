-- Rollback for 20261212_scimago_import_audit.sql.
-- Destructive: drops the audit table outright, losing revert history for
-- any import_scimago_rankings.py run. Only run this after reverting (or
-- deliberately keeping) every run you care about.

BEGIN;

DROP TABLE IF EXISTS "ScimagoImportAudit";

COMMIT;
