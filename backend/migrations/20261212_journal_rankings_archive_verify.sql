-- Verification SELECTs for 20261212_journal_rankings_archive.sql.

SELECT column_name, data_type, is_nullable
  FROM information_schema.columns
 WHERE table_name = 'JournalRankingsArchive'
 ORDER BY ordinal_position;

SELECT indexname FROM pg_indexes WHERE tablename = 'JournalRankingsArchive';
-- expect: primary key index + idx_journal_rankings_archive_runid +
-- idx_journal_rankings_archive_rankingid

SELECT count(*) FROM "JournalRankingsArchive";

-- After a real apply_archive_non_scimago_rankings.py --apply --confirm run,
-- confirm no Source<>'SCImago' rows remain live and the archive row count
-- matches what was removed:
SELECT "Source", count(*) FROM "JournalRankings" GROUP BY "Source" ORDER BY "Source";
-- expect: only 'SCImago' remaining (plus any future legitimate Source you
-- deliberately did not archive).
