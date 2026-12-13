-- Adds "MatchedIssn" to "ScimagoImportAudit".
--
-- Production enforces UNIQUE("Issn") on "JournalRankings" (constraint
-- "unique_rank_issn") -- discovered 2026-12-13 when import_scimago_rankings.py
-- hit a real UniqueViolation on the very first production --apply: a journal
-- with rows for more than one RankingYear matched the SAME ISSN for every
-- year, so the second INSERT collided with the first on that Issn value.
-- paper_quartile() (migrations/20261212_paper_quartile_function.sql) keys
-- strictly on JournalID + RankingYear, never on Issn, so
-- import_scimago_rankings.py no longer writes "Issn" on the rows it inserts
-- (see import_scimago_rankings.py's cmd_apply) -- the ISSN that matched is
-- recorded here instead, for traceability, without competing for the
-- unique-per-row Issn slot on "JournalRankings".
--
-- Nullable: existing audit rows from runs before this migration have no
-- MatchedIssn captured and stay NULL -- there is nothing to backfill them
-- from (the matched ISSN was never persisted anywhere for those runs).
--
-- Idempotent on re-run: ADD COLUMN IF NOT EXISTS.

BEGIN;

ALTER TABLE "ScimagoImportAudit"
    ADD COLUMN IF NOT EXISTS "MatchedIssn" VARCHAR(20);

COMMIT;
