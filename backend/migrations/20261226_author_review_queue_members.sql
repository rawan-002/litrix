-- Author review queue (2026-12-26): one row per paper, printed name AND
-- suggested member.
--
-- The old rule allowed one row per paper and printed name, so when two members
-- share a name only the first one was ever suggested. Also, the printed address
-- was cut at 255 characters; the reviewer needs all of it.
--
-- NULLs stay distinct in the new constraint on purpose: "SuggestedUserID" is
-- set to NULL when a user is deleted, and that must never fail here.
--
-- No row is changed. The code works before and after this file, in either
-- order. Idempotent on re-run.
BEGIN;

ALTER TABLE "AuthorReviewQueue" DROP CONSTRAINT IF EXISTS uq_queue_paper_scraped_name;
ALTER TABLE "AuthorReviewQueue" DROP CONSTRAINT IF EXISTS uq_queue_paper_name_member;
ALTER TABLE "AuthorReviewQueue" ADD CONSTRAINT uq_queue_paper_name_member
    UNIQUE ("PaperID", "ScrapedName", "SuggestedUserID");

ALTER TABLE "AuthorReviewQueue" ALTER COLUMN "ScrapedAffiliation" TYPE TEXT;

COMMIT;
