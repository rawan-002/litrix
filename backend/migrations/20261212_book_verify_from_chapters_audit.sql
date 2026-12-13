-- Audit trail for apply_book_verify_from_chapters.py (2026-12-12): one row
-- per ResearchPaper BOOK record whose "AffiliationVerified" is set to TRUE
-- (and "VerificationSource" to 'derived-from-chapters') because its own
-- TRUE, already-verified chapters share an identical author set -- the
-- book's own landing page carries no affiliation data to verify directly
-- (the SCADA Security / PaperID 5593 situation that motivated this fix).
-- Lets any single verification be reviewed and reverted individually,
-- independent of the JSONL run log -- same pattern as "WrongDoiAudit"
-- (migrations/20261208_wrong_doi_audit.sql).
CREATE TABLE IF NOT EXISTS "BookVerifyFromChaptersAudit" (
    "BookVerifyAuditID"           SERIAL PRIMARY KEY,
    "PaperID"                     INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "BasisChapterPaperIDs"        VARCHAR(500) NOT NULL,
    "SharedAuthorUserIDs"         VARCHAR(500) NOT NULL,
    "AppliedAt"                   TIMESTAMPTZ NOT NULL DEFAULT now(),
    "AuditRunFile"                VARCHAR(500) NOT NULL,
    "PreviousAffiliationVerified" BOOLEAN,
    "PreviousVerificationSource"  VARCHAR(100),
    "RevertedAt"                  TIMESTAMPTZ
);

-- apply_book_verify_from_chapters.py --revert looks up unreverted rows,
-- optionally by PaperID -- both lookups should stay index-backed as the
-- table grows.
CREATE INDEX IF NOT EXISTS "idx_bookverifyfromchaptersaudit_paperid" ON "BookVerifyFromChaptersAudit" ("PaperID");
CREATE INDEX IF NOT EXISTS "idx_bookverifyfromchaptersaudit_unreverted" ON "BookVerifyFromChaptersAudit" ("RevertedAt")
    WHERE "RevertedAt" IS NULL;
