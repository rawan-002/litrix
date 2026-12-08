-- Side-effect check for the claim-flow guard (commit 08a2159,
-- paper_submission_service.detect_doi_identity_conflict()) -- read-only,
-- run via:
--   DATABASE_URL=... python backend/tools/run_readonly_sql.py backend/reports/doi_identity_conflict_guard_side_effects_2026-12-08.sql
--
-- Context: 08a2159 shipped doi_pipeline.identity_match.doi_identity_match()
-- with a bug -- parse_name() tokenized with a >=2-char rule, so a
-- Scholar-style single-letter-initial author ("M Krichen", "A Alghamdi")
-- lost its initial entirely and could never overlap OpenAlex's ('m',
-- 'krichen'). The live network audit found 822/1294 NO_AUTHOR_OVERLAP, 779
-- of which already agree on title (Jaccard >= 0.9) and 715 of which already
-- agree on year -- i.e. almost certainly false positives from this bug, not
-- real DOI contamination. The claim-flow guard uses the SAME function, so
-- any paper it flagged VerificationSource='manual-review' between 08a2159's
-- deploy and the 2026-12-08 hotfix is a SUSPECT false positive and needs
-- human review before being trusted.
--
-- The 'paper.doi_identity_conflict_flagged' audit action is brand new in
-- 08a2159 -- it did not exist before this deploy, so every row below is
-- necessarily a side effect of it (no date filter needed to isolate that).
--
-- Query 1: how many papers were flagged by the guard at all (count only).
SELECT COUNT(*) AS total_guard_flagged_audit_entries
FROM "AuditLog"
WHERE "Action" = 'paper.doi_identity_conflict_flagged';

-- Query 2: how many of those papers are STILL sitting at
-- VerificationSource='manual-review' right now (count only) -- i.e. not
-- yet reverted by any other process since being flagged.
SELECT COUNT(DISTINCT al."TargetID") AS still_flagged_papers_count
FROM "AuditLog" al
JOIN "ResearchPaper" rp ON rp."PaperID" = al."TargetID"
WHERE al."Action" = 'paper.doi_identity_conflict_flagged'
  AND rp."VerificationSource" = 'manual-review';

-- Query 3: full detail, one row per flagging event, for every paper the
-- guard ever flagged -- including ones since reverted by something else
-- (StillManualReview tells you which). Metadata carries the reasons list
-- (year_mismatch / low_title_similarity / no_author_overlap) and the
-- existing vs. fresh title/year the guard compared at flag-time.
SELECT
    al."LogID",
    al."CreatedAt"      AS flagged_at,
    al."TargetID"       AS paper_id,
    rp."Title"           AS current_title,
    rp."DOI"             AS current_doi,
    rp."PubYear"         AS current_pub_year,
    rp."Source"          AS current_source,
    rp."VerificationSource" AS current_verification_source,
    (rp."VerificationSource" = 'manual-review') AS still_flagged,
    al."Metadata"->>'reasons'      AS reasons_at_flag_time,
    al."Metadata"->>'existingTitle' AS existing_title_at_flag_time,
    al."Metadata"->>'existingYear'  AS existing_year_at_flag_time,
    al."Metadata"->>'freshTitle'    AS fresh_title_at_flag_time,
    al."Metadata"->>'freshYear'     AS fresh_year_at_flag_time
FROM "AuditLog" al
LEFT JOIN "ResearchPaper" rp ON rp."PaperID" = al."TargetID"
WHERE al."Action" = 'paper.doi_identity_conflict_flagged'
ORDER BY al."CreatedAt";

-- To revert a confirmed false positive once you've reviewed it (NOT
-- run by this script -- apply manually, one PaperID at a time, after
-- re-checking it against the corrected rule):
--   UPDATE "ResearchPaper" SET "VerificationSource" = NULL
--   WHERE "PaperID" = <id> AND "VerificationSource" = 'manual-review';
