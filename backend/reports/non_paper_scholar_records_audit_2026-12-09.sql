-- Read-only audit: non-paper records imported from Google Scholar profiles
-- (workshop/committee listings, editorial-board notices, call-for-papers
-- announcements, journal/book names scraped in as a "paper" title, front/
-- back matter, etc.) -- 2026-12-09.
--
-- Multi-statement: run via tools/run_readonly_sql.py, NEVER the Neon SQL
-- editor (which only shows the first statement's result). Every statement
-- here is a SELECT -- this file makes no writes and must not be run any
-- other way.
--
-- Four independent, conservative signals, each reported separately (never
-- combined into one score): a paper matching more than one signal is just
-- reported under each -- no row here is ever auto-excluded by this file
-- itself, it only lists candidates for human review via the CSV-approval
-- step described separately.
--
-- Every signal's rows are split into three buckets by "AffiliationVerified":
--   NULL  -- pending (not yet reviewed) -- the primary candidate pool.
--   FALSE -- a human/verifier already decided "not Al-Baha" -- still junk,
--            but a DIFFERENT disposition than "never got reviewed".
--   TRUE  -- a human or the verifier already confirmed this paper as a
--            real, Al-Baha-affiliated paper. NEVER auto-excluded by this
--            audit or the eventual apply tool -- listed in its own
--            clearly separate block so a human can double-check each one
--            (a true positive here would mean the title patterns below
--            are catching a real, oddly-titled paper -- e.g. a genuine
--            paper actually titled "Preface" in a book series).

-- =============================================================================
-- 0. Overall shape, for context against everything below.
-- =============================================================================
SELECT
    COUNT(*) AS total_researchpaper_rows,
    COUNT(*) FILTER (WHERE "AffiliationVerified" IS NULL)  AS pending_null,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = FALSE)  AS verified_false,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = TRUE)   AS verified_true
FROM "ResearchPaper";

-- =============================================================================
-- Signal (a): title patterns -- committee/editorial/call-for-papers/front-
-- matter/erratum/proceedings-type titles. One combined regex, case-
-- insensitive, each phrase anchored loosely (word-boundary via \y in
-- Postgres's regex dialect) to avoid matching a real paper that merely
-- contains one of these words as part of a longer, substantive title
-- (e.g. "A Survey of Editorial Board Practices in Predatory Journals"
-- would still match here -- deliberately conservative/over-inclusive per
-- the "list for human review" intent, not auto-exclude).
-- =============================================================================

-- 1a. Counts by AffiliationVerified.
SELECT
    COUNT(*) FILTER (WHERE "AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper"
WHERE "Title" ~* (
    '\ycommittee\y|\ychairs?\y|editorial\s+board|call\s+for\s+papers|' ||
    'acknowledge?ment\s+to\s+reviewers|table\s+of\s+contents|' ||
    'front\s+matter|back\s+matter|\yindex\y|\ypreface\y|\yforeword\y|' ||
    'errat(a|um)|corrigend(a|um)|proceedings\s+of'
);

-- 1b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    rp."AffiliationVerified",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE rp."Title" ~* (
    '\ycommittee\y|\ychairs?\y|editorial\s+board|call\s+for\s+papers|' ||
    'acknowledge?ment\s+to\s+reviewers|table\s+of\s+contents|' ||
    'front\s+matter|back\s+matter|\yindex\y|\ypreface\y|\yforeword\y|' ||
    'errat(a|um)|corrigend(a|um)|proceedings\s+of'
)
AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 1c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE,
-- for human double-check only, never auto-excluded.
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE rp."Title" ~* (
    '\ycommittee\y|\ychairs?\y|editorial\s+board|call\s+for\s+papers|' ||
    'acknowledge?ment\s+to\s+reviewers|table\s+of\s+contents|' ||
    'front\s+matter|back\s+matter|\yindex\y|\ypreface\y|\yforeword\y|' ||
    'errat(a|um)|corrigend(a|um)|proceedings\s+of'
)
AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Signal (b): title equals a known venue name verbatim -- i.e. the "paper"
-- title IS the journal/conference's own name (a masthead/TOC page scraped
-- in as if it were an article). Compares against both Journals.JournalName
-- and Journals.NormalizedName, case-insensitive, trimmed.
-- =============================================================================

-- 2a. Counts by AffiliationVerified.
SELECT
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper" rp
WHERE EXISTS (
    SELECT 1 FROM "Journals" j
    WHERE lower(TRIM(j."JournalName")) = lower(TRIM(rp."Title"))
       OR (j."NormalizedName" IS NOT NULL
           AND lower(TRIM(j."NormalizedName")) = lower(TRIM(rp."NormalizedTitle")))
);

-- 2b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    rp."AffiliationVerified", j."JournalName" AS matched_venue_name,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
JOIN "Journals" j
  ON lower(TRIM(j."JournalName")) = lower(TRIM(rp."Title"))
  OR (j."NormalizedName" IS NOT NULL
      AND lower(TRIM(j."NormalizedName")) = lower(TRIM(rp."NormalizedTitle")))
WHERE (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 2c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE.
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    j."JournalName" AS matched_venue_name,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
JOIN "Journals" j
  ON lower(TRIM(j."JournalName")) = lower(TRIM(rp."Title"))
  OR (j."NormalizedName" IS NOT NULL
      AND lower(TRIM(j."NormalizedName")) = lower(TRIM(rp."NormalizedTitle")))
WHERE rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Signal (c): no DOI AND no venue (JournalID IS NULL) AND no year -- a
-- paper record with NONE of the three most basic identifying facts is
-- very unlikely to be a real, citable publication.
-- =============================================================================

-- 3a. Counts by AffiliationVerified.
SELECT
    COUNT(*) FILTER (WHERE "AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper"
WHERE ("DOI" IS NULL OR "DOI" = '')
  AND "JournalID" IS NULL
  AND "PubYear" IS NULL;

-- 3b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    rp."AffiliationVerified",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE (rp."DOI" IS NULL OR rp."DOI" = '')
  AND rp."JournalID" IS NULL
  AND rp."PubYear" IS NULL
  AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 3c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE.
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE (rp."DOI" IS NULL OR rp."DOI" = '')
  AND rp."JournalID" IS NULL
  AND rp."PubYear" IS NULL
  AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Signal (d): very short, generic titles (<= 3 whitespace-separated words)
-- with no DOI -- a real paper title is almost never this short; this
-- mostly catches masthead-style one- or two-word scrape artifacts
-- ("Index", "Erratum", a bare acronym) that signal (a) didn't already
-- phrase-match.
-- =============================================================================

-- 4a. Counts by AffiliationVerified.
SELECT
    COUNT(*) FILTER (WHERE "AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper"
WHERE ("DOI" IS NULL OR "DOI" = '')
  AND "Title" IS NOT NULL
  AND array_length(regexp_split_to_array(TRIM("Title"), '\s+'), 1) <= 3;

-- 4b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    rp."AffiliationVerified",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE (rp."DOI" IS NULL OR rp."DOI" = '')
  AND rp."Title" IS NOT NULL
  AND array_length(regexp_split_to_array(TRIM(rp."Title"), '\s+'), 1) <= 3
  AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 4c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE.
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE (rp."DOI" IS NULL OR rp."DOI" = '')
  AND rp."Title" IS NOT NULL
  AND array_length(regexp_split_to_array(TRIM(rp."Title"), '\s+'), 1) <= 3
  AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- 5. Overlap check -- how many distinct PaperIDs are caught by AT LEAST
-- ONE signal above (AffiliationVerified IS NULL OR FALSE only), to see
-- the real, de-duplicated candidate-pool size before any exclusion CSV
-- is built by hand from all of the above.
-- =============================================================================
SELECT COUNT(*) AS distinct_candidate_papers_any_signal
FROM "ResearchPaper" rp
WHERE (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
AND (
    rp."Title" ~* (
        '\ycommittee\y|\ychairs?\y|editorial\s+board|call\s+for\s+papers|' ||
        'acknowledge?ment\s+to\s+reviewers|table\s+of\s+contents|' ||
        'front\s+matter|back\s+matter|\yindex\y|\ypreface\y|\yforeword\y|' ||
        'errat(a|um)|corrigend(a|um)|proceedings\s+of'
    )
    OR EXISTS (
        SELECT 1 FROM "Journals" j
        WHERE lower(TRIM(j."JournalName")) = lower(TRIM(rp."Title"))
           OR (j."NormalizedName" IS NOT NULL
               AND lower(TRIM(j."NormalizedName")) = lower(TRIM(rp."NormalizedTitle")))
    )
    OR (
        (rp."DOI" IS NULL OR rp."DOI" = '')
        AND rp."JournalID" IS NULL
        AND rp."PubYear" IS NULL
    )
    OR (
        (rp."DOI" IS NULL OR rp."DOI" = '')
        AND rp."Title" IS NOT NULL
        AND array_length(regexp_split_to_array(TRIM(rp."Title"), '\s+'), 1) <= 3
    )
);
