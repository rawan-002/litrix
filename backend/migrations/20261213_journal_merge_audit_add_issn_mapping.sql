-- Adds "RepointedIssnMappings" to "JournalMergeAudit" -- records every
-- "ISSN_Mapping"."RankingID" repoint apply_journal_merge.py now performs
-- before archiving/deleting a member's overlapping "JournalRankings" row.
--
-- Production has an "ISSN_Mapping" table (ISSN TEXT PRIMARY KEY,
-- RankingID INTEGER REFERENCES "JournalRankings"("RankingID")) that our
-- dumps/litrix_mt_test schema docs never called out as a dependency of
-- the merge tool -- the 2026-12-13T173613Z production run hit
-- "ISSN_Mapping_RankingID_fkey" 4 times (RankingID 24230, 12876, 21920,
-- 20728), each row individually rolled back by the existing per-row
-- transaction, so no partial damage -- see
-- reports/apply_journal_merge_apply_write_2026-12-13T173613Z.jsonl.
--
-- One JSONB array per audit row:
--   [{"ISSN": "...", "OldRankingID": <member's row, about to be
--     archived>, "NewRankingID": <survivor's row for the same
--     RankingYear>}, ...]
-- so --revert can repoint each "ISSN_Mapping" row back to the member's
-- original RankingID once its archived "JournalRankings" row has been
-- reinserted (same RankingID restored by the existing revert logic --
-- see apply_journal_merge.py's revert_merge_row()).
BEGIN;

ALTER TABLE "JournalMergeAudit" ADD COLUMN IF NOT EXISTS "RepointedIssnMappings"
    JSONB NOT NULL DEFAULT '[]';

COMMIT;
