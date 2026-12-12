-- Dump CURRENT (pre-quartile-policy) production definitions of every view
-- that references "JournalRankings" directly, so the forward migration
-- that replaces each one's LATERAL JournalRankings lookup with
-- paper_quartile(journal_id, pub_year) can be written against what is
-- actually live, not against repo history that may have drifted (see
-- analytics/migrations/20261209_exclude_nonpaper_from_views.sql's own
-- comment about exactly this happening to v_paper_details) -- and so the
-- rollback migration can restore the verbatim pre-change definition.
--
-- Run via tools/run_readonly_sql.py (the Neon SQL editor only shows the
-- first statement's result):
--   DATABASE_URL=... python tools/run_readonly_sql.py \
--     migrations/20261212_dump_view_definitions_before_quartile_policy.sql
--
-- NO WRITES. Read-only pg_get_viewdef() calls only.

SELECT 'CREATE OR REPLACE VIEW v_top_papers AS' || chr(10)
       || pg_get_viewdef('v_top_papers'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_paper_details AS' || chr(10)
       || pg_get_viewdef('v_paper_details'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_department_stats AS' || chr(10)
       || pg_get_viewdef('v_department_stats'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_researcher_stats AS' || chr(10)
       || pg_get_viewdef('v_researcher_stats'::regclass, true) AS statement;

SELECT 'CREATE OR REPLACE VIEW v_publication_trends AS' || chr(10)
       || pg_get_viewdef('v_publication_trends'::regclass, true) AS statement;
