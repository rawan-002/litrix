-- =============================================================================
-- v_paper_citations -- exclude non-paper Scholar-imported records (2026-12-09).
--
-- Base definition taken verbatim from the production (Neon) dump captured
-- 2026-12-07, backend/reports/neon_only_view_definitions_2026-12-07.sql
-- (this view has no tracked CREATE VIEW anywhere else in this repo --
-- production/Neon-only, pre-dating migration tracking). The ONLY change is
-- the added WHERE clause; every selected column, alias and expression is
-- otherwise byte-for-byte identical to that dump.
--
-- v_researcher_h_index is deliberately left untouched here: it JOINs
-- v_paper_citations pc ON pc."PaperID" = a."PaperID" (see the same dump),
-- so once v_paper_citations no longer returns a row for an excluded
-- PaperID, v_researcher_h_index's own ranked/h_index computation can never
-- see that paper either -- the exclusion propagates through the join with
-- no edit needed to v_researcher_h_index's own CREATE VIEW statement.
--
-- This is the SAME single-choke-point principle already applied in
-- analytics/stats.py (verified_affil_clause()/active_affil_clause()) and
-- in 20261209_citation_views_exclude_nonpaper.sql's v_department_stats/
-- v_publication_trends/v_researcher_stats fix: v_department_stats's
-- dept_citations CTE and v_publication_trends's dept_year_papers CTE both
-- JOIN v_paper_citations pc directly, so THIS view's own exclusion filter
-- is sufficient for their citation totals too -- their own
-- rp."ExcludedReason" IS NULL additions (in the companion migration) cover
-- the paper-COUNT side of those two views, which doesn't go through pc at
-- all, so both fixes are independently necessary, not redundant.
--
-- Idempotent on re-run: CREATE OR REPLACE.
--
-- NOT YET VALIDATED against production: per the user's explicit "I run
-- all production SQL myself" instruction, this repo cannot query Neon.
-- 20261209_dump_view_definitions_before_nonpaper.sql (companion file) will
-- re-confirm this exact base definition still matches production before
-- this migration is trusted; if the dump shows drift, rebase this file on
-- the dump's text before applying.
-- =============================================================================

BEGIN;

CREATE OR REPLACE VIEW v_paper_citations AS
 SELECT "PaperID",
    "Title",
    "PubYear",
    "DOI",
    "Source",
    "JournalID",
    "CitationsByYear" AS citations_by_year,
    COALESCE((("RawData_Log" -> 'cited_by'::text) ->> 'value'::text)::integer, ("RawData_Log" ->> 'cited_by_count'::text)::integer, 0) AS citations
   FROM "ResearchPaper" rp
  WHERE rp."ExcludedReason" IS NULL;

COMMIT;
