-- Rollback for 20261212_paper_quartile_function.sql.
--
-- Safe to drop outright ONLY if no view/query created by a LATER migration
-- still calls paper_quartile() -- check pg_depend / grep the repo's
-- migrations for "paper_quartile(" before running this. If any of
-- v_top_papers / v_paper_details / v_department_stats / v_researcher_stats
-- / v_publication_trends (or any ad-hoc Python query) has already been
-- switched to call paper_quartile(), restore THOSE view definitions first
-- (verbatim, from a production dump taken before the switch -- see
-- migrations/20261212_dump_view_definitions_before_quartile_policy.sql),
-- or they will break the moment this function is dropped.

BEGIN;

DROP FUNCTION IF EXISTS paper_quartile(INTEGER, INTEGER);

COMMIT;
