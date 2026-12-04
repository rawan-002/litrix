-- Verification SELECTs for 20261204_department_attribution.sql -- read-only,
-- run after the migration to confirm it applied cleanly. Expected results
-- noted inline.

-- 1. New Authors columns exist.
SELECT column_name, data_type FROM information_schema.columns
 WHERE table_name = 'Authors'
   AND column_name IN ('AffiliationRaw', 'AttributedDepartmentID', 'DepartmentBasis')
 ORDER BY column_name;
-- expect: 3 rows (AffiliationRaw/text, AttributedDepartmentID/integer, DepartmentBasis/character varying)

SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
 WHERE conrelid = '"Authors"'::regclass AND conname = 'chk_authors_department_basis';
-- expect: 1 row, CHECK (("DepartmentBasis" IS NULL) OR ...)

-- 2. New Department columns exist.
SELECT column_name, data_type FROM information_schema.columns
 WHERE table_name = 'Department'
   AND column_name IN ('EstablishedYear', 'PredecessorDepartmentID')
 ORDER BY column_name;
-- expect: 2 rows

-- 3. DepartmentAlias table + indexes.
SELECT table_name FROM information_schema.tables
 WHERE table_schema = 'public' AND table_name = 'DepartmentAlias';
-- expect: 1 row

SELECT indexname FROM pg_indexes WHERE tablename = 'DepartmentAlias' ORDER BY indexname;
-- expect: uq_departmentalias_tenant_dept_pattern, plus the PK index

SELECT indexname FROM pg_indexes WHERE tablename = 'Authors'
 AND indexname = 'idx_authors_attributed_department';
-- expect: 1 row

-- 4. Sanity: nothing populated yet by this migration (schema only).
SELECT COUNT(*) AS row_count FROM "DepartmentAlias";
-- expect: 0 (the separate seed migration populates this)

SELECT COUNT(*) AS non_null_established_year FROM "Department" WHERE "EstablishedYear" IS NOT NULL;
-- expect: 0 (EstablishedYear stays NULL until the department head provides dept 4's real value)

SELECT COUNT(*) AS non_null_predecessor FROM "Department" WHERE "PredecessorDepartmentID" IS NOT NULL;
-- expect: 0 (the separate seed migration sets 4 -> 3)

SELECT COUNT(*) AS authors_with_attribution FROM "Authors" WHERE "AttributedDepartmentID" IS NOT NULL;
-- expect: 0 (no backfill has run yet)
