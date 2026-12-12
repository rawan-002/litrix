-- "JournalRankingsArchive" -- backs apply_archive_non_scimago_rankings.py,
-- which moves every "JournalRankings" row with Source <> 'SCImago'
-- (Source='Scopus' from scopus_attribution_fix.py, and the mislabeled-
-- RankingYear lowercase Source='scimago' from enrich_quartiles.py) out of
-- the live table, reversibly. paper_quartile() already ignores every
-- Source other than 'SCImago' (migrations/20261212_paper_quartile_function.sql),
-- so this does not change any paper_quartile() result -- it removes rows
-- that could still confuse any query/view/export NOT YET switched to
-- paper_quartile() (item 3 of the 2026-12-12 rankings policy).
--
-- Mirrors "JournalRankings"'s own columns exactly, plus the original
-- "RankingID" (preserved, not a fresh identity) so --revert can restore
-- rows with their original id, and ArchiveRunID/ArchivedAt/RevertedAt for
-- --revert's own bookkeeping.
--
-- Idempotent on re-run: CREATE TABLE IF NOT EXISTS + IF NOT EXISTS indexes.

BEGIN;

CREATE TABLE IF NOT EXISTS "JournalRankingsArchive" (
    "ArchiveID" SERIAL PRIMARY KEY,
    "RankingID" INT NOT NULL,
    "JournalID" INT,
    "RankingYear" INT,
    "Source" VARCHAR(50),
    "Quartile" VARCHAR(5),
    "ImpactFactor" DOUBLE PRECISION,
    "Issn" VARCHAR(20),
    "Category" TEXT,
    "NormalizedName" TEXT,
    "ArchiveRunID" VARCHAR(64) NOT NULL,
    "ArchivedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
    "RevertedAt" TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS "idx_journal_rankings_archive_runid"
    ON "JournalRankingsArchive" ("ArchiveRunID");

CREATE INDEX IF NOT EXISTS "idx_journal_rankings_archive_rankingid"
    ON "JournalRankingsArchive" ("RankingID");

COMMIT;
