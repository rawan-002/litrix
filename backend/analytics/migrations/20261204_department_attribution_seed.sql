-- =============================================================================
-- Department Attribution -- seed data (separate from the schema migration,
-- 20261204_department_attribution.sql, so it can be re-applied/edited on its
-- own -- DepartmentAlias rows are meant to be editable going forward via a
-- later Admin UI slice, and re-running just this file is the interim way to
-- add/adjust aliases before that UI exists).
--
-- Production departments (TenantID=1, all CollegeID=1):
--   1 Information Technology | 2 Networks and Systems
--   3 Computer Science       | 4 Software Engineering
--
-- Predecessor relationship: 4 (Software Engineering) -> 3 (Computer Science).
-- EstablishedYear for DepartmentID=4 is DELIBERATELY NOT set here -- the
-- department head has not yet provided the real value. Rule 2a
-- (predecessor-by-year) cannot fire while EstablishedYear IS NULL (see the
-- schema migration's own header comment), so every authorship correctly
-- falls through to Rule 2b (current department) until a later, separate
-- UPDATE sets it -- this file does not need to be re-run for that; only
-- Department.EstablishedYear changes.
--
-- Arabic patterns below were verified character-by-character against their
-- Unicode codepoints before being written here (not just visually, since a
-- terminal can render RTL text in a way that looks reversed even when the
-- underlying string is correct) -- every one of the 5 Arabic patterns
-- starts with U+0642 (ق, the first letter of "qism"/department), confirmed
-- by printing each string's full codepoint sequence. See
-- backend/department_attribution/test_matcher.py's
-- ArabicAliasCodepointOrderTests, which re-verifies this same property
-- directly against the deployed file content (not a hand-typed copy of it),
-- so a future edit to this file that reintroduces a reversed string fails
-- the test suite rather than silently shipping.
--
-- Idempotent on re-run: INSERT ... ON CONFLICT DO NOTHING against
-- uq_departmentalias_tenant_dept_pattern; the Department UPDATE for the
-- predecessor is a plain idempotent assignment (re-running it sets the same
-- value again, not an error). Verified empirically by applying this file
-- twice in a row against litrix_mt_test -- zero row-count drift, predecessor
-- value unchanged on the second run.
-- =============================================================================

UPDATE "Department" SET "PredecessorDepartmentID" = 3
 WHERE "DepartmentID" = 4 AND "TenantID" = 1;

INSERT INTO "DepartmentAlias" ("TenantID", "DepartmentID", "Pattern") VALUES
    -- DepartmentID 1 -- Information Technology
    (1, 1, 'Department of Information Technology'),
    (1, 1, 'Dept. of Information Technology'),
    (1, 1, 'Information Technology Department'),
    (1, 1, 'IT Department'),
    -- DepartmentID 2 -- Networks and Systems (word order varies in real papers)
    (1, 2, 'Networks and Systems Department'),
    (1, 2, 'Systems and Networks Department'),
    (1, 2, 'Department of Networks and Systems'),
    (1, 2, 'Department of Systems and Networks'),
    -- DepartmentID 3 -- Computer Science
    (1, 3, 'Department of Computer Science'),
    (1, 3, 'Dept. of Computer Science'),
    (1, 3, 'Computer Science Department'),
    (1, 3, 'Dept. of CS'),
    -- DepartmentID 4 -- Software Engineering
    (1, 4, 'Department of Software Engineering'),
    (1, 4, 'Dept. of Software Engineering'),
    (1, 4, 'Software Engineering Department'),
    -- Arabic aliases -- see header note on codepoint verification.
    (1, 1, 'قسم تقنية المعلومات'),
    (1, 2, 'قسم الشبكات والنظم'),
    (1, 2, 'قسم النظم والشبكات'),
    (1, 3, 'قسم علوم الحاسب'),
    (1, 4, 'قسم هندسة البرمجيات')
ON CONFLICT ("TenantID", "DepartmentID", "Pattern") DO NOTHING;
