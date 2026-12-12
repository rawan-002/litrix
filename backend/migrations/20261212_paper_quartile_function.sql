-- =============================================================================
-- paper_quartile(p_journal_id, p_pub_year) -- single choke point for "what
-- quartile does this paper count as" (2026-12-12 rankings policy decision).
--
-- Policy: a paper's quartile = the SCImago "SJR Best Quartile" of its
-- journal IN THE PAPER'S PUBLICATION YEAR, clamped to the SJR year range we
-- import (2006-2025): PubYear > 2025 -> use 2025 (latest released),
-- PubYear < 2006 -> use 2006. If the journal has no Source='SCImago' row
-- for that (clamped) year, the paper is unranked (NULL) -- no borrowing a
-- different year's quartile, no falling back to any other Source.
-- Source='Scopus' (scopus_attribution_fix.py's quartile field) and the
-- mislabeled-RankingYear 'scimago' rows (enrich_quartiles.py, which stamped
-- RankingYear=run-date instead of the SJR file's own year) are NOT SCImago
-- rows for this function's purposes and are never read here -- see
-- 20261212_archive_non_scimago_rankings.sql, which moves them out of
-- "JournalRankings" entirely.
--
-- NULL p_journal_id or NULL p_pub_year returns NULL (no crash, no guess).
--
-- LANGUAGE sql, STABLE, single-statement body -- same shape as
-- department_for_paper() (20261205b_department_attribution_year_rule.sql)
-- so the planner can inline it into every call site (views and ad-hoc
-- queries alike) exactly as that function already is.
--
-- Idempotent on re-run: CREATE OR REPLACE.
-- =============================================================================

BEGIN;

CREATE OR REPLACE FUNCTION paper_quartile(
    p_journal_id INTEGER,
    p_pub_year INTEGER
) RETURNS text
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
    SELECT jr."Quartile"
      FROM "JournalRankings" jr
     WHERE jr."JournalID" = p_journal_id
       AND jr."Source" = 'SCImago'
       AND jr."RankingYear" = LEAST(GREATEST(p_pub_year, 2006), 2025)
       AND p_journal_id IS NOT NULL
       AND p_pub_year IS NOT NULL
     LIMIT 1
$$;

COMMIT;
