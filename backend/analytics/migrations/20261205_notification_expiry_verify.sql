-- ============================================================================
-- Notifications Overhaul -- Slice 1: read-only verification for
-- 20261205_notification_expiry.sql. Run after applying that file.
-- ============================================================================

-- 1. No row should be left with ExpiresAt still NULL after the backfill.
--    Expect: 0.
SELECT COUNT(*) AS rows_still_unset
FROM "Notification"
WHERE "ExpiresAt" IS NULL;

-- 2. Per-type sanity: min/max ExpiresAt, row count.
SELECT "Type",
       COUNT(*)              AS row_count,
       MIN("ExpiresAt")      AS earliest_expiry,
       MAX("ExpiresAt")      AS latest_expiry
FROM "Notification"
GROUP BY "Type"
ORDER BY "Type";

-- 3. The legacy 103 campaign_open rows for the archived CampaignID 1 should
--    now be expired (ExpiresAt in the past) -- confirms rule (a) fired, not
--    the 30-day fallback. Adjust the CampaignID filter if it differs from
--    what the findings described.
SELECT n."Type", COUNT(*) AS row_count,
       MIN(n."ExpiresAt") AS earliest_expiry,
       bool_and(n."ExpiresAt" <= NOW()) AS all_already_expired
FROM "Notification" n
WHERE n."Metadata"->>'campaign_id' = '1'
GROUP BY n."Type";

-- 4. Index existence.
SELECT indexname FROM pg_indexes
WHERE tablename = 'Notification'
  AND indexname IN ('idx_notif_user_expiry', 'uniq_notif_campaign_dedupe');

-- 5. Duplicate-group report for the dedupe index. If this returns any rows,
--    uniq_notif_campaign_dedupe was skipped (see the migration's DO block
--    NOTICE) -- clean these up before creating it manually.
SELECT "UserID", "Type", ("Metadata"->>'campaign_id')::int AS campaign_id, COUNT(*) AS dup_count
FROM "Notification"
WHERE "Type" IN ('campaign_open', 'campaign_reminder', 'campaign_final')
  AND "Metadata" ? 'campaign_id'
GROUP BY 1, 2, 3
HAVING COUNT(*) > 1;
