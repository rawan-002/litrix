-- Rollback for 20261213_scimago_import_audit_matched_issn.sql.
-- Destructive: drops the "MatchedIssn" values recorded by every
-- import_scimago_rankings.py run since this column was added. Only run
-- this if you deliberately want to lose that traceability.

BEGIN;

ALTER TABLE "ScimagoImportAudit"
    DROP COLUMN IF EXISTS "MatchedIssn";

COMMIT;
