-- Verification SELECTs for 20261201_affiliation_attestation.sql -- read-only,
-- run after the migration to confirm it applied cleanly. Expected results
-- noted inline; every query should return at least one row / the stated
-- count on a healthy apply.

-- 1. Table + constraint/index inventory.
SELECT table_name FROM information_schema.tables
 WHERE table_schema = 'public' AND table_name = 'AffiliationAttestation';
-- expect: 1 row

SELECT conname, pg_get_constraintdef(oid)
  FROM pg_constraint
 WHERE conrelid = '"AffiliationAttestation"'::regclass
 ORDER BY conname;
-- expect: chk_attestation_entry_fields plus the CHECK/FK/PK constraints
-- implied by each column definition above

SELECT indexname, indexdef FROM pg_indexes
 WHERE tablename = 'AffiliationAttestation'
 ORDER BY indexname;
-- expect: idx_attestation_paper_status, idx_attestation_tenant_status_created,
-- uq_attestation_active_per_researcher, plus the PK index

-- 2. Permission + grants.
SELECT "PermissionID", "Code", "Description", "Category" FROM "Permission"
 WHERE "Code" = 'review_affiliation';
-- expect: 1 row

SELECT r."Name" AS role_name, r."TenantID"
  FROM "RolePermission" rp
  JOIN "Role" r ON r."RoleID" = rp."RoleID"
  JOIN "Permission" p ON p."PermissionID" = rp."PermissionID"
 WHERE p."Code" = 'review_affiliation'
 ORDER BY r."Name";
-- expect: Admin, Dean, HoD, Researcher/Super Admin -- all TenantID = 1

-- 3. Sanity: table is empty immediately after apply (no backfill in this migration).
SELECT COUNT(*) AS row_count FROM "AffiliationAttestation";
-- expect: 0

-- 4. Sanity: the NULL-affiliation population this feature targets is still
-- what the plan assumed (477 as of Phase 3.5 planning) -- confirms nothing
-- else has changed AffiliationVerified between planning and this migration.
SELECT COUNT(*) AS null_affiliation_papers
  FROM "ResearchPaper"
 WHERE "AffiliationVerified" IS NULL;
