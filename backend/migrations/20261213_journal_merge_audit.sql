-- Support for apply_journal_merge.py (2026-12-13 venue-relink): merges a
-- "Journals" row (one of merge_candidates.csv's MemberJournalID rows)
-- into its SurvivorJournalID -- re-points "ResearchPaper"."JournalID",
-- moves non-colliding "JournalRankings" years to the survivor, archives
-- the colliding ones (unique_journal_year forbids two rows for the same
-- (JournalID, RankingYear)), and stamps the member row. NEVER deletes a
-- "Journals" row.
BEGIN;

ALTER TABLE "Journals" ADD COLUMN IF NOT EXISTS "MergedIntoJournalID" INTEGER
    REFERENCES "Journals" ("JournalID");

-- One row per (RunID, MemberJournalID) merge actually applied. Arrays/
-- JSONB (not child tables) so a single row carries everything --revert
-- needs: which papers were re-pointed, which ranking rows were moved
-- in place, and the full prior column values of whichever ranking rows
-- were archived (deleted from "JournalRankings" because their
-- RankingYear collided with one the survivor already had).
CREATE TABLE IF NOT EXISTS "JournalMergeAudit" (
    "MergeAuditID"      SERIAL PRIMARY KEY,
    "RunID"             VARCHAR(64) NOT NULL,
    "MemberJournalID"   INTEGER NOT NULL REFERENCES "Journals" ("JournalID"),
    "SurvivorJournalID" INTEGER NOT NULL REFERENCES "Journals" ("JournalID"),
    "RepointedPaperIds" INTEGER[] NOT NULL DEFAULT '{}',
    "MovedRankingIds"   INTEGER[] NOT NULL DEFAULT '{}',
    "ArchivedRankings"  JSONB NOT NULL DEFAULT '[]',
    "AppliedAt"         TIMESTAMPTZ NOT NULL DEFAULT now(),
    "RevertedAt"        TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS "idx_journalmergeaudit_runid" ON "JournalMergeAudit" ("RunID");
CREATE INDEX IF NOT EXISTS "idx_journalmergeaudit_member" ON "JournalMergeAudit" ("MemberJournalID");
CREATE INDEX IF NOT EXISTS "idx_journalmergeaudit_unreverted" ON "JournalMergeAudit" ("RevertedAt")
    WHERE "RevertedAt" IS NULL;

COMMIT;
