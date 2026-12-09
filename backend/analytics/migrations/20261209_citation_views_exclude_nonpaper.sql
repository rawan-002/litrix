-- =============================================================================
-- v_department_stats / v_publication_trends / v_researcher_stats --
-- exclude non-paper Scholar-imported records (2026-12-09).
--
-- Companion to backend/migrations/20261209_researchpaper_excluded.sql (the
-- "ResearchPaper"."ExcludedReason"/"ExcludedAt" columns) and
-- backend/non_paper_filter.py. These three views each hardcode
-- rp."AffiliationVerified" = TRUE as their "official paper" gate (see
-- 20261208_citation_counting_standard.sql) but never checked
-- "ExcludedReason" -- a committee page / editorial board / call-for-papers
-- junk row imported from a Google Scholar profile could still be
-- AffiliationVerified = TRUE (5 of the 34 rows in the 2026-12-09 approved
-- exclusion list are) and inflate department/university/researcher totals.
-- "Exclusion" and "affiliation" are independent concepts -- a junk row is
-- never a real paper no matter which verification state it carries, same
-- principle as analytics/stats.py's verified_affil_clause()/
-- active_affil_clause() unconditional fix.
--
-- v_department_stats (dept_papers/dept_citations CTEs) and
-- v_publication_trends (dept_year_papers CTE) both use a plain WHERE on
-- "ResearchPaper" rp, so AND rp."ExcludedReason" IS NULL is a direct
-- addition alongside their existing AffiliationVerified check.
--
-- v_researcher_stats is different: its total_papers/total_citations/
-- q1_papers/etc. columns are DELIBERATELY unfiltered by AffiliationVerified
-- (every paper the researcher has, any state -- see that view's own
-- comment), via a LEFT JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
-- with no verification filter at all. Filtering by adding
-- "rp."ExcludedReason" IS NULL" to a WHERE clause (or to rp's own ON
-- clause) would be wrong here: when a user's ONLY paper is excluded, rp's
-- LEFT JOIN still finds that row (it exists, it's just excluded), so
-- rp."ExcludedReason" would be NOT NULL and a WHERE/ON filter on rp itself
-- correctly drops it -- EXCEPT v_paper_citations "pc" is joined
-- independently off "a"."PaperID", not off rp, so an excluded paper would
-- still contribute its citations via pc even after rp is filtered. The
-- correct fix is one level up: restrict which "Authors" rows flow into BOTH
-- rp and pc by adding the exclusion check to the "a" join's own ON clause
-- (an EXISTS against "ResearchPaper", not a reference to the as-yet-
-- unresolved rp alias) -- this is LEFT JOIN "Authors" a, so a user with
-- every paper excluded still appears in the output with zero counts
-- (same "roster preserved, contribution dropped" behavior the rest of this
-- view already relies on for a researcher with literally zero papers).
--
-- Idempotent on re-run: CREATE OR REPLACE for every view.
--
-- NOT YET APPLIED ANYWHERE -- written against the exact definitions in
-- 20261208_citation_counting_standard.sql (read in full from this repo),
-- but NOT validated against litrix_mt_test: that database has zero SQL
-- views defined (confirmed via information_schema.views), including
-- v_paper_citations/v_researcher_h_index, which v_department_stats/
-- v_publication_trends/v_researcher_stats all depend on and which this
-- repo has no tracked CREATE VIEW statement for at all (production/Neon-
-- only, pre-dating migration tracking). Review by eye before applying to
-- Neon; this migration cannot be run through tools/run_migration.py
-- locally the way every other migration in this project has been.
-- =============================================================================

BEGIN;

CREATE OR REPLACE VIEW v_department_stats AS
 WITH dept_papers AS (
         SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
            count(DISTINCT rp."PaperID") AS total_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType")::text ~~* 'Conference%'::text) AS conference_papers,
            count(DISTINCT rp."PaperID") FILTER (
                WHERE COALESCE(rp."VenueType", j."VenueType") IS NULL
                   OR (COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text
                       AND COALESCE(rp."VenueType", j."VenueType")::text NOT IN ('Book'::text, 'Preprint'::text))) AS journal_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q1'::text
                AND (COALESCE(rp."VenueType", j."VenueType") IS NULL
                     OR (COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text
                         AND COALESCE(rp."VenueType", j."VenueType")::text NOT IN ('Book'::text, 'Preprint'::text)))) AS total_q1_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q2'::text
                AND (COALESCE(rp."VenueType", j."VenueType") IS NULL
                     OR (COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text
                         AND COALESCE(rp."VenueType", j."VenueType")::text NOT IN ('Book'::text, 'Preprint'::text)))) AS total_q2_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q3'::text
                AND (COALESCE(rp."VenueType", j."VenueType") IS NULL
                     OR (COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text
                         AND COALESCE(rp."VenueType", j."VenueType")::text NOT IN ('Book'::text, 'Preprint'::text)))) AS total_q3_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q4'::text
                AND (COALESCE(rp."VenueType", j."VenueType") IS NULL
                     OR (COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text
                         AND COALESCE(rp."VenueType", j."VenueType")::text NOT IN ('Book'::text, 'Preprint'::text)))) AS total_q4_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE rp."Indexing"::text = 'Scopus'::text OR lr."Quartile" IS NOT NULL) AS total_scopus_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE rp."Indexing"::text = 'ISI'::text) AS total_isi_papers
           FROM "Works_In" w
             JOIN "Authors" a ON a."UserID" = w."UserID"
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
             LEFT JOIN LATERAL ( SELECT "JournalRankings"."Quartile"
                   FROM "JournalRankings"
                  WHERE "JournalRankings"."JournalID" = rp."JournalID"
                  ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
                 LIMIT 1) lr ON true
          WHERE w."IsCurrentPosition" = true
            AND rp."AffiliationVerified" = TRUE
            AND rp."ExcludedReason" IS NULL
          GROUP BY department_for_paper(w."DepartmentID", rp."PubYear")
        ),
      dept_citations AS (
         SELECT DISTINCT
                department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
                rp."PaperID",
                pc.citations
           FROM "Works_In" w
             JOIN "Authors" a ON a."UserID" = w."UserID"
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
          WHERE w."IsCurrentPosition" = true
            AND rp."AffiliationVerified" = TRUE
            AND rp."ExcludedReason" IS NULL
        ),
      dept_citations_agg AS (
         SELECT department_id, COALESCE(SUM(citations), 0) AS total_citations
           FROM dept_citations
          GROUP BY department_id
        )
 SELECT d."DepartmentID" AS department_id,
    d."DepartmentName" AS department_name,
    d."CollegeID" AS college_id,
    count(DISTINCT rs.user_id) AS total_researchers,
    count(DISTINCT rs.user_id) FILTER (WHERE rs.last_synced_at IS NOT NULL) AS active_researchers,
    COALESCE(dp.total_papers, 0::bigint)::numeric AS total_papers,
    COALESCE(dca.total_citations, 0)::numeric AS total_citations,
    COALESCE(dp.total_q1_papers, 0::bigint)::numeric AS total_q1_papers,
    COALESCE(dp.total_scopus_papers, 0::bigint)::numeric AS total_scopus_papers,
    COALESCE(dp.total_isi_papers, 0::bigint)::numeric AS total_isi_papers,
    COALESCE(round(avg(rs.h_index), 1), 0::numeric) AS avg_h_index,
    COALESCE(max(rs.h_index), 0) AS max_h_index,
    COALESCE(dp.journal_papers, 0::bigint) AS journal_papers,
    COALESCE(dp.conference_papers, 0::bigint) AS conference_papers,
    COALESCE(dp.total_q2_papers, 0::bigint) AS total_q2_papers,
    COALESCE(dp.total_q3_papers, 0::bigint) AS total_q3_papers,
    COALESCE(dp.total_q4_papers, 0::bigint) AS total_q4_papers
   FROM "Department" d
     LEFT JOIN v_researcher_stats rs ON rs.department_id = d."DepartmentID"
     LEFT JOIN dept_papers dp ON dp.department_id = d."DepartmentID"
     LEFT JOIN dept_citations_agg dca ON dca.department_id = d."DepartmentID"
  GROUP BY d."DepartmentID", d."DepartmentName", d."CollegeID", dp.total_papers, dp.journal_papers, dp.conference_papers, dp.total_q1_papers, dp.total_q2_papers, dp.total_q3_papers, dp.total_q4_papers, dp.total_scopus_papers, dp.total_isi_papers, dca.total_citations;

CREATE OR REPLACE VIEW v_publication_trends AS
 WITH dept_year_papers AS (
         SELECT DISTINCT
                department_for_paper(w."DepartmentID", pc."PubYear") AS department_id,
                pc."PaperID",
                pc."PubYear" AS year,
                pc.citations,
                (lr."Quartile"::text = 'Q1'::text
                 AND (rp."VenueType" IS NULL
                      OR (rp."VenueType"::text !~~* 'Conference%'::text
                          AND rp."VenueType"::text NOT IN ('Book'::text, 'Preprint'::text)))
                ) AS is_q1
           FROM v_paper_citations pc
             JOIN "Authors" a ON a."PaperID" = pc."PaperID"
             JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = true
             JOIN "ResearchPaper" rp ON rp."PaperID" = pc."PaperID"
             LEFT JOIN LATERAL ( SELECT "JournalRankings"."Quartile"
                   FROM "JournalRankings"
                  WHERE "JournalRankings"."JournalID" = rp."JournalID"
                  ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
                 LIMIT 1) lr ON true
          WHERE pc."PubYear" IS NOT NULL
            AND rp."AffiliationVerified" = TRUE
            AND rp."ExcludedReason" IS NULL
        )
 SELECT ad."DepartmentID" AS department_id,
    ad."DepartmentName" AS department_name,
    dyp.year,
    count(*) AS papers,
    COALESCE(sum(dyp.citations), 0::bigint) AS citations,
    count(*) FILTER (WHERE dyp.is_q1) AS q1_papers
   FROM dept_year_papers dyp
     JOIN "Department" ad ON ad."DepartmentID" = dyp.department_id
  GROUP BY ad."DepartmentID", ad."DepartmentName", dyp.year;

CREATE OR REPLACE VIEW v_researcher_stats AS
 WITH verified_papers AS (
         SELECT a."UserID" AS user_id,
                count(DISTINCT a."PaperID") AS verified_total_papers,
                COALESCE(sum(pc.citations), 0::bigint) AS verified_total_citations
           FROM "Authors" a
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             JOIN v_paper_citations pc ON pc."PaperID" = a."PaperID"
          WHERE rp."AffiliationVerified" = TRUE
            AND rp."ExcludedReason" IS NULL
          GROUP BY a."UserID"
        )
 SELECT u."UserID" AS user_id,
    u."FullName_Ar" AS full_name_ar,
    COALESCE(
        NULLIF(u."ScholarDisplayName", ''::text),
        NULLIF(TRIM(BOTH FROM concat_ws(' '::text, u."FirstName", u."MiddleName", u."LastName")), ''::text)
    ) AS full_name_en,
    u."Scholar_ID" AS scholar_id,
    r."ORCID_ID" AS orcid_id,
    r."OpenAlex_AuthorID" AS openalex_author_id,
    r."AcademicRank" AS academic_rank,
    r."LastSyncedAt" AS last_synced_at,
    d."DepartmentID" AS department_id,
    d."DepartmentName" AS department_name,
    count(DISTINCT a."PaperID") AS total_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE pc."PubYear"::numeric >= (EXTRACT(year FROM CURRENT_DATE) - 4::numeric)) AS papers_last_5_years,
    COALESCE(sum(pc.citations), 0::bigint) AS total_citations,
        CASE
            WHEN count(DISTINCT a."PaperID") = 0 THEN 0::numeric
            ELSE round(COALESCE(sum(pc.citations), 0::bigint)::numeric / count(DISTINCT a."PaperID")::numeric, 2)
        END AS avg_citations_per_paper,
    COALESCE(hi.h_index, 0) AS h_index,
    min(pc."PubYear") AS first_pub_year,
    max(pc."PubYear") AS last_pub_year,
    count(DISTINCT a."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q1'::text
        AND (rp."VenueType" IS NULL
             OR (rp."VenueType"::text !~~* 'Conference%'::text AND rp."VenueType"::text NOT IN ('Book'::text, 'Preprint'::text)))) AS q1_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Source"::text = 'Both'::text) AS cross_validated_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Indexing"::text = 'Scopus'::text OR lr."Quartile" IS NOT NULL) AS scopus_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Indexing"::text = 'ISI'::text) AS isi_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Source"::text = 'Manual'::text) AS manual_papers,
    COALESCE(vp.verified_total_papers, 0) AS verified_total_papers,
    COALESCE(vp.verified_total_citations, 0) AS verified_total_citations
   FROM "Users" u
     JOIN "Researcher" r ON r."UserID" = u."UserID"
     LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = true
     LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
     LEFT JOIN "Authors" a ON a."UserID" = u."UserID"
        AND EXISTS (
            SELECT 1 FROM "ResearchPaper" rpna
             WHERE rpna."PaperID" = a."PaperID"
               AND rpna."ExcludedReason" IS NULL
        )
     LEFT JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
     LEFT JOIN v_paper_citations pc ON pc."PaperID" = a."PaperID"
     LEFT JOIN LATERAL ( SELECT "JournalRankings"."Quartile"
           FROM "JournalRankings"
          WHERE "JournalRankings"."JournalID" = rp."JournalID"
          ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
         LIMIT 1) lr ON true
     LEFT JOIN v_researcher_h_index hi ON hi."UserID" = u."UserID"
     LEFT JOIN verified_papers vp ON vp.user_id = u."UserID"
  WHERE u."UserType"::text = 'Researcher'::text
  GROUP BY u."UserID", u."FullName_Ar", u."ScholarDisplayName", u."FirstName", u."MiddleName", u."LastName", u."Scholar_ID", r."ORCID_ID", r."OpenAlex_AuthorID", r."AcademicRank", r."LastSyncedAt", d."DepartmentID", d."DepartmentName", hi.h_index, vp.verified_total_papers, vp.verified_total_citations;

COMMIT;
