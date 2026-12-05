-- ============================================================================
-- Notifications Overhaul -- Slice 1: ExpiresAt column + backfill + dedupe index
-- ============================================================================
-- Context: 106 production Notification rows for TenantID 1, 103 of them
-- legacy Arabic "campaign_open" rows for a long-archived CampaignID 1
-- (created 2026-05-11, 99 still unread) that a user who only got a Users
-- row months later (older_than_account = 0) still received. This file adds
-- the expiry mechanism; it does NOT touch those 103 rows' Title/Message --
-- they are left exactly as they are and simply become eligible to expire via
-- the backfill below. No row is deleted here.
--
-- Idempotent: every statement below is safe to re-run (IF NOT EXISTS /
-- backfill only touches ExpiresAt IS NULL rows / the dedupe index creation
-- is skipped, not failed, if duplicates already exist -- see the DO block).
-- ============================================================================

BEGIN;

ALTER TABLE "Notification" ADD COLUMN IF NOT EXISTS "ExpiresAt" TIMESTAMPTZ NULL;

CREATE INDEX IF NOT EXISTS idx_notif_user_expiry ON "Notification" ("UserID", "ExpiresAt");


-- ----------------------------------------------------------------------------
-- Backfill (existing rows only -- ExpiresAt IS NULL guards every statement
-- below so re-running this file is a no-op the second time).
-- ----------------------------------------------------------------------------

-- a) campaign_* rows whose campaign is no longer 'active' -> the campaign's
--    own close/archive time, or NOW() if that's somehow also missing.
--    "Metadata"->>'campaign_id' is already populated on every existing
--    campaign_open/campaign_reminder/campaign_final row (send_due_
--    notifications.py's _fan_out() has always written it).
UPDATE "Notification" n
SET "ExpiresAt" = COALESCE(c."ClosedAt", c."ArchivedAt", c."ClosesAt", NOW())
FROM "ReportCampaign" c
WHERE n."Type" IN ('campaign_open', 'campaign_reminder', 'campaign_final')
  AND n."ExpiresAt" IS NULL
  AND n."Metadata" ? 'campaign_id'
  AND c."CampaignID" = (n."Metadata"->>'campaign_id')::int
  AND c."Status" != 'active';

-- b) everything else still unset (includes campaign_* rows for a campaign
--    that is STILL active, or whose Metadata has no campaign_id at all --
--    they get the normal 30-day rule same as every non-campaign type).
UPDATE "Notification"
SET "ExpiresAt" = "CreatedAt" + INTERVAL '30 days'
WHERE "ExpiresAt" IS NULL;


-- ----------------------------------------------------------------------------
-- Dedupe: at most one live campaign_open / campaign_reminder / campaign_final
-- row per (UserID, Type, campaign_id). Guarded so legacy duplicate rows (if
-- any) make this a no-op with a NOTICE instead of failing the whole file --
-- see the _verify.sql for a duplicate-group report to run either way.
-- ----------------------------------------------------------------------------
DO $$
DECLARE
    dup_count INT;
BEGIN
    SELECT COUNT(*) INTO dup_count FROM (
        SELECT "UserID", "Type", ("Metadata"->>'campaign_id')::int AS cid
        FROM "Notification"
        WHERE "Type" IN ('campaign_open', 'campaign_reminder', 'campaign_final')
          AND "Metadata" ? 'campaign_id'
        GROUP BY 1, 2, 3
        HAVING COUNT(*) > 1
    ) d;

    IF dup_count > 0 THEN
        RAISE NOTICE 'Skipping uniq_notif_campaign_dedupe: % duplicate (UserID,Type,campaign_id) group(s) '
                      'found in existing data. The rest of this migration (ExpiresAt column + backfill) '
                      'has still been fully applied. Run the duplicate-group query in '
                      '20261205_notification_expiry_verify.sql, clean up, then create this index manually.',
                      dup_count;
    ELSE
        CREATE UNIQUE INDEX IF NOT EXISTS uniq_notif_campaign_dedupe
            ON "Notification" ("UserID", "Type", (("Metadata"->>'campaign_id')::int))
            WHERE "Type" IN ('campaign_open', 'campaign_reminder', 'campaign_final');
    END IF;
END $$;

COMMIT;
