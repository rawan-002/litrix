-- Support for apply_journal_issnl_fill.py (2026-12-12 rankings policy,
-- item 1 of the "Impact report reviewed" follow-up): 62 of the 152
-- quartile changes in the impact report are papers whose Journals row
-- has NEITHER "ISSN_Print" NOR "ISSN_Online" at all -- paper_quartile()
-- then has nothing to look up in the SJR files and the paper falls to
-- unranked, purely as a data gap, not the new policy. This migration
-- only adds the storage this fix needs; it writes no data.
--
-- "IssnL" (ISSN-L, the "linking ISSN" that identifies a serial
-- regardless of which specific ISSN a given source quotes) is also
-- added by migrations/20261212_journal_rename_in_place.sql on the
-- journals-normalization branch (not yet merged into quartile-policy as
-- of this commit) for an unrelated tool (apply_journal_rename_in_place.py).
-- Both migrations use IF NOT EXISTS, so whichever one runs first wins and
-- the other becomes a no-op -- no conflict either merge order.
BEGIN;

ALTER TABLE "Journals" ADD COLUMN IF NOT EXISTS "IssnL" VARCHAR(20);

-- Audit trail: one row per Journals.IssnL this tool ever set, so
-- --revert can restore exactly NULL (every candidate row this tool
-- considers has IssnL IS NULL beforehand -- see the WHERE clause in
-- apply_journal_issnl_fill.py's apply step) independent of the JSONL run
-- log, and so a later run can tell which rows it already filled.
CREATE TABLE IF NOT EXISTS "JournalIssnFillAudit" (
    "IssnFillAuditID" SERIAL PRIMARY KEY,
    "JournalID"   INTEGER NOT NULL REFERENCES "Journals"("JournalID"),
    "OldIssnL"    VARCHAR(20),
    "NewIssnL"    VARCHAR(20) NOT NULL,
    "RunID"       VARCHAR(64) NOT NULL,
    "AppliedAt"   TIMESTAMPTZ NOT NULL DEFAULT now(),
    "RevertedAt"  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS "idx_journalissnfillaudit_runid"
    ON "JournalIssnFillAudit" ("RunID");

CREATE INDEX IF NOT EXISTS "idx_journalissnfillaudit_journalid"
    ON "JournalIssnFillAudit" ("JournalID");

CREATE INDEX IF NOT EXISTS "idx_journalissnfillaudit_unreverted"
    ON "JournalIssnFillAudit" ("RevertedAt") WHERE "RevertedAt" IS NULL;

COMMIT;
