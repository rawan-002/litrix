-- =============================================================================
-- Department Attribution -- Scope change (2026-12-05): year-based rule only,
-- no affiliation text. Supersedes 20261204_department_attribution.sql's
-- Rule 1 (affiliation-text matching) for PAPER-COUNTING purposes -- that
-- migration's schema (Authors.AffiliationRaw/AttributedDepartmentID/
-- DepartmentBasis, DepartmentAlias) and the matcher/backfill tooling it
-- supports are left exactly as they are (kept, unused, for a possible later
-- admin-UI use) -- nothing in this migration or the code it supports reads
-- any of those columns or calls the matcher.
--
-- Rule: a paper's attributed department = the author's CURRENT Works_In
-- department, UNLESS that department has BOTH "EstablishedYear" AND
-- "PredecessorDepartmentID" set AND the paper's PubYear < EstablishedYear,
-- in which case -> PredecessorDepartmentID instead. One hop only (no
-- recursive chain-walk -- matches the real case: Software Engineering's
-- predecessor is Computer Science, nothing deeper than that).
--
-- Entirely data-driven off Department.EstablishedYear/PredecessorDepartmentID
-- (already added by 20261204_department_attribution.sql, already populated
-- on production for DepartmentID 4 -> 3) -- no hardcoded department IDs or
-- years anywhere in this function or the views that call it.
--
-- department_for_paper() takes the CALLER's already-resolved CURRENT
-- department id (from whatever Works_In join/row the caller already
-- selected) and the paper's PubYear -- it does NOT re-derive "current
-- department" itself, so every call site's existing Works_In join (and any
-- multi-row tie-break it already has) is completely unchanged; only the
-- reported department id for a paper is redirected. NULL
-- p_current_department_id or NULL p_pub_year returns the input unchanged
-- (no redirect), so a caller with an absent year or department never errors.
--
-- LANGUAGE sql, STABLE, single-statement body (one Department lookup by
-- primary key) -- written this way so the planner is free to inline it;
-- confirmed empirically via EXPLAIN on v_department_stats, see the test
-- suite for what that actually shows.
--
-- Access/permission filters (e.g. ai_tools.py's _dept_author_exists_clause,
-- the HoD "which papers may I even query" fence) are explicitly OUT OF
-- SCOPE for this migration -- a Head of Department must still see all
-- papers of their CURRENT members regardless of this rule. Only
-- counting/statistics/export views and queries call this function; see the
-- code-side report for the full counting-vs-access site list.
--
-- Idempotent on re-run: CREATE OR REPLACE for the function and every view.
-- =============================================================================

BEGIN;

CREATE OR REPLACE FUNCTION department_for_paper(
    p_current_department_id INTEGER,
    p_pub_year INTEGER
) RETURNS INTEGER
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN p_current_department_id IS NULL OR p_pub_year IS NULL
            THEN p_current_department_id
        ELSE COALESCE(
            (SELECT d."PredecessorDepartmentID"
               FROM "Department" d
              WHERE d."DepartmentID" = p_current_department_id
                AND d."EstablishedYear" IS NOT NULL
                AND d."PredecessorDepartmentID" IS NOT NULL
                AND p_pub_year < d."EstablishedYear"),
            p_current_department_id
        )
    END
$$;

-- ---------------------------------------------------------------------------
-- v_department_stats -- dept_papers CTE now attributes each paper via
-- department_for_paper() instead of the author's raw current DepartmentID.
-- The researcher-roster side (total_researchers/active_researchers/
-- total_citations/avg_h_index/max_h_index, via v_researcher_stats `rs`) is
-- UNCHANGED -- that's "which department is this PERSON in today", a
-- different concept from "which department does this PAPER count toward".
-- Identical to 20260731_add_preprint_to_venue_gate.sql otherwise.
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
          GROUP BY department_for_paper(w."DepartmentID", rp."PubYear")
        )
 SELECT d."DepartmentID" AS department_id,
    d."DepartmentName" AS department_name,
    d."CollegeID" AS college_id,
    count(DISTINCT rs.user_id) AS total_researchers,
    count(DISTINCT rs.user_id) FILTER (WHERE rs.last_synced_at IS NOT NULL) AS active_researchers,
    COALESCE(dp.total_papers, 0::bigint)::numeric AS total_papers,
    COALESCE(sum(rs.total_citations), 0::numeric) AS total_citations,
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
  GROUP BY d."DepartmentID", d."DepartmentName", d."CollegeID", dp.total_papers, dp.journal_papers, dp.conference_papers, dp.total_q1_papers, dp.total_q2_papers, dp.total_q3_papers, dp.total_q4_papers, dp.total_scopus_papers, dp.total_isi_papers;

-- ---------------------------------------------------------------------------
-- v_publication_trends -- joins "Department" via the paper's ATTRIBUTED
-- department (department_for_paper(w."DepartmentID", pc."PubYear")) instead
-- of the author's raw current DepartmentID. pc."PubYear" is already the
-- GROUP BY year, so this is a straight substitution; output columns
-- (department_id, department_name) are unchanged. Alias renamed w."d" ->
-- "ad" (attributed department) for clarity only -- no behavior change
-- beyond the attribution itself.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_publication_trends AS
 SELECT ad."DepartmentID" AS department_id,
    ad."DepartmentName" AS department_name,
    pc."PubYear" AS year,
    count(DISTINCT pc."PaperID") AS papers,
    COALESCE(sum(pc.citations), 0::bigint) AS citations,
    count(DISTINCT pc."PaperID") FILTER (WHERE jr."Quartile"::text = 'Q1'::text
        AND (rpv."VenueType" IS NULL
             OR (rpv."VenueType"::text !~~* 'Conference%'::text AND rpv."VenueType"::text NOT IN ('Book'::text, 'Preprint'::text)))) AS q1_papers
   FROM v_paper_citations pc
     JOIN "Authors" a ON a."PaperID" = pc."PaperID"
     JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = true
     JOIN "Department" ad ON ad."DepartmentID" = department_for_paper(w."DepartmentID", pc."PubYear")
     LEFT JOIN "ResearchPaper" rpv ON rpv."PaperID" = pc."PaperID"
     LEFT JOIN "JournalRankings" jr ON jr."JournalID" = pc."JournalID"
  WHERE pc."PubYear" IS NOT NULL
  GROUP BY ad."DepartmentID", ad."DepartmentName", pc."PubYear";

-- ---------------------------------------------------------------------------
-- v_paper_details -- the first-author-only, one-department-per-paper shape
-- (distinct from the two views above, which count every co-author's
-- department). Same substitution: the Department join now resolves via the
-- first author's ATTRIBUTED department, not their raw current one.
-- rp."PubYear" is already selected as pub_year. Identical to
-- 20260617_views_prefer_paper_venuetype.sql otherwise.
-- ---------------------------------------------------------------------------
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
    jr."Quartile" AS quartile,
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
     LEFT JOIN LATERAL (
         SELECT "Quartile", "ImpactFactor"
           FROM "JournalRankings"
          WHERE "JournalID" = rp."JournalID"
          ORDER BY "RankingYear" DESC NULLS LAST, "Source"
          LIMIT 1
     ) jr ON TRUE
     LEFT JOIN first_author fa ON fa."PaperID" = rp."PaperID"
     LEFT JOIN "Works_In" w ON w."UserID" = fa."UserID" AND w."IsCurrentPosition" = true
     LEFT JOIN "Department" d ON d."DepartmentID" = department_for_paper(w."DepartmentID", rp."PubYear")
     LEFT JOIN albaha_authors aa ON aa."PaperID" = rp."PaperID"
     LEFT JOIN external_authors ext ON ext."PaperID" = rp."PaperID"
     LEFT JOIN raw_scraped_authors rsa ON rsa."PaperID" = rp."PaperID";

COMMIT;
