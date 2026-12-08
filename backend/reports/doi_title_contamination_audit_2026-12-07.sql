-- DOI/title contamination audit -- read-only, run via:
--   DATABASE_URL=... python backend/tools/run_readonly_sql.py backend/reports/doi_title_contamination_audit_2026-12-07.sql
--
-- Context: PaperID 5973 (Source='Scholar', PubYear=2024) carries DOI
-- 10.1016/j.comnet.2022.108836, which actually belongs to a different 2022
-- Computer Networks paper (Shahraki/Abbasi/Taherkordi/Jurcut). This script
-- looks for the same signature elsewhere: a stored DOI whose own cached
-- provider metadata (PaperMetadataJob.ResultPayload -- already in the DB
-- from earlier Add-Paper-by-DOI lookups, so this needs no network) disagrees
-- on year/authors with the record it's attached to, plus the structural
-- fingerprint of how PaperID 5973 itself was ingested: one unsplit
-- Authors.AuthorNameRaw string with AuthorOrder NULL (scrapers/
-- scholar_new_papers.py's/scholar.py's raw Scholar-author-string insert,
-- before any author-splitting pass ever ran on it).
--
-- NOTE: PaperMetadataJob only has cached metadata for a DOI that was
-- independently looked up through the Add-Paper-by-DOI flow at some point --
-- this audit can only PROVE a mismatch where that coincidence happened. The
-- structural-fingerprint queries (3, 4) do not depend on that and cover the
-- full at-risk population regardless.

-- Statement 1: counts summary
SELECT
    (SELECT COUNT(*) FROM "ResearchPaper" WHERE "DOI" IS NOT NULL AND "DOI" <> '') AS papers_with_doi,
    (SELECT COUNT(*) FROM "ResearchPaper" WHERE "DOI" IS NOT NULL AND "DOI" <> ''
        AND "DoiResolvedBy" IS NOT NULL) AS doi_resolved_by_live_verifier_path,
    (SELECT COUNT(*) FROM "ResearchPaper" WHERE "DOI" IS NOT NULL AND "DOI" <> ''
        AND "DoiResolvedBy" IS NULL AND "Source" = 'Scholar') AS scholar_doi_no_provenance_column,
    (SELECT COUNT(*) FROM "Authors" WHERE "AuthorOrder" IS NULL) AS authors_rows_authororder_null,
    (SELECT COUNT(*) FROM "Authors"
        WHERE "AuthorNameRaw" LIKE '%,%' AND "AuthorNameRaw" ~ '[0-9]') AS authors_rows_unsplit_signature;

-- Statement 2: year mismatch vs cached provider metadata for the SAME DOI (no network)
SELECT
    rp."PaperID", rp."Title", rp."PubYear" AS our_pubyear, rp."Source",
    rp."DOI", rp."DoiResolvedBy", rp."DoiResolvedAt",
    rp."AffiliationVerified", rp."VerificationSource",
    pmj."ResultPayload"->>'year' AS cached_doi_year,
    pmj."ResultPayload"->>'paper_title' AS cached_doi_title,
    pmj."CompletedAt" AS cache_completed_at
FROM "ResearchPaper" rp
JOIN "PaperMetadataJob" pmj
    ON pmj."Status" = 'SUCCEEDED'
    AND lower(trim(pmj."Doi")) = lower(trim(rp."DOI"))
WHERE rp."DOI" IS NOT NULL AND rp."DOI" <> ''
  AND rp."PubYear" IS NOT NULL
  AND (pmj."ResultPayload"->>'year') ~ '^\d+$'
  AND ABS(rp."PubYear" - (pmj."ResultPayload"->>'year')::int) > 1
ORDER BY rp."PaperID";

-- Statement 3: zero author-surname overlap vs cached provider metadata for the SAME DOI (no network)
WITH our_authors AS (
    SELECT a."PaperID",
           string_agg(lower(a."AuthorNameRaw"), ' | ') AS raw_names
    FROM "Authors" a
    WHERE a."AuthorNameRaw" IS NOT NULL AND a."AuthorNameRaw" <> ''
    GROUP BY a."PaperID"
),
cached AS (
    SELECT rp."PaperID", rp."Title", rp."PubYear", rp."Source", rp."DOI",
           rp."DoiResolvedBy", rp."AffiliationVerified", rp."VerificationSource",
           pmj."ResultPayload"->'authors' AS cached_authors,
           pmj."ResultPayload"->>'paper_title' AS cached_doi_title
    FROM "ResearchPaper" rp
    JOIN "PaperMetadataJob" pmj
        ON pmj."Status" = 'SUCCEEDED'
        AND lower(trim(pmj."Doi")) = lower(trim(rp."DOI"))
    WHERE rp."DOI" IS NOT NULL AND rp."DOI" <> ''
)
SELECT c."PaperID", c."Title", c."PubYear", c."Source", c."DOI",
       c."DoiResolvedBy", c."AffiliationVerified", c."VerificationSource",
       oa.raw_names AS our_author_names, c.cached_authors, c.cached_doi_title
FROM cached c
LEFT JOIN our_authors oa ON oa."PaperID" = c."PaperID"
WHERE oa.raw_names IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM jsonb_array_elements_text(c.cached_authors) AS cand_name
      WHERE oa.raw_names LIKE '%' || lower(split_part(trim(cand_name), ' ', -1)) || '%'
  )
ORDER BY c."PaperID";

-- Statement 4: structural fingerprint (unsplit AuthorNameRaw and/or AuthorOrder NULL),
-- grouped by AffiliationVerified -- the at-risk population regardless of whether
-- PaperMetadataJob happens to have a cached cross-check for that DOI.
SELECT
    rp."AffiliationVerified",
    COUNT(DISTINCT rp."PaperID") AS paper_count,
    COUNT(*) FILTER (WHERE rp."DOI" IS NOT NULL AND rp."DOI" <> '') AS of_which_have_doi,
    COUNT(*) FILTER (WHERE rp."DoiResolvedBy" IS NOT NULL) AS of_which_doi_via_live_verifier
FROM "ResearchPaper" rp
JOIN "Authors" a ON a."PaperID" = rp."PaperID"
WHERE a."AuthorOrder" IS NULL
   OR (a."AuthorNameRaw" LIKE '%,%' AND a."AuthorNameRaw" ~ '[0-9]')
GROUP BY rp."AffiliationVerified"
ORDER BY rp."AffiliationVerified";

-- Statement 5: statement-4 population, row detail (same filter, ungrouped)
SELECT
    rp."PaperID", rp."Title", rp."PubYear", rp."Source", rp."DOI",
    rp."DoiResolvedBy", rp."DoiResolvedAt",
    rp."AffiliationVerified", rp."VerificationSource",
    a."AuthorLinkID", a."UserID", a."AuthorOrder", a."AuthorNameRaw"
FROM "ResearchPaper" rp
JOIN "Authors" a ON a."PaperID" = rp."PaperID"
WHERE a."AuthorOrder" IS NULL
   OR (a."AuthorNameRaw" LIKE '%,%' AND a."AuthorNameRaw" ~ '[0-9]')
ORDER BY rp."AffiliationVerified" NULLS FIRST, rp."PaperID";

-- Statement 6: anchor row -- the confirmed case, full detail, for sanity-checking
-- the queries above against a known-bad row.
SELECT
    rp."PaperID", rp."Title", rp."PubYear", rp."Source", rp."DOI",
    rp."DoiResolvedBy", rp."DoiResolvedAt", rp."RawData_Log"->>'authors' AS scraped_authors_raw,
    rp."AffiliationVerified", rp."VerificationSource",
    a."AuthorLinkID", a."UserID", a."AuthorOrder", a."AuthorNameRaw"
FROM "ResearchPaper" rp
JOIN "Authors" a ON a."PaperID" = rp."PaperID"
WHERE rp."PaperID" = 5973;
