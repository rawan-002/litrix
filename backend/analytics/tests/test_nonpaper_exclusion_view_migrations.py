# Non-paper exclusion -- view-level choke-point integration test
# (2026-12-09).
#
# litrix_mt_test has zero SQL views defined (confirmed via
# information_schema.views), so none of the three 2026-12-09 view
# migrations touching v_top_papers/v_paper_details/v_paper_citations/
# v_department_stats/v_researcher_stats/v_publication_trends could be
# exercised end-to-end before this file -- they were reviewed by eye
# only. This test builds all 7 views (the six above plus
# v_researcher_h_index, which v_researcher_stats depends on) directly in
# litrix_mt_test from the production (Neon) dump captured 2026-12-09
# (backend/reports/views_dump_before_nonpaper_2026-12-09.txt), in
# dependency order, then for each of the three forward migrations runs:
#   apply migration -> verify NO-OP while every "ExcludedReason" is NULL
#   (identical row counts/sums before and after, and v_paper_details'
#   department attribution for a pre-2024 paper still redirects to its
#   predecessor department, i.e. the 20261205b year rule survived the
#   rebase) -> set "ExcludedReason" on one fixture paper -> confirm it
#   disappears from every view that should drop it -> apply the matching
#   rollback -> confirm pg_get_viewdef() is byte-identical to the
#   definition this test created the view with (itself taken verbatim
#   from the production dump).
#
# Creates and drops real views (session-persistent database objects, not
# just rows) -- cleanup is explicit in a finally block, not left to an
# uncommitted transaction the way the lighter row-only integration tests
# in this directory can.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_nonpaper_exclusion_view_migrations.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env.
import os
import sys

import psycopg2
from psycopg2.extras import Json

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TENANT = 9910001
DEPT_CS = 9910003        # predecessor, no EstablishedYear/Predecessor of its own
DEPT_SE = 9910004        # EstablishedYear=2024, PredecessorDepartmentID=DEPT_CS
USER1 = 9910101
PAPER_KEEP = 9910201     # PubYear 2020 (< 2024), AffiliationVerified=TRUE, 10 citations
PAPER_EXCLUDE = 9910202  # PubYear 2020, AffiliationVerified=TRUE, 5 citations -- gets excluded

PAPER_CITATIONS_FWD = os.path.join(BACKEND, 'analytics', 'migrations', '20261209_paper_citations_exclude_nonpaper.sql')
PAPER_CITATIONS_RB = os.path.join(BACKEND, 'analytics', 'migrations', '20261209_paper_citations_exclude_nonpaper_rollback.sql')
VIEWS_FWD = os.path.join(BACKEND, 'migrations', '20261209_exclude_nonpaper_from_views.sql')
VIEWS_RB = os.path.join(BACKEND, 'migrations', '20261209_exclude_nonpaper_from_views_rollback.sql')
CITATION_VIEWS_FWD = os.path.join(BACKEND, 'analytics', 'migrations', '20261209_citation_views_exclude_nonpaper.sql')
CITATION_VIEWS_RB = os.path.join(BACKEND, 'analytics', 'migrations', '20261209_citation_views_exclude_nonpaper_rollback.sql')

# Verbatim from backend/reports/views_dump_before_nonpaper_2026-12-09.txt
# (and, for v_paper_citations/v_researcher_h_index, identically confirmed
# by the 2026-12-07 dump too) -- the production "before" state, built here
# in true dependency order (v_paper_citations first; v_researcher_stats
# before v_department_stats, which JOINs it).
V_PAPER_CITATIONS_SQL = '''
CREATE OR REPLACE VIEW v_paper_citations AS
 SELECT "PaperID",
    "Title",
    "PubYear",
    "DOI",
    "Source",
    "JournalID",
    "CitationsByYear" AS citations_by_year,
    COALESCE((("RawData_Log" -> 'cited_by'::text) ->> 'value'::text)::integer, ("RawData_Log" ->> 'cited_by_count'::text)::integer, 0) AS citations
   FROM "ResearchPaper" rp;
'''

V_RESEARCHER_H_INDEX_SQL = '''
CREATE OR REPLACE VIEW v_researcher_h_index AS
 WITH ranked AS (
         SELECT a."UserID",
            pc.citations,
            row_number() OVER (PARTITION BY a."UserID" ORDER BY pc.citations DESC, pc."PaperID") AS rnk
           FROM "Authors" a
             JOIN v_paper_citations pc ON pc."PaperID" = a."PaperID"
        )
 SELECT "UserID",
    COALESCE(max(LEAST(citations, rnk::integer)), 0) AS h_index
   FROM ranked
  GROUP BY "UserID";
'''

V_RESEARCHER_STATS_SQL = '''
CREATE OR REPLACE VIEW v_researcher_stats AS
 WITH verified_papers AS (
         SELECT a_1."UserID" AS user_id,
            count(DISTINCT a_1."PaperID") AS verified_total_papers,
            COALESCE(sum(pc_1.citations), 0::bigint) AS verified_total_citations
           FROM "Authors" a_1
             JOIN "ResearchPaper" rp_1 ON rp_1."PaperID" = a_1."PaperID"
             JOIN v_paper_citations pc_1 ON pc_1."PaperID" = a_1."PaperID"
          WHERE rp_1."AffiliationVerified" = true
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
    count(DISTINCT a."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q1'::text AND (rp."VenueType" IS NULL OR rp."VenueType"::text !~~* 'Conference%'::text AND (rp."VenueType"::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS q1_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Source"::text = 'Both'::text) AS cross_validated_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Indexing"::text = 'Scopus'::text OR lr."Quartile" IS NOT NULL) AS scopus_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Indexing"::text = 'ISI'::text) AS isi_papers,
    count(DISTINCT a."PaperID") FILTER (WHERE rp."Source"::text = 'Manual'::text) AS manual_papers,
    COALESCE(vp.verified_total_papers, 0::bigint) AS verified_total_papers,
    COALESCE(vp.verified_total_citations, 0::bigint) AS verified_total_citations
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
'''

V_DEPARTMENT_STATS_SQL = '''
CREATE OR REPLACE VIEW v_department_stats AS
 WITH dept_papers AS (
         SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
            count(DISTINCT rp."PaperID") AS total_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType")::text ~~* 'Conference%'::text) AS conference_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text]))) AS journal_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q1'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q1_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q2'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q2_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q3'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q3_papers,
            count(DISTINCT rp."PaperID") FILTER (WHERE lr."Quartile"::text = 'Q4'::text AND (COALESCE(rp."VenueType", j."VenueType") IS NULL OR COALESCE(rp."VenueType", j."VenueType")::text !~~* 'Conference%'::text AND (COALESCE(rp."VenueType", j."VenueType")::text <> ALL (ARRAY['Book'::text, 'Preprint'::text])))) AS total_q4_papers,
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
          WHERE w."IsCurrentPosition" = true AND rp."AffiliationVerified" = true
          GROUP BY (department_for_paper(w."DepartmentID", rp."PubYear"))
        ), dept_citations AS (
         SELECT DISTINCT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
            rp."PaperID",
            pc.citations
           FROM "Works_In" w
             JOIN "Authors" a ON a."UserID" = w."UserID"
             JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
             JOIN v_paper_citations pc ON pc."PaperID" = rp."PaperID"
          WHERE w."IsCurrentPosition" = true AND rp."AffiliationVerified" = true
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
'''

V_PUBLICATION_TRENDS_SQL = '''
CREATE OR REPLACE VIEW v_publication_trends AS
 WITH dept_year_papers AS (
         SELECT DISTINCT department_for_paper(w."DepartmentID", pc."PubYear") AS department_id,
            pc."PaperID",
            pc."PubYear" AS year,
            pc.citations,
            lr."Quartile"::text = 'Q1'::text AND (rp."VenueType" IS NULL OR rp."VenueType"::text !~~* 'Conference%'::text AND (rp."VenueType"::text <> ALL (ARRAY['Book'::text, 'Preprint'::text]))) AS is_q1
           FROM v_paper_citations pc
             JOIN "Authors" a ON a."PaperID" = pc."PaperID"
             JOIN "Works_In" w ON w."UserID" = a."UserID" AND w."IsCurrentPosition" = true
             JOIN "ResearchPaper" rp ON rp."PaperID" = pc."PaperID"
             LEFT JOIN LATERAL ( SELECT "JournalRankings"."Quartile"
                   FROM "JournalRankings"
                  WHERE "JournalRankings"."JournalID" = rp."JournalID"
                  ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
                 LIMIT 1) lr ON true
          WHERE pc."PubYear" IS NOT NULL AND rp."AffiliationVerified" = true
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
'''

V_TOP_PAPERS_SQL = '''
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
    jr."Quartile" AS quartile,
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
     LEFT JOIN LATERAL ( SELECT "JournalRankings"."Quartile",
            "JournalRankings"."ImpactFactor"
           FROM "JournalRankings"
          WHERE "JournalRankings"."JournalID" = rp."JournalID"
          ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
         LIMIT 1) jr ON true;
'''

V_PAPER_DETAILS_SQL = '''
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
     LEFT JOIN LATERAL ( SELECT "JournalRankings"."Quartile",
            "JournalRankings"."ImpactFactor"
           FROM "JournalRankings"
          WHERE "JournalRankings"."JournalID" = rp."JournalID"
          ORDER BY "JournalRankings"."RankingYear" DESC NULLS LAST, "JournalRankings"."Source"
         LIMIT 1) jr ON true
     LEFT JOIN first_author fa ON fa."PaperID" = rp."PaperID"
     LEFT JOIN "Works_In" w ON w."UserID" = fa."UserID" AND w."IsCurrentPosition" = true
     LEFT JOIN "Department" d ON d."DepartmentID" = department_for_paper(w."DepartmentID", rp."PubYear")
     LEFT JOIN albaha_authors aa ON aa."PaperID" = rp."PaperID"
     LEFT JOIN external_authors ext ON ext."PaperID" = rp."PaperID"
     LEFT JOIN raw_scraped_authors rsa ON rsa."PaperID" = rp."PaperID";
'''

CREATE_ORDER = [
    ('v_paper_citations', V_PAPER_CITATIONS_SQL),
    ('v_researcher_h_index', V_RESEARCHER_H_INDEX_SQL),
    ('v_researcher_stats', V_RESEARCHER_STATS_SQL),
    ('v_department_stats', V_DEPARTMENT_STATS_SQL),
    ('v_publication_trends', V_PUBLICATION_TRENDS_SQL),
    ('v_top_papers', V_TOP_PAPERS_SQL),
    ('v_paper_details', V_PAPER_DETAILS_SQL),
]
DROP_ORDER = ['v_department_stats', 'v_publication_trends', 'v_paper_details',
              'v_top_papers', 'v_researcher_stats', 'v_researcher_h_index',
              'v_paper_citations']

RESULTS = {}


def _run(name, fn):
    try:
        ok = bool(fn())
        RESULTS[name] = ok
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    except Exception as exc:  # noqa: BLE001
        RESULTS[name] = False
        print(f"FAIL: {name}  ({exc!r})")


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def exec_file(cur, path):
    with open(path, encoding='utf-8') as f:
        cur.execute(f.read())


def cleanup(cur):
    for v in DROP_ORDER:
        cur.execute(f'DROP VIEW IF EXISTS {v}')
    cur.execute('DELETE FROM "Authors" WHERE "PaperID" IN (%s, %s)', [PAPER_KEEP, PAPER_EXCLUDE])
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" IN (%s, %s)', [PAPER_KEEP, PAPER_EXCLUDE])
    cur.execute('DELETE FROM "Works_In" WHERE "UserID" = %s', [USER1])
    cur.execute('DELETE FROM "Researcher" WHERE "UserID" = %s', [USER1])
    cur.execute('DELETE FROM "Users" WHERE "UserID" = %s', [USER1])
    cur.execute('DELETE FROM "Department" WHERE "DepartmentID" IN (%s, %s)', [DEPT_SE, DEPT_CS])
    cur.execute('DELETE FROM "Tenant" WHERE "TenantID" = %s', [TENANT])


def seed(cur):
    cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,'active')",
                [TENANT, 'nonpaper-view-test', 'Nonpaper View Test'])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,NULL,NULL)', [DEPT_CS, 'CS View Test', TENANT])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,2024,%s)', [DEPT_SE, 'SE View Test', TENANT, DEPT_CS])
    cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','Researcher',%s,%s,'Researcher')",
                [USER1, f'test{USER1}@example.com', TENANT])
    cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', [USER1])
    cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
                "VALUES (%s,%s,TRUE,'Lecturer','2015-01-01')", [USER1, DEPT_SE])
    for pid, cites in [(PAPER_KEEP, 10), (PAPER_EXCLUDE, 5)]:
        cur.execute(
            'INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source",'
            '"AffiliationVerified","RawData_Log") OVERRIDING SYSTEM VALUE VALUES '
            "(%s,%s,2020,%s,'Manual',TRUE,%s)",
            [pid, f'Paper {pid}', TENANT, Json({'cited_by_count': cites})],
        )
        cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [pid, USER1])


def fetchone(cur, sql, params=None):
    cur.execute(sql, params or [])
    return cur.fetchone()


def snapshot(cur):
    """Every value this test asserts on, in one place."""
    return {
        'pc_count': fetchone(cur, 'SELECT COUNT(*) FROM v_paper_citations WHERE "PaperID" IN (%s,%s)', [PAPER_KEEP, PAPER_EXCLUDE])[0],
        'pc_sum': fetchone(cur, 'SELECT COALESCE(SUM(citations),0) FROM v_paper_citations WHERE "PaperID" IN (%s,%s)', [PAPER_KEEP, PAPER_EXCLUDE])[0],
        'h_index': fetchone(cur, 'SELECT COALESCE(h_index,0) FROM v_researcher_h_index WHERE "UserID" = %s', [USER1])[0],
        'top_papers_count': fetchone(cur, 'SELECT COUNT(*) FROM v_top_papers WHERE paper_id IN (%s,%s)', [PAPER_KEEP, PAPER_EXCLUDE])[0],
        'paper_details_count': fetchone(cur, 'SELECT COUNT(*) FROM v_paper_details WHERE paper_id IN (%s,%s)', [PAPER_KEEP, PAPER_EXCLUDE])[0],
        'paper_keep_dept': fetchone(cur, 'SELECT department_id FROM v_paper_details WHERE paper_id = %s', [PAPER_KEEP])[0],
        'dept_cs_papers': fetchone(cur, 'SELECT COALESCE(total_papers,0) FROM v_department_stats WHERE department_id = %s', [DEPT_CS])[0],
        'dept_cs_citations': fetchone(cur, 'SELECT COALESCE(total_citations,0) FROM v_department_stats WHERE department_id = %s', [DEPT_CS])[0],
        'trend_papers': fetchone(cur, 'SELECT COALESCE(papers,0) FROM v_publication_trends WHERE department_id = %s AND year = 2020', [DEPT_CS])[0],
        'trend_citations': fetchone(cur, 'SELECT COALESCE(citations,0) FROM v_publication_trends WHERE department_id = %s AND year = 2020', [DEPT_CS])[0],
        'rs_papers': fetchone(cur, 'SELECT COALESCE(total_papers,0) FROM v_researcher_stats WHERE user_id = %s', [USER1])[0],
        'rs_citations': fetchone(cur, 'SELECT COALESCE(total_citations,0) FROM v_researcher_stats WHERE user_id = %s', [USER1])[0],
    }


def pg_viewdef(cur, view_name):
    cur.execute("SELECT pg_get_viewdef(%s::regclass, true)", [view_name])
    return cur.fetchone()[0]


def main():
    conn = raw_conn()
    conn.autocommit = False
    cur = conn.cursor()
    try:
        cleanup(cur)
        conn.commit()

        seed(cur)
        for _name, sql in CREATE_ORDER:
            cur.execute(sql)
        conn.commit()

        baseline_defs = {name: pg_viewdef(cur, name) for name, _sql in CREATE_ORDER
                          if name not in ('v_researcher_h_index',)}
        # v_researcher_h_index is untouched by any migration -- captured too,
        # as a control: it must never change.
        baseline_defs['v_researcher_h_index'] = pg_viewdef(cur, 'v_researcher_h_index')

        before = snapshot(cur)

        def t_fixture_sane():
            return (before['pc_count'] == 2 and before['pc_sum'] == 15
                    and before['h_index'] == 2  # cites 10(rnk1)->1, 5(rnk2)->2 => max=2
                    and before['top_papers_count'] == 2
                    and before['paper_details_count'] == 2
                    and before['paper_keep_dept'] == DEPT_CS  # year-rule redirect, 2020 < 2024
                    and before['dept_cs_papers'] == 2
                    and before['dept_cs_citations'] == 15
                    and before['trend_papers'] == 2
                    and before['trend_citations'] == 15
                    and before['rs_papers'] == 2
                    and before['rs_citations'] == 15)
        _run('fixture_sane_before_any_migration', t_fixture_sane)

        # --- Apply all three forward migrations ---
        exec_file(cur, PAPER_CITATIONS_FWD)
        conn.commit()
        exec_file(cur, VIEWS_FWD)
        conn.commit()
        exec_file(cur, CITATION_VIEWS_FWD)
        conn.commit()

        after_migration = snapshot(cur)

        def t_noop_while_excludedreason_null():
            return after_migration == before
        _run('migrations_are_noop_while_excludedreason_null', t_noop_while_excludedreason_null)

        def t_department_year_rule_survived_rebase():
            return after_migration['paper_keep_dept'] == DEPT_CS
        _run('v_paper_details_department_year_rule_survived_rebase', t_department_year_rule_survived_rebase)

        # --- Exclude one fixture paper ---
        cur.execute('UPDATE "ResearchPaper" SET "ExcludedReason" = %s, "ExcludedAt" = NOW() '
                    'WHERE "PaperID" = %s', ['test_harness_exclude', PAPER_EXCLUDE])
        conn.commit()

        after_exclude = snapshot(cur)

        def t_excluded_paper_disappears_everywhere():
            return (after_exclude['pc_count'] == 1 and after_exclude['pc_sum'] == 10
                    and after_exclude['h_index'] == 1  # only cites=10,rnk=1 -> min(10,1)=1
                    and after_exclude['top_papers_count'] == 1
                    and after_exclude['paper_details_count'] == 1
                    and after_exclude['paper_keep_dept'] == DEPT_CS  # survivor unaffected
                    and after_exclude['dept_cs_papers'] == 1
                    and after_exclude['dept_cs_citations'] == 10
                    and after_exclude['trend_papers'] == 1
                    and after_exclude['trend_citations'] == 10
                    and after_exclude['rs_papers'] == 1
                    and after_exclude['rs_citations'] == 10)
        _run('excluded_paper_disappears_from_every_view', t_excluded_paper_disappears_everywhere)

        # --- Roll back all three (order doesn't matter for CREATE OR
        #     REPLACE against already-existing views) ---
        exec_file(cur, CITATION_VIEWS_RB)
        conn.commit()
        exec_file(cur, VIEWS_RB)
        conn.commit()
        exec_file(cur, PAPER_CITATIONS_RB)
        conn.commit()

        def t_rollback_restores_original_definitions():
            for name, _sql in CREATE_ORDER:
                if pg_viewdef(cur, name) != baseline_defs[name]:
                    print(f"  mismatch on {name}")
                    return False
            return True
        _run('rollback_restores_original_definitions', t_rollback_restores_original_definitions)

        def t_rollback_un_excludes_the_view_rows_too():
            # Rollback only touches view DEFINITIONS -- "ExcludedReason" is
            # still set on PAPER_EXCLUDE's row, but v_paper_citations (now
            # rolled back to its unfiltered pre-migration text) must show
            # it again regardless, proving the rollback genuinely removed
            # the filter rather than leaving it in place under the old name.
            return fetchone(cur, 'SELECT COUNT(*) FROM v_paper_citations WHERE "PaperID" = %s', [PAPER_EXCLUDE])[0] == 1
        _run('rollback_removes_the_filter_itself', t_rollback_un_excludes_the_view_rows_too)

    finally:
        cleanup(cur)
        conn.commit()
        cur.close()
        conn.close()

    print("\n=== RESULTS ===")
    for name, ok in RESULTS.items():
        print(f"  {'PASS' if ok else 'FAIL'}: {name}")

    if all(RESULTS.values()) and RESULTS:
        print("\nVERDICT: NON-PAPER EXCLUSION VIEW MIGRATIONS -- ALL TESTS PASSED")
        return 0
    print("\nVERDICT: NON-PAPER EXCLUSION VIEW MIGRATIONS -- FAILED")
    return 1


if __name__ == '__main__':
    sys.exit(main())
