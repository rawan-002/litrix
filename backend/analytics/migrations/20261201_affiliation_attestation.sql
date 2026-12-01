-- =============================================================================
-- Phase 3.5 -- AffiliationAttestation + "review_affiliation" permission
-- =============================================================================
-- Slice 1 (reviewer direct decision only). One table serves BOTH entry
-- points the full Phase 3.5 feature will eventually use:
--   EntryPoint = 'REVIEWER_DIRECT'         -- Slice 1 (this migration + the
--                                             matching service/views code)
--   EntryPoint = 'RESEARCHER_ATTESTATION'  -- Slices 2/3 (schema already
--                                             here; no code uses it yet)
-- A REVIEWER_DIRECT row is created AND decided atomically in one request
-- (Status goes straight to 'APPROVED', never observed 'PENDING') -- it is
-- the audit trail of a direct decision, not a queue item of its own; the
-- Slice-1 reviewer queue itself lists "ResearchPaper" rows directly (see
-- affiliation_review_service.list_null_affiliation_papers()), never this
-- table.
--
-- "ResearchPaper"."AffiliationVerified"/"VerificationSource"/"VerifiedAt"/
-- "VerificationDetails" already exist (added before Phase 3.4) -- this
-- migration adds no columns to ResearchPaper at all.
--
-- TenantID is a bare INTEGER, no FK -- matches PaperSubmission's own
-- convention in 20261123_paper_submission_workflow.sql (no dedicated
-- Tenant table is referenced by that file either). Denormalized onto this
-- row (even though ResearchPaper also carries a TenantID) on purpose, same
-- reasoning as PaperSubmission: the queue's primary index shouldn't need a
-- join. NOTE: ResearchPaper.TenantID is NOT the right column for tenant
-- SCOPING queries against ResearchPaper itself -- see
-- docs/phase3_known_issues.md (b): it only records the first tenant that
-- ever imported a (globally-shared) paper. affiliation_review_service.py
-- scopes its ResearchPaper queries via Authors.UserID -> Users.TenantID,
-- never via ResearchPaper.TenantID directly.
--
-- "ResearcherUserID" is NULL for REVIEWER_DIRECT (a paper-level decision,
-- not tied to one author's claim) and NOT NULL for RESEARCHER_ATTESTATION
-- (tied to exactly one author's own claim about their own authorship) --
-- enforced by chk_attestation_entry_fields below.
--
-- "DecisionValue" records the TRUE/FALSE this decision actually wrote (or
-- would write) to ResearchPaper.AffiliationVerified -- NULL for a
-- NOT_MY_PAPER approval (Slice 3: that approval never touches
-- AffiliationVerified at all) and NULL while Status is still PENDING.
--
-- "UnlinkAction" is Slice-3-only (NOT_MY_PAPER approvals): 'UNLINKED' when
-- the attesting researcher was unlinked from a paper that still has at
-- least one OTHER Litrix-user author afterward, 'UNLINKED_ORPHAN' when
-- they were the last one (still unlinked -- Authors.UserID set NULL,
-- never deleted; see list_claimable_authors()/_approve_claim()'s own
-- UserID-nullable convention in paper_submission_service.py) and the
-- result is surfaced in the queue for admin follow-up. There is no
-- "refuse to unlink" outcome by design.
--
-- Status 'SUPERSEDED' (Slice 3): when a paper's affiliation is decided via
-- EITHER entry point, every other still-PENDING ALBAHA/NOT_ALBAHA
-- attestation for that SAME PaperID is marked SUPERSEDED in the same
-- transaction (NOT_MY_PAPER attestations are per-researcher and are never
-- superseded by an affiliation decision on the paper). Slice 1's
-- REVIEWER_DIRECT decision path already performs this UPDATE even though
-- no RESEARCHER_ATTESTATION rows can exist yet in production -- it is a
-- genuine part of "decided via either entry point," just a no-op today.
-- =============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS "AffiliationAttestation" (
    "AttestationID"         SERIAL PRIMARY KEY,

    "TenantID"              INTEGER NOT NULL,
    "PaperID"               INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "ResearcherUserID"      INTEGER NULL REFERENCES "Users"("UserID"),

    "EntryPoint"            VARCHAR(24) NOT NULL
                               CHECK ("EntryPoint" IN ('REVIEWER_DIRECT', 'RESEARCHER_ATTESTATION')),

    -- RESEARCHER_ATTESTATION only (Slice 2+).
    "AttestationChoice"     VARCHAR(16) NULL
                               CHECK ("AttestationChoice" IN ('ALBAHA', 'NOT_ALBAHA', 'NOT_MY_PAPER')),
    "EvidenceURL"           TEXT NULL,
    "EvidenceImageDataURI"  TEXT NULL,

    "Status"                VARCHAR(16) NOT NULL DEFAULT 'PENDING'
                               CHECK ("Status" IN ('PENDING', 'APPROVED', 'REJECTED', 'SUPERSEDED')),

    -- The AffiliationVerified value this decision wrote (or would write).
    -- NULL while PENDING; NULL for a NOT_MY_PAPER approval (Slice 3: that
    -- path never writes AffiliationVerified at all, by amendment).
    "DecisionValue"         BOOLEAN NULL,

    -- NOT_MY_PAPER approvals only (Slice 3).
    "UnlinkAction"          VARCHAR(24) NULL
                               CHECK ("UnlinkAction" IN ('UNLINKED', 'UNLINKED_ORPHAN')),

    "CreatedByUserID"       INTEGER NOT NULL REFERENCES "Users"("UserID"),
    "CreatedAt"             TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    "DecidedByUserID"       INTEGER NULL REFERENCES "Users"("UserID"),
    "DecidedAt"             TIMESTAMPTZ NULL,
    "DecisionReason"        TEXT NULL,   -- mandatory in Python before Status leaves PENDING

    -- Snapshot of ResearchPaper.AffiliationVerified/VerificationSource
    -- immediately before this decision, for VerificationDetails.manual_decision.previous
    -- and for admin traceability independent of that jsonb merge.
    "PreviousVerified"      BOOLEAN NULL,
    "PreviousSource"        VARCHAR(20) NULL,

    CONSTRAINT chk_attestation_entry_fields CHECK (
        ("EntryPoint" = 'REVIEWER_DIRECT'
            AND "ResearcherUserID" IS NULL
            AND "AttestationChoice" IS NULL)
        OR
        ("EntryPoint" = 'RESEARCHER_ATTESTATION'
            AND "ResearcherUserID" IS NOT NULL
            AND "AttestationChoice" IS NOT NULL)
    )
);

-- At most one PENDING attestation per (paper, researcher) -- Slice 2+'s
-- submission endpoint relies on this to reject a duplicate attestation
-- outright rather than needing its own read-then-write race check.
-- ResearcherUserID IS NOT NULL in the WHERE clause is technically
-- redundant with chk_attestation_entry_fields (only RESEARCHER_ATTESTATION
-- rows have a non-null ResearcherUserID, and only those are ever PENDING
-- in practice) but kept explicit so the index's own intent reads correctly
-- in isolation.
CREATE UNIQUE INDEX IF NOT EXISTS uq_attestation_active_per_researcher
    ON "AffiliationAttestation" ("PaperID", "ResearcherUserID")
    WHERE "Status" = 'PENDING' AND "ResearcherUserID" IS NOT NULL;

-- The reviewer queue's own listing (Slice 2+ -- Slice 1's queue lists
-- ResearchPaper directly, not this table; this index is here now so no
-- second migration is needed when Slice 2 lands).
CREATE INDEX IF NOT EXISTS idx_attestation_tenant_status_created
    ON "AffiliationAttestation" ("TenantID", "Status", "CreatedAt" DESC);

-- The SUPERSEDED fan-out UPDATE ("every other PENDING ALBAHA/NOT_ALBAHA
-- attestation for this PaperID") -- used by Slice 1's own REVIEWER_DIRECT
-- decision path today, even though it affects 0 rows until Slice 2 ships.
CREATE INDEX IF NOT EXISTS idx_attestation_paper_status
    ON "AffiliationAttestation" ("PaperID", "Status");

-- -----------------------------------------------------------------------------
-- "review_affiliation" permission -- deliberately separate from
-- "approve_paper_submissions" (a different review queue; granting/revoking
-- one must never silently affect the other). Same role set and same
-- Role."Name" + "TenantID" matching convention as
-- 20261201_approve_paper_submissions_permission.sql and
-- sprint12_personal_dashboard_permission.sql (Admin does NOT get new
-- permissions automatically -- has_litrix_perm() is a plain RolePermission
-- lookup with no role-name special-case).
-- -----------------------------------------------------------------------------

INSERT INTO "Permission" ("Code", "Description", "Category")
VALUES
    ('review_affiliation',
     'Decide any NULL-affiliation ResearchPaper TRUE/FALSE, and review/approve affiliation attestations, in own tenant',
     'admin')
ON CONFLICT ("Code") DO NOTHING;

INSERT INTO "RolePermission" ("RoleID", "PermissionID")
SELECT r."RoleID", p."PermissionID"
  FROM "Role"       r
  CROSS JOIN "Permission" p
 WHERE r."Name"     IN ('Admin', 'Dean', 'HoD', 'Researcher/Super Admin')
   AND r."TenantID" = 1
   AND p."Code"     = 'review_affiliation'
ON CONFLICT DO NOTHING;

COMMIT;
