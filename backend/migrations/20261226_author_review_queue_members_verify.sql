-- Read-only check for 20261226_author_review_queue_members.sql.
-- Expected: member_constraint = true, old_constraint = false, address_type = text.
SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = '"AuthorReviewQueue"'::regclass
               AND conname = 'uq_queue_paper_name_member') AS member_constraint,
       EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = '"AuthorReviewQueue"'::regclass
               AND conname = 'uq_queue_paper_scraped_name') AS old_constraint,
       (SELECT format_type(atttypid, atttypmod) FROM pg_attribute
        WHERE attrelid = '"AuthorReviewQueue"'::regclass AND attname = 'ScrapedAffiliation') AS address_type,
       (SELECT count(*) FROM "AuthorReviewQueue") AS rows;
