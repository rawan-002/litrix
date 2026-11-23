-- ============================================================================
-- tenant_fk_constraints.sql
--
-- Test-only fixture. Re-attaches the 4 FOREIGN KEY constraints that
-- base_schema_from_dbml.sql intentionally dropped (column kept, REFERENCES
-- removed) because their target tables ("Tenant", "Role") are two of the 16
-- tables deliberately excluded from that file - they are created natively
-- by analytics/migrations/sprint1_foundation.sql instead.
--
-- sprint1_foundation.sql cannot re-create these FKs itself: its
-- "ADD COLUMN IF NOT EXISTS ... REFERENCES ..." clauses (lines 111, 112,
-- 132, 136) silently no-op once the column already exists from Base DDL -
-- PostgreSQL's IF NOT EXISTS on ADD COLUMN skips the whole clause (type,
-- default and inline REFERENCES together), not just the column creation.
-- This file closes that specific gap without touching sprint1_foundation.sql
-- or any other original migration.
--
-- Run order: Base DDL -> sprint1_foundation.sql -> this file.
-- (Running it before sprint1_foundation.sql would fail - "Tenant"/"Role"
-- would not exist yet.)
--
-- Direction and existence of each FK verified against:
--   - backend/litrix_schema.dbml Ref: lines:
--       Ref: "Users"."TenantID" > "Tenant"."TenantID"
--       Ref: "Users"."RoleID" > "Role"."RoleID"
--       Ref: "Department"."TenantID" > "Tenant"."TenantID"
--       Ref: "ResearchPaper"."TenantID" > "Tenant"."TenantID"
--   - the same 4 inline REFERENCES clauses in sprint1_foundation.sql
--     (lines 111, 112, 132, 136), direction and target identical.
--
-- No ON DELETE / ON UPDATE: neither the DBML nor sprint1_foundation.sql's
-- inline REFERENCES for these 4 specific columns document one, so none is
-- added here (Postgres default: NO ACTION on both).
--
-- Idempotent: each ALTER is guarded by a pg_constraint existence check by
-- the constraint's own name, so re-running this file is a safe no-op.
--
-- Pure DDL. No DML, no seed data, no external connection of any kind.
-- ============================================================================


-- Users.TenantID -> Tenant.TenantID
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_users_tenantid_tenant'
    ) THEN
        ALTER TABLE "Users"
            ADD CONSTRAINT fk_users_tenantid_tenant
            FOREIGN KEY ("TenantID") REFERENCES "Tenant"("TenantID");
    END IF;
END $$;


-- Users.RoleID -> Role.RoleID
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_users_roleid_role'
    ) THEN
        ALTER TABLE "Users"
            ADD CONSTRAINT fk_users_roleid_role
            FOREIGN KEY ("RoleID") REFERENCES "Role"("RoleID");
    END IF;
END $$;


-- Department.TenantID -> Tenant.TenantID
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_department_tenantid_tenant'
    ) THEN
        ALTER TABLE "Department"
            ADD CONSTRAINT fk_department_tenantid_tenant
            FOREIGN KEY ("TenantID") REFERENCES "Tenant"("TenantID");
    END IF;
END $$;


-- ResearchPaper.TenantID -> Tenant.TenantID
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_researchpaper_tenantid_tenant'
    ) THEN
        ALTER TABLE "ResearchPaper"
            ADD CONSTRAINT fk_researchpaper_tenantid_tenant
            FOREIGN KEY ("TenantID") REFERENCES "Tenant"("TenantID");
    END IF;
END $$;
