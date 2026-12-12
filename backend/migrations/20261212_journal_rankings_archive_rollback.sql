-- Rollback for 20261212_journal_rankings_archive.sql.
-- Destructive: drops the archive table outright. Only run this after
-- reverting (restoring into "JournalRankings") or deliberately discarding
-- every archived run you care about -- once dropped, any Source='Scopus'
-- or lowercase 'scimago' row apply_archive_non_scimago_rankings.py moved
-- out is gone for good.

BEGIN;

DROP TABLE IF EXISTS "JournalRankingsArchive";

COMMIT;
