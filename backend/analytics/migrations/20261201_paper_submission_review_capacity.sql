-- =============================================================================
-- Phase 3.3 -- PaperSubmissionReview.DecisionCapacity
-- =============================================================================
-- Records WHICH capacity a decision was made in: the one resolved reviewer
-- (REVIEWER) or a holder of the new approve_paper_submissions permission
-- acting on a submission they were not resolved as the reviewer for
-- (PERMISSION). Written by paper_submission_service.approve_submission()/
-- reject_submission() on every row, going forward.
--
-- DEFAULT 'REVIEWER' is a safe backfill value only in the sense that it
-- matches this schema's own convention of defaulting new columns rather
-- than leaving them NULL -- it is not exercised by any real backfill,
-- since PaperSubmissionReview has 0 rows in production today (the
-- DOI-submission feature has never been used end-to-end yet).
--
-- Also adds the tenant+status index this phase's reviewer-queue listing
-- (list_submissions_for_permission_holder(), Backend Slice 6) will need --
-- added here, now, rather than in a later migration, since it is a pure
-- CREATE INDEX IF NOT EXISTS with no other dependency.
-- =============================================================================

ALTER TABLE "PaperSubmissionReview"
    ADD COLUMN IF NOT EXISTS "DecisionCapacity" VARCHAR(16)
        NOT NULL DEFAULT 'REVIEWER'
        CHECK ("DecisionCapacity" IN ('REVIEWER', 'PERMISSION'));

CREATE INDEX IF NOT EXISTS idx_paper_submission_tenant_status
    ON "PaperSubmission" ("TenantID", "Status", "CreatedAt" ASC);
