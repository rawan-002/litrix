-- ResearcherRankHistory (2026-12-21): audit trail of academic-rank changes.
--
-- Written to by two things:
--   1. accounts/views.py's update_researcher_rank() (PATCH
--      /api/auth/users/<id>/rank/, the new admin "تعديل الرتبة" action) --
--      ChangedByUserID is the admin who made the change.
--   2. The companion one-time data-fix migration,
--      20261221b_normalize_academic_rank_labels.sql, which MUST run after
--      this one -- ChangedByUserID is NULL there (no admin/request behind
--      a one-time data migration, same convention as e.g. ImportRun.
--      InitiatedByUserID for an unattended run).
--
-- OldRank/NewRank are the raw Researcher."AcademicRank" values -- already
-- canonical Arabic by the time anything writes here, via
-- academic_rank.canonical_arabic_rank() (backend/academic_rank.py).
--
-- Idempotent on re-run: CREATE TABLE IF NOT EXISTS.
BEGIN;

CREATE TABLE IF NOT EXISTS "ResearcherRankHistory" (
    "HistoryID"       SERIAL PRIMARY KEY,
    "TenantID"        INTEGER NULL REFERENCES "Tenant"("TenantID"),
    "UserID"          INTEGER NOT NULL REFERENCES "Users"("UserID"),
    "OldRank"         VARCHAR(100),
    "NewRank"         VARCHAR(100) NOT NULL,
    "EffectiveDate"   DATE NOT NULL,
    "ChangedByUserID" INTEGER NULL REFERENCES "Users"("UserID"),
    "ChangedAt"       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS "idx_researcherrankhistory_userid" ON "ResearcherRankHistory" ("UserID");
CREATE INDEX IF NOT EXISTS "idx_researcherrankhistory_tenantid" ON "ResearcherRankHistory" ("TenantID");

COMMIT;
