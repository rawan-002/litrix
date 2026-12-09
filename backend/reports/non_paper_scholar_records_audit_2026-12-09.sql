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
-- Five independent, conservative signals, each reported separately (never
-- combined into one score): a paper matching more than one signal is just
-- reported under each -- no row here is ever auto-excluded by this file
-- itself, it only lists candidates for human review via the CSV-approval
-- step described separately.
--
-- 2026-12-09 revision: signal (a)'s "index" sub-pattern was tightened
-- after the production review found it over-matching real papers whose
-- title merely CONTAINS "index" as a substantive term, not a masthead
-- entry -- PaperID 4450 ("H-Index"), 6117 ("GINI Index"), 5701, 5706,
-- 5897 ("water quality index"), 6485 ("goodness-of-fit index"). The
-- fixed rule (also mirrored in backend/non_paper_filter.py,
-- which both files must be kept in sync with by hand) only matches:
--   - the WHOLE title is "index"/"INDEX" (nothing else), or
--   - the title ends in a SEPARATE "- Index"/"— Index" clause, i.e. a
--     SPACE before the dash (a subtitle separator) -- "H-Index" has no
--     space before its dash (it's one compound word), so it no longer
--     matches; "Proceedings Volume 5 - Index" still does.
-- Added signal (e): the IEEE copyright-footer pattern
-- ("979-.../$31.00 (c) <year> IEEE ... DOI:") scraped in as the title --
-- high-precision enough to also use as an ingestion-time skip rule (see
-- backend/non_paper_filter.py).
--
-- 2026-12-09, second revision: signal (a) extended to also match titles
-- STARTING WITH "Correction to"/"Correction:"/"Publisher Correction"/
-- "Author Correction" -- PaperID 5365 ("Correction to: Blockchain-
-- assisted ...") was missed by the original errata/corrigenda phrases.
-- Anchored to the start of the title so a real paper merely discussing
-- correction as a topic ("Error correction codes for ...") never
-- matches. Deliberately excludes bare "Retraction" -- retractions are a
-- formally distinct record type handled elsewhere. Mirrored in
-- backend/non_paper_filter.py, which this file must be kept in sync with
-- by hand.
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
    'front\s+matter|back\s+matter|(^\s*index\s*$|\s[-–—]\s*index\s*$)|\ypreface\y|\yforeword\y|' ||
    'errat(a|um)|corrigend(a|um)|proceedings\s+of|' ||
    '^\s*(correction\s*(to\y|:)|publisher\s+correction\y|author\s+correction\y)'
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
    'front\s+matter|back\s+matter|(^\s*index\s*$|\s[-–—]\s*index\s*$)|\ypreface\y|\yforeword\y|' ||
    'errat(a|um)|corrigend(a|um)|proceedings\s+of|' ||
    '^\s*(correction\s*(to\y|:)|publisher\s+correction\y|author\s+correction\y)'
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
    'front\s+matter|back\s+matter|(^\s*index\s*$|\s[-–—]\s*index\s*$)|\ypreface\y|\yforeword\y|' ||
    'errat(a|um)|corrigend(a|um)|proceedings\s+of|' ||
    '^\s*(correction\s*(to\y|:)|publisher\s+correction\y|author\s+correction\y)'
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
-- Signal (e): IEEE copyright-footer text scraped in as the title --
-- "979-X-XXXX-XXXX-X/$31.00 (c) <year> IEEE ... DOI: ...". High
-- precision: a genuine paper title containing an ISBN-shaped "979-"
-- prefix, "$31.00", "IEEE" AND "DOI:" all simultaneously is not a
-- realistic false positive. Mirrored in
-- backend/non_paper_filter.py for ingestion-time use.
-- =============================================================================

-- 5a. Counts by AffiliationVerified.
SELECT
    COUNT(*) FILTER (WHERE "AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper"
WHERE "Title" ~* '979-[0-9-]+.*\$31\.00.*ieee.*doi:';

-- 5b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    rp."AffiliationVerified",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE rp."Title" ~* '979-[0-9-]+.*\$31\.00.*ieee.*doi:'
AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 5c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE.
SELECT
    rp."PaperID", rp."Title", rp."Source", rp."PubYear", rp."DOI",
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS linked_users
FROM "ResearchPaper" rp
WHERE rp."Title" ~* '979-[0-9-]+.*\$31\.00.*ieee.*doi:'
AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Regression check: the production false positives reported on
-- 2026-12-09 (real papers that must NOT match signal (a)'s tightened
-- "index" sub-pattern) plus two genuine-junk shapes that SHOULD still
-- match, plus the 2026-12-09 "Correction to"/"Publisher Correction"/
-- "Author Correction" extension (PaperID 5365 was missed by the original
-- errata/corrigenda phrases) and its own regression (a real paper merely
-- discussing correction as a topic, and a Retraction, must NOT match).
-- Pure literal-string checks -- no table access, safe to run anywhere.
-- Expect every row's "matches" column to equal "expected".
-- =============================================================================
SELECT * FROM (VALUES
    ('H-Index (PaperID 4450)',                             'H-Index',                          FALSE),
    ('GINI Index (PaperID 6117)',                           'GINI Index',                       FALSE),
    ('water quality index (PaperID 5897)',                  'A Study on Water Quality Index',   FALSE),
    ('goodness-of-fit index (PaperID 6485)',                 'A Goodness-of-Fit Index for Y',    FALSE),
    ('compound hyphenated, no space before dash',           'Citation Impact H-Index Review',   FALSE),
    ('whole title is just Index',                           'Index',                            TRUE),
    ('whole title INDEX uppercase',                         'INDEX',                             TRUE),
    ('trailing dash-space-Index subtitle',                  'Proceedings Volume 5 - Index',      TRUE),
    ('trailing em-dash Index subtitle',                      'Journal of X 2019 — Index',         TRUE),
    ('Correction to (PaperID 5365)',                        'Correction to: Blockchain-assisted secure data sharing', TRUE),
    ('Correction colon',                                    'Correction: A prior study revisited', TRUE),
    ('Publisher Correction',                                'Publisher Correction: A prior study',  TRUE),
    ('Author Correction',                                   'Author Correction: A prior study',     TRUE),
    ('Error correction codes (real paper, must not match)', 'Error correction codes for noisy quantum channels', FALSE),
    ('Retraction (formally distinct, must not match)',      'Retraction of: A prior study',         FALSE)
) AS t(case_label, sample_title, expected)
CROSS JOIN LATERAL (
    SELECT sample_title ~* (
        '\ycommittee\y|\ychairs?\y|editorial\s+board|call\s+for\s+papers|' ||
        'acknowledge?ment\s+to\s+reviewers|table\s+of\s+contents|' ||
        'front\s+matter|back\s+matter|(^\s*index\s*$|\s[-–—]\s*index\s*$)|\ypreface\y|\yforeword\y|' ||
        'errat(a|um)|corrigend(a|um)|proceedings\s+of|' ||
        '^\s*(correction\s*(to\y|:)|publisher\s+correction\y|author\s+correction\y)'
    ) AS matches
) m
ORDER BY case_label;

-- =============================================================================
-- 6. Overlap check -- how many distinct PaperIDs are caught by AT LEAST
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
        'front\s+matter|back\s+matter|(^\s*index\s*$|\s[-–—]\s*index\s*$)|\ypreface\y|\yforeword\y|' ||
        'errat(a|um)|corrigend(a|um)|proceedings\s+of|' ||
        '^\s*(correction\s*(to\y|:)|publisher\s+correction\y|author\s+correction\y)'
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
    OR rp."Title" ~* '979-[0-9-]+.*\$31\.00.*ieee.*doi:'
);
