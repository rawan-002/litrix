-- Dump CURRENT (pre-migration) production definitions of the three views
-- 20261208_citation_counting_standard.sql is about to replace, each wrapped
-- as a ready-to-run "CREATE OR REPLACE VIEW ... AS <definition>;" statement
-- -- paste the output directly into
-- 20261208_citation_counting_standard_rollback.sql, replacing its current
-- (repo-history-derived, NOT yet live-confirmed) content.
--
-- Run BEFORE applying the migration, via tools/run_readonly_sql.py (the
-- Neon SQL editor only shows the first statement's result):
--   DATABASE_URL=... python tools/run_readonly_sql.py \
--     analytics/migrations/20261208_citation_counting_standard_dump_current_definitions.sql
--
-- NO WRITES. Read-only pg_get_viewdef() calls only.

SELECT 'CREATE OR REPLACE VIEW v_department_stats AS' || chr(10)
       || pg_get_viewdef('v_department_stats'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_publication_trends AS' || chr(10)
       || pg_get_viewdef('v_publication_trends'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_researcher_stats AS' || chr(10)
       || pg_get_viewdef('v_researcher_stats'::regclass, true) AS statement;
