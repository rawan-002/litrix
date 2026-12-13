-- Support for apply_paper_relink.py (2026-12-13 venue-relink): re-points
-- "ResearchPaper"."JournalID" per reports/venue_relink_2026-12-13/
-- relink_proposals.csv. Audit trail: one row per paper actually
-- re-pointed, holding the OLD JournalID so --revert can restore it
-- exactly, independent of the JSONL run log.
--
-- Deliberately does NOT track "a NEW Journals row was created for this
-- row" for revert purposes -- a NEW row can be shared by more than one
-- relink_proposals.csv row (several papers resolving to the same new
-- venue), so reverting ONE paper's relink must never delete a Journals
-- row (or its SCImago rankings) another still-applied relink -- or a
-- future one -- may depend on. Same "stamp, never delete" convention as
-- apply_journal_rename_in_place.py/apply_journal_merge.py.
BEGIN;

CREATE TABLE IF NOT EXISTS "PaperRelinkAudit" (
    "RelinkAuditID"     SERIAL PRIMARY KEY,
    "RunID"             VARCHAR(64) NOT NULL,
    "PaperID"           INTEGER NOT NULL REFERENCES "ResearchPaper" ("PaperID"),
    "OldJournalID"      INTEGER,
    "NewJournalID"      INTEGER NOT NULL REFERENCES "Journals" ("JournalID"),
    "CreatedNewJournal" BOOLEAN NOT NULL DEFAULT FALSE,
    "AppliedAt"         TIMESTAMPTZ NOT NULL DEFAULT now(),
    "RevertedAt"        TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS "idx_paperrelinkaudit_runid" ON "PaperRelinkAudit" ("RunID");
CREATE INDEX IF NOT EXISTS "idx_paperrelinkaudit_paperid" ON "PaperRelinkAudit" ("PaperID");
CREATE INDEX IF NOT EXISTS "idx_paperrelinkaudit_unreverted" ON "PaperRelinkAudit" ("RevertedAt")
    WHERE "RevertedAt" IS NULL;

COMMIT;
