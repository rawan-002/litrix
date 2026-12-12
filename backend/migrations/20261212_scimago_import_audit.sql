-- Audit table backing import_scimago_rankings.py's --revert.
--
-- Deliberately NOT adding a UNIQUE("JournalID","RankingYear","Source")
-- constraint on "JournalRankings" here: this migration must be safe to run
-- on production, and this repo has no way to confirm production doesn't
-- already carry pre-existing duplicate (JournalID, RankingYear, Source)
-- rows from the older scimago_import.py / enrich_quartiles.py /
-- scopus_attribution_fix.py writers, which would make such a constraint
-- fail to apply. Idempotency ("no duplicate (JournalID, RankingYear,
-- Source)") is enforced entirely in import_scimago_rankings.py's own apply
-- step instead, via a SELECT-before-INSERT check.
--
-- Idempotent on re-run: CREATE TABLE IF NOT EXISTS + IF NOT EXISTS indexes.

BEGIN;

CREATE TABLE IF NOT EXISTS "ScimagoImportAudit" (
    "ImportAuditID" SERIAL PRIMARY KEY,
    "RankingID" INT NOT NULL REFERENCES "JournalRankings"("RankingID") ON DELETE CASCADE,
    "RunID" VARCHAR(64) NOT NULL,
    "ImportedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
    "RevertedAt" TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS "idx_scimago_import_audit_runid"
    ON "ScimagoImportAudit" ("RunID");

CREATE INDEX IF NOT EXISTS "idx_scimago_import_audit_rankingid"
    ON "ScimagoImportAudit" ("RankingID");

COMMIT;
