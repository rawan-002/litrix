-- Rollback for 20270101_citation_refresh_undo.sql.
--
-- Revert the deployed code FIRST: a refresh refuses to run without this table.
-- Permanently removes the old values of every run: after this, no run can be
-- undone from the database. Undo the runs you want to undo before it.
BEGIN;

DROP TABLE IF EXISTS "CitationRefreshUndo";

COMMIT;
