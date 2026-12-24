-- v_paper_details: the department of a paper comes from its first LINKED member.
--
-- "Authors" also stores external co-authors, by name only ("UserID" IS NULL). The
-- first_author CTE took the first row whatever it was, so a paper whose first
-- author is external had no first_author_user_id and no department.
--
-- The view is byte-for-byte the production definition
-- (reports/views_dump_before_wos_counts_2026-12-24.txt, identical to
-- 20261212_quartile_policy_views.sql) except for one added line:
-- WHERE a."UserID" IS NOT NULL in first_author. Same columns, order and types.
-- No view depends on this one.
--
-- What changes: the Journals and Conferences sheets of the Excel export
-- (analytics/exports.py) show the department, and a head of department now also
-- gets those papers. The yearly publication report (analytics/views.py) also reads
-- the view, but not these columns, so its content is the same as long as query 3 of
-- the verify file returns 0.
--
-- Independent of the code: apply before or after the deploy. Idempotent on re-run.
BEGIN;

CREATE OR REPLACE VIEW v_paper_details AS
 WITH first_author AS (
         SELECT DISTINCT ON (a."PaperID") a."PaperID",
            a."UserID"
           FROM "Authors" a
          WHERE a."UserID" IS NOT NULL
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

COMMIT;
