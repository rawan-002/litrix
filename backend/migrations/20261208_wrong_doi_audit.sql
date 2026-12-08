-- Audit trail for the DOI-identity data fix (2026-12-08): one row per
-- ResearchPaper whose stored DOI is removed by apply_wrong_doi_fix.py
-- because the network audit (audit_doi_identity_network.py) found it
-- Verdict='BOTH' -- both year-mismatched AND zero whole-author-list
-- overlap against OpenAlex's real record for that DOI (the only verdict
-- strict enough to act on without human review; see that script's own
-- module docstring for why YEAR_MISMATCH/NO_AUTHOR_OVERLAP alone are
-- NOT acted on automatically). Lets any single removal be reviewed and
-- reverted individually, independent of the JSONL run log.
CREATE TABLE IF NOT EXISTS "WrongDoiAudit" (
    "WrongDoiAuditID"             SERIAL PRIMARY KEY,
    "PaperID"                     INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "WrongDoi"                    VARCHAR(255) NOT NULL,
    "Verdict"                     VARCHAR(40) NOT NULL,
    "DetectedAt"                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    "AuditRunFile"                VARCHAR(500) NOT NULL,
    "PreviousAffiliationVerified" BOOLEAN,
    "PreviousVerificationSource"  VARCHAR(100),
    "RevertedAt"                  TIMESTAMPTZ
);

-- apply_wrong_doi_fix.py --revert looks up unreverted rows, optionally by
-- PaperID -- both lookups should stay index-backed as the table grows.
CREATE INDEX IF NOT EXISTS "idx_wrongdoiaudit_paperid" ON "WrongDoiAudit" ("PaperID");
CREATE INDEX IF NOT EXISTS "idx_wrongdoiaudit_unreverted" ON "WrongDoiAudit" ("RevertedAt")
    WHERE "RevertedAt" IS NULL;
