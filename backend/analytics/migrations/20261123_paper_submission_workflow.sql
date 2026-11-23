-- =============================================================================
-- Phase 3 (DOI-Based Research Submission) — PaperSubmission / PaperSubmissionReview
-- =============================================================================
-- THIS FILE IS A SCHEMA ARTIFACT ONLY -- not applied to any database by
-- this phase. A future, explicitly-approved phase applies it with
-- backend/tools/run_migration.py exactly as every other file here.
--
-- Builds on the already-committed PaperMetadataJob (20261123_paper_metadata_job.sql)
-- but does not alter it. Builds on ResearchPaper/Authors but writes to them
-- only at approval time, via paper_submission_service.py -- never here.
--
-- Reviewer resolution (Works_In -> Department.HeadID, fallback
-- Department.CollegeID -> College.DeanID) is enforced entirely in
-- paper_submission_service.py, server-side, at submission-creation time --
-- ReviewerUserID/ReviewerScope below are the RESULT of that resolution,
-- recorded once, never a client-supplied value and never re-derived from
-- a client-supplied DepartmentID/CollegeID on approve/reject.
-- =============================================================================

CREATE TABLE IF NOT EXISTS "PaperSubmission" (
    "SubmissionID"          SERIAL PRIMARY KEY,

    -- Bare integer, no FK -- matches ResearchPaper/Department/PaperMetadataJob's
    -- own TenantID columns (no dedicated Tenant table exists in this schema).
    "TenantID"              INTEGER NOT NULL,

    "ResearcherUserID"      INTEGER NOT NULL REFERENCES "Users"("UserID"),
    "MetadataJobID"         INTEGER NOT NULL REFERENCES "PaperMetadataJob"("JobID"),

    -- Always normalize_doi()'s output, matching uq_paper_doi_normalized's
    -- own lower(trim(...)) convention on ResearchPaper.
    "Doi"                   VARCHAR(255) NOT NULL,

    -- A frozen copy of PaperMetadataJob.ResultPayload at submission time --
    -- what the researcher (and later the reviewer) actually saw. Approval
    -- creates the ResearchPaper FROM this snapshot, never by re-reading the
    -- job row again (the job could, in principle, have been re-run/changed
    -- since). Shape: {paper_title, journal, issn, publisher, year, doi,
    -- type, source, authors:[{name,orcid,affiliation}], abstract,
    -- field_sources} -- see paper_metadata_job_queue.py / lookups/core.py.
    "MetadataSnapshot"      JSONB NOT NULL,

    "Status"                VARCHAR(30) NOT NULL DEFAULT 'PENDING_REVIEW'
                               CHECK ("Status" IN (
                                   'PENDING_REVIEW', 'APPROVED', 'REJECTED', 'REVIEWER_UNASSIGNED'
                               )),

    -- The server-resolved reviewer. NULL only when Status = 'REVIEWER_UNASSIGNED'.
    "ReviewerUserID"        INTEGER NULL REFERENCES "Users"("UserID"),
    "ReviewerScope"         VARCHAR(20) NULL CHECK ("ReviewerScope" IN ('DEPARTMENT', 'COLLEGE')),

    -- The department the resolution walked through (even when it ended up
    -- escalating to a college dean, or finding nobody at all) -- kept for
    -- audit/debugging of "who should have reviewed this and why didn't they."
    "ReviewerDepartmentID"  INTEGER NULL REFERENCES "Department"("DepartmentID"),

    "CreatedAt"             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    "UpdatedAt"             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    "DecidedAt"             TIMESTAMPTZ NULL,

    -- Set only on Status = 'APPROVED', by the same transaction that creates
    -- the ResearchPaper row -- never set independently of that write.
    "CreatedPaperID"        INTEGER NULL REFERENCES "ResearchPaper"("PaperID")
);

-- Duplicate-active-submission guard: at most one ACTIVE (PENDING_REVIEW or
-- REVIEWER_UNASSIGNED) submission per (tenant, normalized DOI). APPROVED/
-- REJECTED rows never block a fresh submission for the same DOI (e.g. after
-- a rejection, nothing stops a corrected resubmission under Phase 4).
-- Mirrors uq_paper_doi_normalized's and uq_paper_metadata_job_active_doi's
-- own partial-index convention exactly.
CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_submission_active_doi
    ON "PaperSubmission" ("TenantID", "Doi")
    WHERE "Status" IN ('PENDING_REVIEW', 'REVIEWER_UNASSIGNED');

-- Researcher's own "my submissions" list.
CREATE INDEX IF NOT EXISTS idx_paper_submission_researcher
    ON "PaperSubmission" ("TenantID", "ResearcherUserID", "CreatedAt" DESC);

-- Reviewer's own review queue -- the exact shape list_submissions_for_reviewer()
-- queries, so the scope filter in Section 6.B of the brief ("enforce ...
-- in the database query itself") is backed by a real index, not a scan.
CREATE INDEX IF NOT EXISTS idx_paper_submission_reviewer
    ON "PaperSubmission" ("TenantID", "ReviewerUserID", "Status", "CreatedAt" DESC);

CREATE TABLE IF NOT EXISTS "PaperSubmissionReview" (
    "ReviewID"          SERIAL PRIMARY KEY,
    "SubmissionID"       INTEGER NOT NULL REFERENCES "PaperSubmission"("SubmissionID"),
    "ReviewerUserID"     INTEGER NOT NULL REFERENCES "Users"("UserID"),
    "Decision"           VARCHAR(20) NOT NULL CHECK ("Decision" IN ('APPROVED', 'REJECTED')),

    -- Required (enforced in paper_submission_service.py, not here) for
    -- REJECTED; optional for APPROVED.
    "Reason"             TEXT NULL,

    "ReviewerScope"      VARCHAR(20) NULL CHECK ("ReviewerScope" IN ('DEPARTMENT', 'COLLEGE')),
    "DecidedAt"          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Append-only audit trail per submission -- mirrors AuthorReviewQueue's own
-- ReviewedByUserID/ReviewedAt/ReviewerNotes shape, but as a full history
-- table rather than a single mutable row (a submission can legally receive
-- only one decision under Phase 3's state machine, but the history table
-- shape is kept separate from PaperSubmission's own current-state columns
-- so a future reassignment/correction-request phase can append further
-- rows without a schema change).
CREATE INDEX IF NOT EXISTS idx_paper_submission_review_submission
    ON "PaperSubmissionReview" ("SubmissionID", "DecidedAt" DESC);
