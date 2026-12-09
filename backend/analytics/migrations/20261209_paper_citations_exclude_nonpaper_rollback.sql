-- Rollback for 20261209_paper_citations_exclude_nonpaper.sql -- restores
-- the exact v_paper_citations definition from the production (Neon) dump,
-- backend/reports/neon_only_view_definitions_2026-12-07.sql, verbatim.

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
   FROM "ResearchPaper" rp;

COMMIT;
