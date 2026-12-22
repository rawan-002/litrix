-- Rollback for 20261222_academic_rank_english.sql. One transaction.
--
-- Restores each rank from "AcademicRankBackup20261222", but only where the
-- current value is still the one the migration wrote -- a rank an admin has
-- changed since is newer information and is left alone. Puts the removed
-- "ResearcherRankHistory" rows back with their original HistoryID.
--
-- A restored entry is deleted from its backup table; anything skipped stays
-- there, so it can be inspected afterwards. Safe to run twice. The two
-- backup tables are kept (drop them by hand once they are empty and no
-- longer wanted).
--
-- The application accepts both spellings, so it keeps working after this.
BEGIN;

WITH restored AS (
    UPDATE "Researcher" r
    SET "AcademicRank" = b."OldRank"
    FROM "AcademicRankBackup20261222" b
    WHERE b."SourceTable" = 'Researcher' AND r."UserID" = b."RowID" AND r."AcademicRank" = b."NewRank"
    RETURNING r."UserID" AS row_id
)
DELETE FROM "AcademicRankBackup20261222" b
USING restored x
WHERE b."SourceTable" = 'Researcher' AND b."RowID" = x.row_id;

WITH restored AS (
    UPDATE "RegistrationRequest" q
    SET "AcademicRank" = b."OldRank"
    FROM "AcademicRankBackup20261222" b
    WHERE b."SourceTable" = 'RegistrationRequest' AND q."RequestID" = b."RowID" AND q."AcademicRank" = b."NewRank"
    RETURNING q."RequestID" AS row_id
)
DELETE FROM "AcademicRankBackup20261222" b
USING restored x
WHERE b."SourceTable" = 'RegistrationRequest' AND b."RowID" = x.row_id;

-- The user may have been deleted since; such a row cannot be restored
-- (foreign key) and stays in the backup.
WITH restored AS (
    INSERT INTO "ResearcherRankHistory"
        ("HistoryID", "TenantID", "UserID", "OldRank", "NewRank", "EffectiveDate", "ChangedByUserID", "ChangedAt")
    SELECT b."HistoryID", b."TenantID", b."UserID", b."OldRank", b."NewRank",
           b."EffectiveDate", b."ChangedByUserID", b."ChangedAt"
    FROM "RankHistoryBackup20261222" b
    JOIN "Users" u ON u."UserID" = b."UserID"
    ON CONFLICT ("HistoryID") DO NOTHING
    RETURNING "HistoryID"
)
DELETE FROM "RankHistoryBackup20261222" b
USING restored x
WHERE b."HistoryID" = x."HistoryID";

COMMIT;
