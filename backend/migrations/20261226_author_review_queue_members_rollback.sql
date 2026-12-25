-- Rollback for 20261226_author_review_queue_members.sql.
--
-- Stops without changing anything when two rows share a paper and a printed
-- name: the old constraint cannot hold them, and deleting a suggestion or a
-- decision is for a person. Addresses longer than 255 characters are cut.
BEGIN;

DO $$
DECLARE
    n INTEGER;
BEGIN
    SELECT count(*) INTO n FROM (
        SELECT 1 FROM "AuthorReviewQueue" GROUP BY "PaperID", "ScrapedName" HAVING count(*) > 1
    ) d;
    IF n > 0 THEN
        RAISE EXCEPTION 'Rollback refused: % paper/name pairs have more than one suggested member.', n;
    END IF;
END $$;

ALTER TABLE "AuthorReviewQueue" DROP CONSTRAINT IF EXISTS uq_queue_paper_name_member;
ALTER TABLE "AuthorReviewQueue" DROP CONSTRAINT IF EXISTS uq_queue_paper_scraped_name;
ALTER TABLE "AuthorReviewQueue" ADD CONSTRAINT uq_queue_paper_scraped_name UNIQUE ("PaperID", "ScrapedName");

ALTER TABLE "AuthorReviewQueue" ALTER COLUMN "ScrapedAffiliation" TYPE VARCHAR(255)
    USING LEFT("ScrapedAffiliation", 255);

COMMIT;
