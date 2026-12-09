-- Read-only audit: papers that are actually preprints (never peer-reviewed
-- at the DOI/venue the record carries) -- 2026-12-09. Policy decision:
-- preprints are NOT counted, via the same reversible "ExcludedReason"
-- mechanism as the non-paper-record exclusion
-- (reports/non_paper_scholar_records_audit_2026-12-09.sql), ExcludedReason
-- = 'preprint'. Rows are NEVER deleted.
--
-- Multi-statement: run via tools/run_readonly_sql.py, NEVER the Neon SQL
-- editor (which only shows the first statement's result). Every statement
-- here is a SELECT -- this file makes no writes.
--
-- Three independent, conservative signals, each reported separately (never
-- combined into one score): a paper matching more than one signal is just
-- reported under each -- no row here is ever auto-excluded by this file
-- itself, it only lists candidates for human review via the CSV-approval
-- step (apply_non_paper_exclusion_fix.py, ExcludedReason='preprint').
--
-- IMPORTANT: signal (a)'s DOI-prefix list must be kept in sync BY HAND with
-- backend/preprint_filter.py's PREPRINT_DOI_PREFIXES (same reasoning as
-- non_paper_filter.py's module docstring -- there is no way to share one
-- literal list across SQL and Python). Signal (a) is also the ONLY signal
-- used as an ingestion-time auto-exclude in scrapers/scholar.py and
-- scrapers/orcid.py -- signal (b) (VenueType) is set by a LATER,
-- separate classification pass, never known at scrape time, so it only
-- exists as a retroactive-audit signal here.
--
-- Already-excluded rows (any ExcludedReason, e.g. a non-paper record or an
-- erratum) are EXCLUDED from every candidate list below -- they are already
-- handled, and the point of the review here is new candidates only.
--
-- Every signal's candidate rows are split into three buckets by
-- "AffiliationVerified", same convention as the non-paper audit:
--   NULL  -- pending (not yet reviewed) -- the primary candidate pool.
--   FALSE -- a human/verifier already decided "not Al-Baha" -- still a
--            preprint, but a DIFFERENT disposition than "never reviewed".
--   TRUE  -- a human or the verifier already confirmed this as a real,
--            Al-Baha-affiliated record -- NEVER auto-excluded by this audit
--            or the apply tool -- listed separately so a human can
--            double-check each one (known so far: 3861, 5733 -- Research
--            Square; 5455, 7539 -- Preprints.org).

-- =============================================================================
-- 0. Overall shape, for context against everything below.
-- =============================================================================
SELECT
    COUNT(*) AS total_researchpaper_rows,
    COUNT(*) FILTER (WHERE "ExcludedReason" IS NOT NULL) AS already_excluded,
    COUNT(*) FILTER (WHERE "ExcludedReason" IS NULL AND "AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE "ExcludedReason" IS NULL AND "AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE "ExcludedReason" IS NULL AND "AffiliationVerified" = TRUE) AS verified_true
FROM "ResearchPaper";

-- =============================================================================
-- Signal (a): DOI registrant prefix of a known preprint server. Matches
-- regardless of a leading https://doi.org/ wrapper or case -- "DOI" is
-- normally stored unwrapped/lowercased by the scrapers, but this is
-- defensive against any row written another way (e.g. a manual import).
-- =============================================================================

-- 1a. Counts by AffiliationVerified (already-excluded rows excluded).
SELECT
    COUNT(*) FILTER (WHERE "AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE "AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper"
WHERE "ExcludedReason" IS NULL
  AND lower(TRIM("DOI")) ~* '^(https?://(dx\.)?doi\.org/)?10\.(21203|20944|48550|1101|2139|31219|31234|31235|31222|36227|22541)/';

-- 1b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."VenueType",
    j."JournalName" AS journal_name, rp."AffiliationVerified",
    'doi_prefix' AS signals_hit,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS albaha_authors
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND lower(TRIM(rp."DOI")) ~* '^(https?://(dx\.)?doi\.org/)?10\.(21203|20944|48550|1101|2139|31219|31234|31235|31222|36227|22541)/'
  AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 1c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE,
-- for human double-check only, never auto-excluded.
SELECT
    rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."VenueType",
    j."JournalName" AS journal_name,
    'doi_prefix' AS signals_hit,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS albaha_authors
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND lower(TRIM(rp."DOI")) ~* '^(https?://(dx\.)?doi\.org/)?10\.(21203|20944|48550|1101|2139|31219|31234|31235|31222|36227|22541)/'
  AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Signal (b): "VenueType" = 'Preprint', on the paper itself OR on its
-- linked Journals row (same COALESCE(rp."VenueType", j."VenueType")
-- pattern the venue-gate views already use). Retroactive-only -- VenueType
-- is set by a later classification pass, never at scrape time.
-- =============================================================================

-- 2a. Counts by AffiliationVerified (already-excluded rows excluded).
SELECT
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND COALESCE(rp."VenueType", j."VenueType") = 'Preprint';

-- 2b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."VenueType",
    j."JournalName" AS journal_name, rp."AffiliationVerified",
    'venue_type' AS signals_hit,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS albaha_authors
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND COALESCE(rp."VenueType", j."VenueType") = 'Preprint'
  AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 2c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE.
SELECT
    rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."VenueType",
    j."JournalName" AS journal_name,
    'venue_type' AS signals_hit,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS albaha_authors
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND COALESCE(rp."VenueType", j."VenueType") = 'Preprint'
  AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Signal (c): venue/journal name itself names a preprint server (catches a
-- preprint whose DOI was never captured, or was assigned under a different
-- registrant, but whose venue name betrays it).
-- =============================================================================

-- 3a. Counts by AffiliationVerified (already-excluded rows excluded).
SELECT
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" IS NULL) AS pending_null,
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" = FALSE) AS verified_false,
    COUNT(*) FILTER (WHERE rp."AffiliationVerified" = TRUE)  AS verified_true
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND j."JournalName" ~* 'arxiv|biorxiv|medrxiv|ssrn|research\s+square|preprints\.org|techrxiv|authorea';

-- 3b. Candidate rows (AffiliationVerified IS NULL OR FALSE).
SELECT
    rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."VenueType",
    j."JournalName" AS journal_name, rp."AffiliationVerified",
    'venue_name' AS signals_hit,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS albaha_authors
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND j."JournalName" ~* 'arxiv|biorxiv|medrxiv|ssrn|research\s+square|preprints\.org|techrxiv|authorea'
  AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
ORDER BY rp."PaperID";

-- 3c. AffiliationVerified = TRUE rows matching this signal -- SEPARATE.
SELECT
    rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."VenueType",
    j."JournalName" AS journal_name,
    'venue_name' AS signals_hit,
    (SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName",
                                          TRIM(COALESCE(u."FirstName", '') || ' ' || COALESCE(u."LastName", ''))),
                        ', ')
     FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
     WHERE a."PaperID" = rp."PaperID") AS albaha_authors
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
  AND j."JournalName" ~* 'arxiv|biorxiv|medrxiv|ssrn|research\s+square|preprints\.org|techrxiv|authorea'
  AND rp."AffiliationVerified" = TRUE
ORDER BY rp."PaperID";

-- =============================================================================
-- Regression check: the DOI-prefix regex (signal a) matches every known
-- preprint-server prefix and does NOT match a plain journal DOI or a
-- numerically-longer prefix that merely starts with the same digits. Pure
-- literal-string checks -- no table access, safe to run anywhere. Expect
-- every row's "matches" column to equal "expected".
-- =============================================================================
SELECT * FROM (VALUES
    ('Research Square',        '10.21203/rs.3.rs-123456/v1',        TRUE),
    ('Preprints.org',          '10.20944/preprints202001.0001.v1',  TRUE),
    ('arXiv',                  '10.48550/arXiv.2101.00001',         TRUE),
    ('bioRxiv/medRxiv',        '10.1101/2020.01.01.900001',         TRUE),
    ('SSRN',                   '10.2139/ssrn.1234567',              TRUE),
    ('OSF Preprints',          '10.31219/osf.io/abc12',             TRUE),
    ('PsyArXiv',               '10.31234/osf.io/abc12',             TRUE),
    ('SocArXiv',               '10.31235/osf.io/abc12',             TRUE),
    ('OSF family alt',         '10.31222/osf.io/abc12',             TRUE),
    ('TechRxiv',               '10.36227/techrxiv.12345678.v1',     TRUE),
    ('Authorea',               '10.22541/au.123456789.v1',          TRUE),
    ('https wrapper + case',   'https://doi.org/10.21203/RS.3.RS-1', TRUE),
    ('real journal DOI',       '10.1109/access.2023.1234567',       FALSE),
    ('longer prefix, no slash collision', '10.212031/something',    FALSE)
) AS t(case_label, sample_doi, expected)
CROSS JOIN LATERAL (
    SELECT lower(sample_doi) ~* '^(https?://(dx\.)?doi\.org/)?10\.(21203|20944|48550|1101|2139|31219|31234|31235|31222|36227|22541)/' AS matches
) m
ORDER BY case_label;

-- =============================================================================
-- 4. Overlap check -- how many distinct PaperIDs are caught by AT LEAST ONE
-- signal above (already-excluded rows excluded, AffiliationVerified IS
-- NULL OR FALSE only), to see the real, de-duplicated candidate-pool size
-- before any exclusion CSV is built by hand from all of the above.
-- =============================================================================
SELECT COUNT(*) AS distinct_candidate_papers_any_signal
FROM "ResearchPaper" rp
LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
WHERE rp."ExcludedReason" IS NULL
AND (rp."AffiliationVerified" IS NULL OR rp."AffiliationVerified" = FALSE)
AND (
    lower(TRIM(rp."DOI")) ~* '^(https?://(dx\.)?doi\.org/)?10\.(21203|20944|48550|1101|2139|31219|31234|31235|31222|36227|22541)/'
    OR COALESCE(rp."VenueType", j."VenueType") = 'Preprint'
    OR j."JournalName" ~* 'arxiv|biorxiv|medrxiv|ssrn|research\s+square|preprints\.org|techrxiv|authorea'
);
