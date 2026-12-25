-- Verification for 20261225_wos_researcher_id.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, not the Neon SQL
-- editor (which only shows the first statement's result).
--
-- Queries 5-7 do not need the new column. Run them before the migration too:
-- the results must be identical.

-- 1. The column. expect: 1 row, character varying, 20, YES.
SELECT column_name, data_type, character_maximum_length, is_nullable
FROM information_schema.columns
WHERE table_schema = 'public' AND table_name = 'Users' AND column_name = 'WosResearcherID';

-- 2. Its two constraints. expect: 2 rows, a CHECK and UNIQUE ("TenantID", "WosResearcherID").
SELECT conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid = '"Users"'::regclass
  AND conname IN ('chk_users_wosresearcherid', 'uq_users_tenant_wosresearcherid')
ORDER BY conname;

-- 3. Only one copy exists. expect: 1 row, Users.
SELECT table_name FROM information_schema.columns
WHERE table_schema = 'public' AND column_name ILIKE '%wosresearcherid%';

-- 4. Stored IDs per tenant. expect: 0 right after the migration. The unique
--    constraint does not cover users without a tenant. expect: without_tenant 0.
SELECT "TenantID", COUNT("WosResearcherID") AS stored_ids,
       COUNT("WosResearcherID") FILTER (WHERE "TenantID" IS NULL) AS without_tenant
FROM "Users" GROUP BY "TenantID" ORDER BY "TenantID";

-- 5. Official papers and Web of Science papers per tenant.
SELECT rp."TenantID", COUNT(*) AS official_papers,
       COUNT(*) FILTER (WHERE paper_in_wos(rp."PaperID", rp."TenantID")) AS official_wos_papers
FROM "ResearchPaper" rp
WHERE rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
GROUP BY rp."TenantID" ORDER BY rp."TenantID";

-- 6. Official papers per quartile.
SELECT rp."TenantID", COALESCE(paper_quartile(rp."JournalID", rp."PubYear"), 'none') AS quartile, COUNT(*) AS papers
FROM "ResearchPaper" rp
WHERE rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
GROUP BY 1, 2 ORDER BY 1, 2;

-- 7. Department totals used by the dashboard.
SELECT department_id, department_name, total_researchers, total_papers, total_q1_papers, total_q2_papers,
       total_q3_papers, total_q4_papers, total_scopus_papers, total_isi_papers
FROM v_department_stats ORDER BY department_id;
