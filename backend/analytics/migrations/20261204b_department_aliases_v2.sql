-- =============================================================================
-- Department Attribution -- alias additions v2 (Slice 3), SEPARATE from
-- 20261204_department_attribution_seed.sql so it can be reviewed/applied on
-- its own. Additive only (new DepartmentAlias rows); does not touch the
-- Department table at all (no EstablishedYear/PredecessorDepartmentID
-- change here).
--
-- Context, confirmed by the department (2026-12-04):
--   - "Computer Engineering and Science" = the OLD NAME OF THE COLLEGE
--     (not a department). Never aliased here -- see the matcher.py
--     faculty-name-masking fix shipped alongside this file, which stops
--     this phrase (with or without a "Department of"/"Dept. of" prefix)
--     from ever producing a department match.
--   - "Computer Science(s) and Information Technology" / "Computer
--     Science & IT" = the OLD NAME OF THE COLLEGE (not a department).
--     Same treatment -- masked in matcher.py, never aliased here.
--   - "Information System(s)" / "Computer Information System(s)" / "CIS"
--     = the OLD NAME of the Networks and Systems department
--     (DepartmentID 2). Aliased below, WITH an explicit department marker
--     on every pattern ("Department of X"/"Dept. of X"/"X Department") --
--     never a bare "Information Systems"/"CIS", which would otherwise
--     match inside unrelated phrases like "Management Information
--     Systems"/"MIS" (see department_attribution/test_matcher.py's
--     NegativeGuardManagementInformationSystemsTests, which proves this
--     file's aliases do NOT match that trap).
--   - "Systems and Networking" is a further real-world word-order variant
--     of DepartmentID 2's current name (distinct from "Networks and
--     Systems"/"Systems and Networks", already seeded in the v1 file).
--
-- TenantID 1, idempotent (ON CONFLICT DO NOTHING against the same
-- uq_departmentalias_tenant_dept_pattern unique index as the v1 seed file).
--
-- The Arabic pattern below was verified character-by-character against its
-- Unicode codepoints before being written here (same discipline as the v1
-- seed file) -- it starts with U+0642 (ق, "qism"/department), confirmed by
-- printing its full codepoint sequence from the file as actually written to
-- disk, not a hand-typed copy. See test_matcher.py's
-- ArabicAliasV2CodepointOrderTests, which re-verifies this same property
-- directly against this file (mirroring ArabicAliasCodepointOrderTests'
-- treatment of the v1 seed file).
-- =============================================================================

INSERT INTO "DepartmentAlias" ("TenantID", "DepartmentID", "Pattern") VALUES
    -- DepartmentID 2 -- Information Systems family (old name of Networks
    -- and Systems). Every pattern carries an explicit department marker.
    (1, 2, 'Department of Information Systems'),
    (1, 2, 'Department of Information System'),
    (1, 2, 'Dept. of Information Systems'),
    (1, 2, 'Information Systems Department'),
    (1, 2, 'Department of Computer Information Systems'),
    (1, 2, 'Department of Computer Information System'),
    (1, 2, 'Dept. of Computer Information Systems'),
    (1, 2, 'Computer Information Systems Department'),
    (1, 2, 'Department of CIS'),
    (1, 2, 'Dept. of CIS'),
    (1, 2, 'CIS Department'),
    -- DepartmentID 2 -- "Systems and Networking" word-order variant.
    (1, 2, 'Department of Systems and Networking'),
    (1, 2, 'Systems and Networking Department'),
    -- Arabic -- "qism nuzum al-ma'lumat" / Department of Information
    -- Systems. See header note on codepoint verification.
    (1, 2, 'قسم نظم المعلومات')
ON CONFLICT ("TenantID", "DepartmentID", "Pattern") DO NOTHING;
