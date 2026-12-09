-- Dump CURRENT (pre-migration) production definitions of every view the
-- 2026-12-09 non-paper-exclusion migrations touch or depend on, each
-- wrapped as a ready-to-run "CREATE OR REPLACE VIEW ... AS <definition>;"
-- statement -- paste each one into its matching _rollback.sql file,
-- replacing that file's current (repo-history-derived, NOT yet
-- live-confirmed) content, and diff it against the repo definition each
-- forward migration assumes before trusting that migration:
--   - v_top_papers / v_paper_details -- assumed from
--     backend/migrations/20260615_fix_journalrankings_duplicate_rows.sql,
--     forward migration backend/migrations/20261209_exclude_nonpaper_from_views.sql
--   - v_paper_citations / v_researcher_h_index -- assumed from
--     backend/reports/neon_only_view_definitions_2026-12-07.sql (2026-12-07
--     dump), forward migration
--     analytics/migrations/20261209_paper_citations_exclude_nonpaper.sql
--   - v_department_stats / v_researcher_stats / v_publication_trends --
--     assumed from analytics/migrations/20261208_citation_counting_standard.sql,
--     forward migration
--     analytics/migrations/20261209_citation_views_exclude_nonpaper.sql
--
-- Run via tools/run_readonly_sql.py (the Neon SQL editor only shows the
-- first statement's result):
--   DATABASE_URL=... python tools/run_readonly_sql.py \
--     analytics/migrations/20261209_dump_view_definitions_before_nonpaper.sql
--
-- NO WRITES. Read-only pg_get_viewdef() calls only.

SELECT 'CREATE OR REPLACE VIEW v_top_papers AS' || chr(10)
       || pg_get_viewdef('v_top_papers'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_paper_details AS' || chr(10)
       || pg_get_viewdef('v_paper_details'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_paper_citations AS' || chr(10)
       || pg_get_viewdef('v_paper_citations'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_researcher_h_index AS' || chr(10)
       || pg_get_viewdef('v_researcher_h_index'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_department_stats AS' || chr(10)
       || pg_get_viewdef('v_department_stats'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_researcher_stats AS' || chr(10)
       || pg_get_viewdef('v_researcher_stats'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_publication_trends AS' || chr(10)
       || pg_get_viewdef('v_publication_trends'::regclass, true) AS statement;
