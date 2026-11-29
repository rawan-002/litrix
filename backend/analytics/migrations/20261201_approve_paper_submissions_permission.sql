-- =============================================================================
-- Phase 3.3 -- "approve_paper_submissions" permission
-- =============================================================================
-- Lets a permission holder approve/reject ANY PaperSubmission in their own
-- tenant, in addition to the single resolved reviewer
-- (paper_submission_service.resolve_reviewer()'s own Works_In -> Department.
-- HeadID -> College.DeanID chain). It is also the ONLY way out of
-- REVIEWER_UNASSIGNED today -- that status has no automated exit for a
-- plain resolved reviewer, by definition (no reviewer was ever resolved).
--
-- Admin does NOT receive new permissions automatically (confirmed against
-- accounts/models.py's has_litrix_perm() -- it is a plain
-- `code in get_permissions()` RolePermission lookup with no role-name
-- special-case; sprint12_personal_dashboard_permission.sql had to grant
-- Admin explicitly too). This migration grants the permission to every
-- role actually confirmed in production (tenant 1):
--   Admin (RoleID 1), Dean (2), HoD (3), "Researcher/Super Admin" (431).
-- Deliberately NOT granted to Researcher (RoleID 4) -- an ordinary
-- researcher may submit a paper but may not approve one.
--
-- Matched by Role."Name" + "TenantID", not RoleID, same convention as
-- sprint12_personal_dashboard_permission.sql.
-- =============================================================================

INSERT INTO "Permission" ("Code", "Description", "Category")
VALUES
    ('approve_paper_submissions',
     'Approve or reject any paper submission in own tenant, in addition to the resolved reviewer',
     'admin')
ON CONFLICT ("Code") DO NOTHING;

INSERT INTO "RolePermission" ("RoleID", "PermissionID")
SELECT r."RoleID", p."PermissionID"
  FROM "Role"       r
  CROSS JOIN "Permission" p
 WHERE r."Name"     IN ('Admin', 'Dean', 'HoD', 'Researcher/Super Admin')
   AND r."TenantID" = 1
   AND p."Code"     = 'approve_paper_submissions'
ON CONFLICT DO NOTHING;
