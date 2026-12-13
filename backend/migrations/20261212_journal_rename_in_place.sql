-- Support for apply_journal_rename_in_place.py (2026-12-12): renames a
-- "Journals" row in place to its clean venue name (never touches
-- ResearchPaper."JournalID" or "JournalRankings" -- those stay pointed
-- at the same JournalID, just now carrying the cleaned-up name) and
-- stores the ISSN-L alongside it. No existing column held an ISSN-L
-- ("ISSN_Print"/"ISSN_Online" are the two Scopus/Crossref-style ISSNs
-- already on the row, a different thing); nullable since many rename
-- proposals have no ISSN-L (conference proceedings mostly).
ALTER TABLE "Journals" ADD COLUMN IF NOT EXISTS "IssnL" VARCHAR(20);

-- Audit trail: one row per applied rename, holding the OLD name/IssnL
-- so --revert can restore it exactly, independent of the JSONL run log.
CREATE TABLE IF NOT EXISTS "JournalRenameAudit" (
    "RenameAuditID" SERIAL PRIMARY KEY,
    "JournalID"     INTEGER NOT NULL REFERENCES "Journals"("JournalID"),
    "OldName"       VARCHAR(500) NOT NULL,
    "NewName"       VARCHAR(500) NOT NULL,
    "OldIssnL"      VARCHAR(20),
    "NewIssnL"      VARCHAR(20),
    "AppliedAt"     TIMESTAMPTZ NOT NULL DEFAULT now(),
    "AuditRunFile"  VARCHAR(500) NOT NULL,
    "RevertedAt"    TIMESTAMPTZ
);

-- apply_journal_rename_in_place.py --revert looks up unreverted rows,
-- optionally by JournalID -- both lookups should stay index-backed.
CREATE INDEX IF NOT EXISTS "idx_journalrenameaudit_journalid" ON "JournalRenameAudit" ("JournalID");
CREATE INDEX IF NOT EXISTS "idx_journalrenameaudit_unreverted" ON "JournalRenameAudit" ("RevertedAt")
    WHERE "RevertedAt" IS NULL;
