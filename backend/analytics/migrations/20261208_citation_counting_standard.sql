-- =============================================================================
-- Citation-counting standard — Slice 1 of 3 (2026-12-08).
--
-- Standard (confirmed against production via the read-only audit on
-- 2026-12-07, corrected numbers: CS 814/18,733/204, IT 198/5,477/49,
-- NS 70/811/13, SE 76/979/29; university 1,091/23,584/284 -- papers,
-- citations, Q1 respectively):
--   - Researcher level: every paper, its own citations (Google-Scholar
--     style) -- unchanged by this migration, see Slice 2/3.
--   - Unit level (department/college/university): each paper counted ONCE
--     per unit (deduped across co-authors in that unit), citations summed
--     over those distinct papers. A paper co-authored across two
--     departments counts once in EACH department, once at the
--     college/university level.
--   - Department attribution: department_for_paper() (year-rule aware),
--     COUNTING sites only -- access/permission fences are untouched.
--   - Official numbers: "ResearchPaper"."AffiliationVerified" = TRUE only.
--   - Journal quality: latest ranking row per journal only (LATERAL ...
--     ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1), never a
--     plain join to "JournalRankings" (a journal can have several rows,
--     and a plain join both multiplies any SUM() computed in the same
--     FROM clause and lets quartile-FILTER logic match ANY historical
--     ranking year instead of the current one).
--
-- This slice fixes exactly three views -- v_department_stats,
-- v_publication_trends, v_researcher_stats -- and nothing else (views.py's
-- classified_papers()/yearly_breakdown() and the frontend departments
-- header are Slice 1's application-code counterpart, shipped in the same
-- commit but not in this file). v_top_papers/v_paper_details are already
-- compliant (confirmed by the audit) and untouched here.
--
-- BEFORE APPLYING: run
-- 20261208_citation_counting_standard_dump_current_definitions.sql via
-- tools/run_readonly_sql.py and keep its output -- it is the authoritative
-- source for 20261208_citation_counting_standard_rollback.sql (that file's
-- current content is a draft built from this repo's own prior migrations,
-- 20261205b and 20260801; confirm it matches the live dump before
-- trusting it as a rollback, since this repo cannot see production drift).
--
-- Idempotent on re-run: CREATE OR REPLACE for every view.
-- =============================================================================

BEGIN;

-- ---------------------------------------------------------------------------
-- v_department_stats
--   1. dept_papers CTE: added "AffiliationVerified" = TRUE -- papers/Q1-Q4/
--      venue-split counts must be official (verified) papers only, matching
--      every other COUNTING site in the codebase (views.py's kpi_sql/
--      cit_sql, stats.py's _dept_cards_windowed, exports.py's dept_sql).
--   2. total_citations: was COALESCE(sum(rs.total_citations), 0) -- summed
--      v_researcher_stats.total_citations, each member's WHOLE-CAREER
--      per-paper sum (itself about to be fixed in Slice 1, see below, but
--      still the wrong population for a department number) -- double-counts
--      every paper co-authored by two members of the SAME department, and
--      pulls in every paper a member ever had, Al-Baha-affiliated or not.
--      Now: DISTINCT (attributed department, PaperID) via
--      department_for_paper(), verified papers only, citations from
--      v_paper_citations (per-paper, the platform's single citation source
--      of truth), summed once per distinct paper.
--   3. total_researchers/active_researchers/avg_h_index/max_h_index: UNTOUCHED
--      -- "which department is this PERSON in today" (roster, via
--      v_researcher_stats `rs`), a different concept from "which department
--      does this PAPER count toward", deliberately out of scope here.
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- v_publication_trends
--   Was: count(DISTINCT pc."PaperID") for papers (already dedup-safe) but
--   COALESCE(sum(pc.citations), 0) with NO DISTINCT, over a FROM clause that
--   fans out on BOTH same-department co-authorship (Authors/Works_In) AND
--   a plain join to "JournalRankings" (one row per ranking row) --
--   citations multiplied on both axes. q1_papers' FILTER matched that same
--   plain jr join, so a paper counted Q1 if ANY historical ranking row ever
--   said Q1, not the current one. No AffiliationVerified filter at all.
--   Now: DISTINCT (attributed department, PaperID, year) before
--   aggregating (one row per unit regardless of co-author count), LATERAL
--   latest-ranking-year for Q1, verified papers only. Venue-gate logic on
--   Q1 is unchanged (rp."VenueType" only, matching the pre-existing
--   behavior -- no Journals.VenueType fallback was ever applied here, and
--   harmonizing that is out of this slice's scope). Output columns
--   (department_id, department_name, year, papers, citations, q1_papers)
--   unchanged.
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- v_researcher_stats
--   Existing columns' MEANING is unchanged -- total_papers/total_citations/
--   avg_citations_per_paper/q1_papers/etc. still cover every paper this
--   researcher has in our DB, any affiliation/verification status (NOT
--   their Google Scholar profile lifetime total -- that's
--   "Researcher"."CitationsByYear", a different source entirely, used
--   elsewhere; NOT limited to Al-Baha-verified papers either -- that's the
--   new verified_total_papers/verified_total_citations columns below).
--   Only fix: the "JournalRankings" jr join was a PLAIN join -- a fan-out
--   that only affected total_citations/avg_citations_per_paper (the two
--   columns computed via SUM() over the fanned-out rows; every
--   count(DISTINCT ...) column was already fan-out-safe). Switched to the
--   same LATERAL ... LIMIT 1 pattern used everywhere else, which also
--   incidentally fixes q1_papers to use the latest ranking year only
--   (it was already DISTINCT-safe on COUNT, but "any ranking year" was
--   still the wrong quartile for a paper whose journal's ranking changed).
--   New, appended after all existing columns (order/meaning of every column
--   above is otherwise byte-for-byte identical to 20260801's version):
--     verified_total_papers / verified_total_citations -- per-paper,
--     "ResearchPaper"."AffiliationVerified" = TRUE only, citations from
--     v_paper_citations. The only two columns on this view fit to feed an
--     official/unit-level number (Slice 1's department fix sources from
--     these-shaped per-paper totals directly, not from this view, but
--     ai_tools.py/researcher_views.py will switch to reading these in
--     Slice 2/3 rather than Researcher.CitationsByYear).
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_researcher_stats AS
 WITH verified_papers AS (
         SELECT a."UserID" AS user_id,
                count(DISTINCT a."PaperID") AS verified_total_papers,
                COALESCE(sum(pc.citations), 0::bigint) AS verified_total_citations
           FROM "Authors" a
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             JOIN v_paper_citations pc ON pc."PaperID" = a."PaperID"
          WHERE rp."AffiliationVerified" = TRUE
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
