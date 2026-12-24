-- Verification for 20261224_wos_counts.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).

-- 1. Official papers that count as Web of Science, per tenant.
--    expect: 614 for the college on 2026-12-24 (more after a later enrich_from_wos.py --apply
--    or affiliation decisions).
SELECT t."Slug" AS tenant, COUNT(*) AS official_wos_papers
FROM "ResearchPaper" rp JOIN "Tenant" t ON t."TenantID" = rp."TenantID"
WHERE rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
  AND paper_in_wos(rp."PaperID", rp."TenantID")
GROUP BY t."Slug" ORDER BY t."Slug";

-- 2. The same papers for 2026. expect: 66 on 2026-12-24.
SELECT t."Slug" AS tenant, COUNT(*) AS official_wos_papers_2026
FROM "ResearchPaper" rp JOIN "Tenant" t ON t."TenantID" = rp."TenantID"
WHERE rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
  AND rp."PubYear" = 2026 AND paper_in_wos(rp."PaperID", rp."TenantID")
GROUP BY t."Slug" ORDER BY t."Slug";

-- 3. Both views use the function and no longer read 'ISI'. expect: 2 rows, true and false.
SELECT v.name AS view_name,
       POSITION('paper_in_wos' IN pg_get_viewdef(v.name::regclass)) > 0 AS uses_function,
       POSITION('''ISI''' IN pg_get_viewdef(v.name::regclass)) > 0 AS still_reads_isi
FROM (VALUES ('v_department_stats'), ('v_researcher_stats')) AS v(name);

-- 4. The columns did not change. expect: v_department_stats 17, v_researcher_stats 24.
SELECT table_name, COUNT(*) AS columns
FROM information_schema.columns
WHERE table_name IN ('v_department_stats', 'v_researcher_stats')
GROUP BY table_name ORDER BY table_name;

-- 5. Department counts. A paper shared by two departments counts once in each, so
--    the sum can be above the total of query 1.
SELECT department_id, department_name, total_papers, total_scopus_papers, total_isi_papers
FROM v_department_stats ORDER BY department_id;

-- 6. Papers with "Indexing" = 'ISI' that do not count. expect: 3014, 3015, 3016.
SELECT rp."PaperID", rp."Title", rp."PubYear", rp."DOI"
FROM "ResearchPaper" rp
WHERE rp."Indexing" = 'ISI' AND NOT paper_in_wos(rp."PaperID", rp."TenantID")
ORDER BY rp."PaperID";
