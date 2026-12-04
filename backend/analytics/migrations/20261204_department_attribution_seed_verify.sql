-- Verification SELECTs for 20261204_department_attribution_seed.sql --
-- read-only, run after the seed file to confirm it applied cleanly.

-- 1. Predecessor relationship.
SELECT "DepartmentID", "DepartmentName", "PredecessorDepartmentID", "EstablishedYear"
  FROM "Department" WHERE "TenantID" = 1 ORDER BY "DepartmentID";
-- expect: 4 rows; DepartmentID=4 has PredecessorDepartmentID=3;
-- EstablishedYear is NULL for every row (not provided yet)

-- 2. Alias counts per department.
SELECT "DepartmentID", COUNT(*) AS alias_count
  FROM "DepartmentAlias" WHERE "TenantID" = 1
 GROUP BY "DepartmentID" ORDER BY "DepartmentID";
-- expect: DepartmentID 1 -> 4, 2 -> 4, 3 -> 4, 4 -> 3 (English) + Arabic:
-- 1 -> +1, 2 -> +2, 3 -> +1, 4 -> +1
-- i.e. totals: 1=5, 2=6, 3=5, 4=4 (20 rows total)

SELECT COUNT(*) AS total_aliases FROM "DepartmentAlias" WHERE "TenantID" = 1;
-- expect: 20

-- 3. Arabic patterns are present and stored in LOGICAL (non-reversed) order
-- -- the first character of every Arabic pattern must be U+0642 (ق), the
-- first letter of "qism" (department). This mirrors
-- test_matcher.py's ArabicAliasCodepointOrderTests, run here against the
-- REAL applied database content rather than just the migration file text.
SELECT "DepartmentID", "Pattern", ascii(substring("Pattern" from 1 for 1)) AS first_char_codepoint
  FROM "DepartmentAlias"
 WHERE "TenantID" = 1 AND "Pattern" ~ '[؀-ۿ]'
 ORDER BY "DepartmentID";
-- expect: 5 rows, every first_char_codepoint = 1602 (decimal for U+0642)
