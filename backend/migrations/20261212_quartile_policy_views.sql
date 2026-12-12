-- Rankings policy item 3, last step: replace the LATERAL "JournalRankings"
-- quartile rule with paper_quartile("JournalID", "PubYear")
-- (migrations/20261212_paper_quartile_function.sql) in the 5 real,
-- currently-deployed SQL views -- v_top_papers, v_paper_details,
-- v_department_stats, v_researcher_stats, v_publication_trends.
--
-- Rebased VERBATIM on backend/reports/views_dump_before_quartile_policy_
-- 2026-12-12.txt (a fresh production/Neon pg_get_viewdef() dump taken
-- right before this migration was written) -- every column, alias,
-- join, WHERE/FILTER clause, and GROUP BY list below is byte-for-byte
-- identical to that dump except for the one substitution each view
-- needed. In particular this preserves, unchanged: v_top_papers/
-- v_paper_details's "ExcludedReason" IS NULL filter; v_department_stats/
-- v_researcher_stats/v_publication_trends's "AffiliationVerified" = true
-- AND "ExcludedReason" IS NULL filter; and every department_for_paper()
-- call. If production has drifted since that dump, re-dump
-- (migrations/20261212_dump_view_definitions_before_quartile_policy.sql)
-- and rebase this file again before applying -- do not apply blind.
--
-- The substitution, same rule as the Python call sites (see the
-- "Rankings policy item 3" commit covering analytics/*.py):
--   * v_top_papers, v_paper_details: ImpactFactor is ALSO selected from
--     the same LATERAL -- kept, trimmed to ImpactFactor only ("jr"
--     alias kept so the SELECT list's "jr."ImpactFactor"" stays valid);
--     "jr."Quartile"" -> paper_quartile(rp."JournalID", rp."PubYear").
--   * v_department_stats, v_researcher_stats, v_publication_trends:
--     the LATERAL ("lr" alias) selected ONLY "Quartile" -- removed
--     entirely; every "lr."Quartile"" reference ->
--     paper_quartile(rp."JournalID", rp."PubYear") (v_publication_trends
--     has no "rp" alias in its SELECT list itself but its "dept_year_papers"
--     CTE already joins "ResearchPaper rp", so the same alias is reused
--     there). No GROUP BY list needed a change: every reference is
--     either inside an aggregate FILTER (doesn't need to appear in
--     GROUP BY) or, for v_top_papers/v_paper_details, a plain SELECT
--     column with no GROUP BY in that view at all.
--
-- Idempotent on re-run: CREATE OR REPLACE VIEW.
--
-- NOT YET APPLIED to production -- per the user's explicit "I run all
-- production SQL myself" instruction. Verify (…_verify.sql) against
-- litrix_mt_test first; rollback (…_rollback.sql) restores the exact
-- pre-quartile-policy definitions verbatim from the dump if needed.

BEGIN;

CREATE OR REPLACE VIEW v_top_papers AS
 SELECT rp."PaperID" AS paper_id,
    rp."Title" AS title,
    rp."PubYear" AS pub_year,
    rp."DOI" AS doi,
    rp."Source" AS source,
    rp."Indexing" AS indexing,
    pc.citations,
    pc.citations_by_year,
    j."JournalName" AS journal_name,
    paper_quartile(rp."JournalID", rp."PubYear")::character varying(5) AS quartile,
    jr."ImpactFactor" AS impact_factor,
    ( SELECT u."FullName_Ar"
           FROM "Authors" a
             JOIN "Users" u ON u."UserID" = a."UserID"
          WHERE a."PaperID" = rp."PaperID"
          ORDER BY a."AuthorOrder", a."UserID"
         LIMIT 1) AS primary_author_ar,
    rp."ScrapedAt" AS scraped_at
   FROM "ResearchPaper" rp
     JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
     LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
     LEFT JOIN LATERAL ( SELECT "JournalRankings"."ImpactFactor"
           FROM "JournalRankings"
          WHERE "JournalRankings"."JournalID" = rp."JournalID"
          ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
         LIMIT 1) jr ON true
  WHERE rp."ExcludedReason" IS NULL;

CREATE OR REPLACE VIEW v_paper_details AS
 WITH first_author AS (
         SELECT DISTINCT ON (a."PaperID") a."PaperID",
            a."UserID"
           FROM "Authors" a
          ORDER BY a."PaperID", a."AuthorOrder", a."UserID"
        ), albaha_authors AS (
         SELECT a."PaperID",
            string_agg(COALESCE(u."FullName_Ar", TRIM(BOTH FROM concat_ws(' '::text, u."FirstName", u."LastName"))::character varying)::text, '، '::text ORDER BY a."AuthorOrder") AS authors_ar,
            string_agg(COALESCE(u."FullName_Ar", TRIM(BOTH FROM concat_ws(' '::text, u."FirstName", u."LastName"))::character varying)::text || ' (جامعة الباحة)'::text, '، '::text ORDER BY a."AuthorOrder") AS authors_with_affil
           FROM "Authors" a
             JOIN "Users" u ON u."UserID" = a."UserID"
          GROUP BY a."PaperID"
        ), external_authors AS (
         SELECT ea."PaperID",
            string_agg(COALESCE(ea."FullName", ''::character varying)::text || COALESCE((' ('::text || ea."Affiliation"::text) || ')'::text, ''::text), '، '::text) AS authors_with_affil
           FROM "ExternalAuthors" ea
          GROUP BY ea."PaperID"
        ), raw_scraped_authors AS (
         SELECT rp_1."PaperID",
                CASE
                    WHEN jsonb_typeof(rp_1."RawData_Log" -> 'authors'::text) = 'string'::text THEN rp_1."RawData_Log" ->> 'authors'::text
                    WHEN jsonb_typeof(rp_1."RawData_Log" -> 'authors'::text) = 'array'::text THEN ( SELECT string_agg(COALESCE(jsonb_array_elements.value ->> 'name'::text, jsonb_array_elements.value ->> 'display_name'::text, jsonb_array_elements.value::text), ', '::text) AS string_agg
                       FROM jsonb_array_elements(rp_1."RawData_Log" -> 'authors'::text) jsonb_array_elements(value))
                    WHEN jsonb_typeof(rp_1."RawData_Log" -> 'authorships'::text) = 'array'::text THEN ( SELECT string_agg((jsonb_array_elements.value -> 'author'::text) ->> 'display_name'::text, ', '::text) AS string_agg
                       FROM jsonb_array_elements(rp_1."RawData_Log" -> 'authorships'::text) jsonb_array_elements(value))
                    ELSE NULL::text
                END AS authors_raw
           FROM "ResearchPaper" rp_1
        )
 SELECT rp."PaperID" AS paper_id,
    rp."Title" AS title,
    rp."PubYear" AS pub_year,
    rp."DOI" AS doi,
    rp."Source" AS source,
    rp."Indexing" AS indexing,
    pc.citations,
    j."JournalName" AS journal_name,
    COALESCE(rp."VenueType", j."VenueType") AS venue_type,
    paper_quartile(rp."JournalID", rp."PubYear")::character varying(5) AS quartile,
    jr."ImpactFactor" AS impact_factor,
    fa."UserID" AS first_author_user_id,
    d."DepartmentID" AS department_id,
    d."DepartmentName" AS department_name,
    aa.authors_ar,
    aa.authors_with_affil AS albaha_authors,
    ext.authors_with_affil AS external_authors,
    NULLIF(TRIM(BOTH FROM rsa.authors_raw), ''::text) AS all_authors_en,
    rsa.authors_raw AS all_authors_combined
   FROM "ResearchPaper" rp
     LEFT JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
     LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
     LEFT JOIN LATERAL ( SELECT "JournalRankings"."ImpactFactor"
           FROM "JournalRankings"
          WHERE "JournalRankings"."JournalID" = rp."JournalID"
          ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
         LIMIT 1) jr ON true
     LEFT JOIN first_author fa ON fa."PaperID" = rp."PaperID"
     LEFT JOIN "Works_In" w ON w."UserID" = fa."UserID" AND w."IsCurrentPosition" = true
     LEFT JOIN "Department" d ON d."DepartmentID" = department_for_paper(w."DepartmentID", rp."PubYear")
     LEFT JOIN albaha_authors aa ON aa."PaperID" = rp."PaperID"
     LEFT JOIN external_authors ext ON ext."PaperID" = rp."PaperID"
     LEFT JOIN raw_scraped_authors rsa ON rsa."PaperID" = rp."PaperID"
  WHERE rp."ExcludedReason" IS NULL;

CREATE OR REPLACE VIEW v_department_stats AS
 WITH dept_papers AS (
         SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
            count(DISTINCT rp."PaperID") AS total_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType")::text ~~* 'Conference%'::text) AS conference_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text]))) AS journal_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q1'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q1_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q2'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q2_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q3'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q3_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q4'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q4_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE rp."Indexing"::text = 'Scopus'::text OR paper_quartile(rp."JournalID", rp."PubYear") IS NOT NULL) AS total_scopus_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE rp."Indexing"::text = 'ISI'::text) AS total_isi_papers
           FROM "Works_In" w
             JOIN "Authors" a ON a."UserID" = w."UserID"
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
          WHERE w."IsCurrentPosition" = true AND rp."AffiliationVerified" = true AND rp."ExcludedReason" IS NULL
          GROUP BY (department_for_paper(w."DepartmentID", rp."PubYear"))
        ), dept_citations AS (
         SELECT DISTINCT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
            rp."PaperID",
            pc.citations
           FROM "Works_In" w
             JOIN "Authors" a ON a."UserID" = w."UserID"
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
          WHERE w."IsCurrentPosition" = true AND rp."AffiliationVerified" = true AND rp."ExcludedReason" IS NULL
        ), dept_citations_agg AS (
         SELECT dept_citations.department_id,
            COALESCE(sum(dept_citations.citations), 0::bigint) AS total_citations
           FROM dept_citations
          GROUP BY dept_citations.department_id
        )
 SELECT d."DepartmentID" AS department_id,
    d."DepartmentName" AS department_name,
    d."CollegeID" AS college_id,
    count(DISTINCT rs.user_id) AS total_researchers,
    count(DISTINCT rs.user_id) FILTER (WHERE rs.last_synced_at IS NOT NULL) AS active_researchers,
    COALESCE(dp.total_papers, 0::bigint)::numeric AS total_papers,
    COALESCE(dca.total_citations, 0::bigint)::numeric AS total_citations,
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

CREATE OR REPLACE VIEW v_researcher_stats AS
 WITH verified_papers AS (
         SELECT a_1."UserID" AS user_id,
            count(DISTINCT a_1."PaperID") AS verified_total_papers,
            COALESCE(sum(pc_1.citations), 0::bigint) AS verified_total_citations
           FROM "Authors" a_1
             JOIN "ResearchPaper" rp_1 ON rp_1."PaperID" = a_1."PaperID"
             JOIN v_paper_citations pc_1 ON pc_1."PaperID" = a_1."PaperID"
          WHERE rp_1."AffiliationVerified" = true AND rp_1."ExcludedReason" IS NULL
          GROUP BY a_1."UserID"
        )
 SELECT u."UserID" AS user_id,
    u."FullName_Ar" AS full_name_ar,
    COALESCE(NULLIF(u."ScholarDisplayName", ''::text), NULLIF(TRIM(BOTH FROM concat_ws(' '::text, u."FirstName", u."MiddleName", u."LastName")), ''::text)) AS full_name_en,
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
    count(DISTINCT a."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q1'::text AND (rp."VenueType" IS NULL OR rp."VenueType"::text !~~* 'Conference%'::text AND (rp."VenueType"::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS q1_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Source"::text = 'Both'::text) AS cross_validated_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Indexing"::text = 'Scopus'::text OR paper_quartile(rp."JournalID", rp."PubYear") IS NOT NULL) AS scopus_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Indexing"::text = 'ISI'::text) AS isi_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Source"::text = 'Manual'::text) AS manual_papers,
    COALESCE(vp.verified_total_papers, 0::bigint) AS verified_total_papers,
    COALESCE(vp.verified_total_citations, 0::bigint) AS verified_total_citations
   FROM "Users" u
     JOIN "Researcher" r ON r."UserID" = u."UserID"
     LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = true
     LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
     LEFT JOIN "Authors" a ON a."UserID" = u."UserID" AND (EXISTS ( SELECT 1
           FROM "ResearchPaper" rpna
          WHERE rpna."PaperID" = a."PaperID" AND rpna."ExcludedReason" IS NULL))
     LEFT JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
     LEFT JOIN v_paper_citations pc ON pc."PaperID" = a."PaperID"
     LEFT JOIN v_researcher_h_index hi ON hi."UserID" = u."UserID"
     LEFT JOIN verified_papers vp ON vp.user_id = u."UserID"
  WHERE u."UserType"::text = 'Researcher'::text
  GROUP BY u."UserID", u."FullName_Ar", u."ScholarDisplayName", u."FirstName", u."MiddleName", u."LastName", u."Scholar_ID", r."ORCID_ID", r."OpenAlex_AuthorID", r."AcademicRank", r."LastSyncedAt", d."DepartmentID", d."DepartmentName", hi.h_index, vp.verified_total_papers, vp.verified_total_citations;

CREATE OR REPLACE VIEW v_publication_trends AS
 WITH dept_year_papers AS (
         SELECT DISTINCT department_for_paper(w."DepartmentID", pc."PubYear") AS department_id,
            pc."PaperID",
            pc."PubYear" AS year,
            pc.citations,
            paper_quartile(rp."JournalID", rp."PubYear") = 'Q1'::text AND (rp."VenueType" IS NULL OR rp."VenueType"::text !~~* 'Conference%'::text AND (rp."VenueType"::text <> ALL (ARRAY['Book'::text, 'Preprint'::text]))) AS is_q1
           FROM v_paper_citations pc
             JOIN "Authors" a ON a."PaperID" = pc."PaperID"
             JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = true
             JOIN "ResearchPaper" rp ON rp."PaperID" = pc."PaperID"
          WHERE pc."PubYear" IS NOT NULL AND rp."AffiliationVerified" = true AND rp."ExcludedReason" IS NULL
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

COMMIT;
