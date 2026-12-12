-- Verification SELECTs for 20261212_paper_quartile_function.sql --
-- read-only, run after the migration to confirm it applied cleanly.

-- 1. Function exists with the expected signature/volatility.
SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args,
       p.provolatile, p.proparallel
  FROM pg_proc p
 WHERE p.proname = 'paper_quartile';
-- expect: 1 row, args "p_journal_id integer, p_pub_year integer",
-- provolatile = 's' (STABLE), proparallel = 's' (SAFE)

-- 2. NULL-safety.
SELECT paper_quartile(NULL, 2020) AS should_be_null_journal,
       paper_quartile(123, NULL) AS should_be_null_year;

-- 3. Year clamping: pick any JournalID with a Source='SCImago' row and
--    confirm a PubYear outside [2006, 2025] reads the clamped year's row,
--    not NULL and not some other year's row.
SELECT jr."JournalID", jr."RankingYear", jr."Quartile"
  FROM "JournalRankings" jr
 WHERE jr."Source" = 'SCImago' AND jr."RankingYear" IN (2006, 2025)
 ORDER BY jr."JournalID", jr."RankingYear"
 LIMIT 10;
-- then for one of those JournalIDs (substitute <jid> below):
-- SELECT paper_quartile(<jid>, 1990) AS should_match_2006_row,
--        paper_quartile(<jid>, 2030) AS should_match_2025_row,
--        paper_quartile(<jid>, 2006) AS should_match_2006_row_exact,
--        paper_quartile(<jid>, 2025) AS should_match_2025_row_exact;

-- 4. Non-SCImago Source rows are never read, even if present for the same
--    JournalID/year (defense against the archive migration running late
--    or being reverted).
SELECT "JournalID", "RankingYear", "Source", "Quartile"
  FROM "JournalRankings"
 WHERE "Source" <> 'SCImago'
 LIMIT 5;
-- for any (JournalID, RankingYear) shown above, paper_quartile(JournalID,
-- RankingYear) must NOT equal that row's Quartile unless a SEPARATE
-- Source='SCImago' row for the same (JournalID, RankingYear) happens to
-- carry the same value by coincidence.

-- 5. A JournalID with no SCImago row at all for the clamped year is NULL
--    (no borrowing from a different year).
SELECT j."JournalID"
  FROM "Journals" j
 WHERE NOT EXISTS (
     SELECT 1 FROM "JournalRankings" jr
      WHERE jr."JournalID" = j."JournalID" AND jr."Source" = 'SCImago'
 )
 LIMIT 1;
-- then: SELECT paper_quartile(<that JournalID>, 2020); -- expect NULL
