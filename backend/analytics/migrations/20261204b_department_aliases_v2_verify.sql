-- Verification SELECTs for 20261204b_department_aliases_v2.sql --
-- read-only, run after the seed file to confirm it applied cleanly.

-- 1. New alias count for DepartmentID 2 only (v1 seed already put 6 rows
-- there: 4 English "Networks and Systems"/"Systems and Networks" variants
-- + 2 Arabic "قسم الشبكات والنظم"/"قسم النظم والشبكات").
SELECT "DepartmentID", COUNT(*) AS alias_count
  FROM "DepartmentAlias" WHERE "TenantID" = 1 AND "DepartmentID" = 2
 GROUP BY "DepartmentID";
-- expect: DepartmentID 2 -> 20 (6 from v1 + 14 new rows in this file)

-- 2. Every new pattern is present, one row each.
SELECT "Pattern" FROM "DepartmentAlias"
 WHERE "TenantID" = 1 AND "DepartmentID" = 2
   AND "Pattern" IN (
       'Department of Information Systems',
       'Department of Information System',
       'Dept. of Information Systems',
       'Information Systems Department',
       'Department of Computer Information Systems',
       'Department of Computer Information System',
       'Dept. of Computer Information Systems',
       'Computer Information Systems Department',
       'Department of CIS',
       'Dept. of CIS',
       'CIS Department',
       'Department of Systems and Networking',
       'Systems and Networking Department'
   )
 ORDER BY "Pattern";
-- expect: 13 rows (the 14th new row is the Arabic pattern, checked separately below)

-- 3. Total alias count across all departments after this file.
SELECT COUNT(*) AS total_aliases FROM "DepartmentAlias" WHERE "TenantID" = 1;
-- expect: 34 (20 from the v1 seed file + 14 new rows here)

-- 4. The new Arabic pattern is present and stored in LOGICAL (non-reversed)
-- order -- same U+0642 (ق) first-character check as the v1 seed file's
-- verify SQL, scoped to just the new row.
SELECT "DepartmentID", "Pattern", ascii(substring("Pattern" from 1 for 1)) AS first_char_codepoint
  FROM "DepartmentAlias"
 WHERE "TenantID" = 1 AND "DepartmentID" = 2 AND "Pattern" ~ '[؀-ۿ]'
   AND "Pattern" NOT IN ('قسم الشبكات والنظم', 'قسم النظم والشبكات');
-- expect: 1 row ("قسم نظم المعلومات"), first_char_codepoint = 1602 (decimal for U+0642)

-- 5. Idempotency: re-running this file a second time must not change any
-- of the counts above (ON CONFLICT DO NOTHING against
-- uq_departmentalias_tenant_dept_pattern).
