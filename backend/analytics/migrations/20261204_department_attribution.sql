-- =============================================================================
-- Department Attribution -- Slice 1: schema only (no seed data -- see the
-- separate 20261204_department_attribution_seed.sql)
-- =============================================================================
-- Department statistics must come from the affiliation TEXT written in each
-- paper, not from the researcher's CURRENT department (Works_In
-- IsCurrentPosition) -- per the department head's explicit requirement.
-- Decided PER AUTHORSHIP ("Authors" row), in priority order:
--   1. The paper's affiliation text names a department explicitly (via
--      DepartmentAlias, below) -> that department. DepartmentBasis='affiliation'.
--   2. No department named (faculty-only/university-only text, or no
--      affiliation text available at all):
--        a. PubYear < the author's CURRENT department's EstablishedYear AND
--           that department has a PredecessorDepartmentID -> the predecessor.
--           DepartmentBasis='predecessor_by_year'.
--        b. Otherwise -> the author's CURRENT department (Works_In
--           IsCurrentPosition). DepartmentBasis='current_department'.
--   (Neither rule resolves, e.g. no current Works_In row at all) ->
--        DepartmentBasis='unresolved', AttributedDepartmentID NULL.
-- A paper with authors from two different departments counts for both
-- (falls out naturally from grouping by each Authors row's own
-- AttributedDepartmentID, same multiplicity semantics
-- 20260607_dept_stats_split.sql already documents for the CURRENT
-- Works_In-based count).
--
-- "AffiliationRaw" is the raw affiliation string(s) OpenAlex recorded for
-- THIS researcher's specific authorship on THIS paper (never a different
-- co-author's affiliation) -- the input Rule 1's matcher actually reads.
-- Backfilled for existing papers by a separate standalone script; captured
-- going forward by scrapers/orcid.py, scrapers/scholar.py, scrapers/manual.py,
-- and (via the existing Phase 3.6 affiliation_auto_verify.py background
-- trigger) Manual Entry / DOI-submission approval. NULL is a normal,
-- expected value (no OpenAlex authorship data was ever found for this
-- authorship) -- Rule 2 still applies in that case.
--
-- "PredecessorDepartmentID" models exactly ONE hop (matches the real
-- production case: Software Engineering's predecessor is Computer Science).
-- No recursive chain-walk is built -- nothing today requires one.
--
-- "EstablishedYear" is intentionally left NULL for every department by this
-- migration (seed data, including DepartmentID=4's real EstablishedYear, is
-- a separate, later step -- the department head has not yet provided the
-- value). Rule 2a can never fire while EstablishedYear IS NULL (the
-- comparison "PubYear < EstablishedYear" is simply never true), so every
-- authorship correctly falls through to Rule 2b (current department) until
-- that value is set -- this is by design, not a gap.
--
-- "DepartmentAlias" is a NEW table (no prior "Alias"-shaped table exists
-- anywhere in this schema) -- per-tenant, editable (a later Admin UI slice
-- manages it; Slice 1 only seeds it, in the separate seed file). Pattern
-- matching itself happens in Python (backend/department_attribution/
-- matcher.py), not SQL -- this table only stores the raw pattern text, not
-- a pre-normalized form; both sides are normalized identically at match
-- time so there is only ever one normalization implementation to keep
-- correct.
--
-- Idempotent on re-run -- verified empirically by applying this file twice
-- in a row against a real Postgres (the local litrix_mt_test database);
-- zero row/column-count drift on the second run.
-- =============================================================================

BEGIN;

ALTER TABLE "Authors"
    ADD COLUMN IF NOT EXISTS "AffiliationRaw" TEXT,
    ADD COLUMN IF NOT EXISTS "AttributedDepartmentID" INTEGER
        REFERENCES "Department"("DepartmentID"),
    ADD COLUMN IF NOT EXISTS "DepartmentBasis" VARCHAR(24);

-- DROP IF EXISTS first -- Postgres has no ADD CONSTRAINT IF NOT EXISTS, so a
-- re-run would otherwise fail with "constraint already exists" instead of
-- being a no-op (same fix as 20261202_paper_submission_claim_and_author_order.sql).
ALTER TABLE "Authors" DROP CONSTRAINT IF EXISTS chk_authors_department_basis;
ALTER TABLE "Authors"
    ADD CONSTRAINT chk_authors_department_basis CHECK (
        "DepartmentBasis" IS NULL
        OR "DepartmentBasis" IN ('affiliation', 'predecessor_by_year', 'current_department', 'unresolved')
    );

ALTER TABLE "Department"
    ADD COLUMN IF NOT EXISTS "EstablishedYear" INTEGER,
    ADD COLUMN IF NOT EXISTS "PredecessorDepartmentID" INTEGER
        REFERENCES "Department"("DepartmentID");

CREATE TABLE IF NOT EXISTS "DepartmentAlias" (
    "AliasID"      SERIAL PRIMARY KEY,
    "TenantID"     INTEGER NOT NULL,
    "DepartmentID" INTEGER NOT NULL REFERENCES "Department"("DepartmentID"),
    "Pattern"      TEXT NOT NULL,
    "CreatedAt"    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    "UpdatedAt"    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Same pattern (verbatim) is allowed to appear under different
-- (TenantID, DepartmentID) pairs across tenants -- not globally unique on
-- Pattern alone -- but never duplicated for the SAME tenant+department.
CREATE UNIQUE INDEX IF NOT EXISTS uq_departmentalias_tenant_dept_pattern
    ON "DepartmentAlias" ("TenantID", "DepartmentID", "Pattern");

-- The new stats queries (a later slice) join/group on this column directly
-- instead of through Works_In -- this index is added now so no second
-- migration is needed when that slice lands.
CREATE INDEX IF NOT EXISTS idx_authors_attributed_department
    ON "Authors" ("AttributedDepartmentID");

COMMIT;
