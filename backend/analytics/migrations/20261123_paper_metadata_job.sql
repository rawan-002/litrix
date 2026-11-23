-- =============================================================================
-- Phase 2 (DOI-Based Research Submission) — PaperMetadataJob
-- =============================================================================
-- A PostgreSQL-backed job queue for asynchronous DOI metadata retrieval
-- (CrossRef/OpenAlex). Modeled on this project's two existing precedents:
-- the AuthorReviewQueue/MergeApproval human-decision-queue shape
-- (sprint8_author_review_queue.sql, sprint11_merge_approval.sql) for the
-- table's own conventions, and send_due_notifications.py's
-- FOR UPDATE SKIP LOCKED claim pattern for the worker side.
--
-- THIS FILE IS A SCHEMA ARTIFACT ONLY -- not applied to any database by
-- this phase. A future, explicitly-approved phase applies it with
-- backend/tools/run_migration.py exactly as every other file here.
--
-- Scope: this table holds ONLY the metadata-retrieval job queue. It has
-- no foreign key to, and creates no row in, ResearchPaper/Authors/
-- MergeApproval -- Phase 2 explicitly does not create official papers.
-- The PaperSubmission/PaperSubmissionReview tables from the Phase 1
-- blueprint are a separate, later migration.
-- =============================================================================

CREATE TABLE IF NOT EXISTS "PaperMetadataJob" (
    "JobID"             SERIAL PRIMARY KEY,

    -- No FK: TenantID is a bare integer column everywhere in this schema
    -- (confirmed -- no dedicated Tenant table exists anywhere in this
    -- project), matching ResearchPaper/MergeApproval/Department's own
    -- TenantID columns exactly.
    "TenantID"          INTEGER NOT NULL,
    "RequestedByUserID" INTEGER NOT NULL REFERENCES "Users"("UserID"),

    -- Always normalize_doi()'s output -- never the raw, as-typed value.
    -- Same 255-char width as PaperSubmission's own Doi column in the
    -- Phase 1 blueprint, well above any real DOI's length.
    "Doi"               VARCHAR(255) NOT NULL,

    "Status"            VARCHAR(20) NOT NULL DEFAULT 'QUEUED'
                          CHECK ("Status" IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),

    "Attempts"          SMALLINT NOT NULL DEFAULT 0,
    "MaxAttempts"       SMALLINT NOT NULL DEFAULT 5,

    -- When this job becomes eligible to be claimed again. Set to NOW() on
    -- creation (immediately claimable) and pushed forward on a retryable
    -- failure (bounded exponential backoff -- see paper_metadata_job_queue.py).
    "NextRetryAt"       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Heartbeat / stale-claim detection. Set when a worker claims the job
    -- (Status -> RUNNING), cleared on completion or recovery.
    "LockedAt"          TIMESTAMPTZ NULL,
    "LockedBy"          VARCHAR(100) NULL,  -- worker identifier, observability only

    "StartedAt"         TIMESTAMPTZ NULL,
    "CompletedAt"       TIMESTAMPTZ NULL,

    -- A short, safe, caller-controlled code (e.g. 'NOT_FOUND',
    -- 'LOOKUP_EXCEPTION') -- never a raw exception string. ErrorMessage
    -- is similarly always truncated before being stored (see
    -- paper_metadata_job_queue.complete_job_failure()).
    "ErrorCode"         VARCHAR(50) NULL,
    "ErrorMessage"      VARCHAR(500) NULL,

    "ResultPayload"     JSONB NULL,   -- paper_metadata_by_doi()'s return dict, on success
    "ProviderUsed"      VARCHAR(20) NULL,  -- 'CrossRef' / 'OpenAlex', from the result's own "source"

    "CreatedAt"         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Deduplication: at most one ACTIVE (QUEUED or RUNNING) job per
-- (tenant, normalized DOI). A SUCCEEDED or FAILED job does NOT block a
-- fresh request -- see paper_metadata_job_queue.py's own re-request
-- policy (a recent SUCCEEDED job is handed back as-is within a reuse
-- window; an old SUCCEEDED or any FAILED job allows a brand-new one).
-- Mirrors uq_paper_doi_normalized's own partial-index convention.
CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_metadata_job_active_doi
    ON "PaperMetadataJob" ("TenantID", "Doi")
    WHERE "Status" IN ('QUEUED', 'RUNNING');

-- The worker's claim query scans exactly this shape
-- (Status = 'QUEUED' AND NextRetryAt <= NOW()).
CREATE INDEX IF NOT EXISTS idx_paper_metadata_job_claimable
    ON "PaperMetadataJob" ("NextRetryAt")
    WHERE "Status" = 'QUEUED';

-- Stale-RUNNING-job recovery sweep scans this shape
-- (Status = 'RUNNING' AND LockedAt < cutoff).
CREATE INDEX IF NOT EXISTS idx_paper_metadata_job_running_locked_at
    ON "PaperMetadataJob" ("LockedAt")
    WHERE "Status" = 'RUNNING';

-- Read path: "my jobs" / a tenant-scoped status lookup by id already uses
-- the primary key; this supports a future "list my recent jobs" view.
CREATE INDEX IF NOT EXISTS idx_paper_metadata_job_tenant_user_created
    ON "PaperMetadataJob" ("TenantID", "RequestedByUserID", "CreatedAt" DESC);
