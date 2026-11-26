-- =============================================================================
-- Phase 3.1 — ImportRun / PaperImportRecord / PaperFieldProvenance
-- =============================================================================
-- A unified, provider-agnostic record of import operations (ImportRun),
-- per-record outcomes within a run (PaperImportRecord), and per-field
-- source/decision history on ResearchPaper (PaperFieldProvenance).
--
-- THIS FILE IS A SCHEMA ARTIFACT ONLY -- not applied to any database by
-- this phase (no database connection was made or authorized). A future,
-- explicitly-approved phase applies it with backend/tools/run_migration.py
-- exactly as every other file here.
--
-- Scope: schema only. No existing table is altered. No ingestion path is
-- wired to these tables yet (that is Phase 3.2+). No data is backfilled.
--
-- Deliberate deviation from this directory's two most recent siblings
-- (20261123_paper_metadata_job.sql, 20261123_paper_submission_workflow.sql):
-- those files give TenantID NO foreign key, on the stated belief that "no
-- dedicated Tenant table exists anywhere in this project." That belief was
-- independently re-checked during the Phase 3 audit and found to be wrong:
-- a real "Tenant" table exists (backend/analytics/migrations/sprint1_foundation.sql)
-- and "SyncJob" -- an applied, live table -- already FKs its own TenantID
-- to it (sprint2_sync.sql:5). The tables below follow SyncJob's correct
-- precedent instead of the two siblings' mistaken one.
--
-- Tenant ownership model (Phase 3.0C, approved): ResearchPaper has exactly
-- one TenantID; no cross-tenant paper-sharing association exists or is
-- introduced here. ImportRun.TenantID is nullable because a batch-capable
-- scraper run (manual.py, openalex_new_papers.py, scholar_new_papers.py,
-- scopus_attribution_fix.py run with no --user) can touch researchers from
-- more than one tenant in a single invocation; NULL here means "not
-- knowable/not single-tenant at the run level," never "global/no tenant."
-- Per-record ownership is still always resolved and stored on
-- PaperImportRecord itself (TenantID NOT NULL there), by the as-yet-unwired
-- write path, which must resolve it per researcher, inside the per-record
-- loop -- never once per run, never from a client/CLI-supplied value. None
-- of that resolution logic is implemented in this phase.
--
-- Known limitation, documented rather than worked around (per this phase's
-- own instruction not to invent an unsafe constraint): PostgreSQL CHECK
-- constraints cannot reference another table, and ResearchPaper has no
-- existing UNIQUE("TenantID","PaperID") to hang a composite FK off of --
-- adding one would be an alteration to ResearchPaper, which this phase may
-- not make. So "a PaperImportRecord cannot reference a Paper belonging to
-- another Tenant" is NOT enforced at the DB level by this migration. It is
-- enforced only by the write path correctly resolving TenantID before
-- insert (Phase 3.2+) -- the same place TenantID has to be resolved anyway.
-- A BEFORE INSERT/UPDATE trigger was considered and rejected for this phase
-- specifically: it would be the first trigger anywhere in this schema, and
-- it cannot be exercised without a live Postgres connection, which this
-- phase does not have. Revisit as a real option once Phase 3.2+'s write
-- path exists and an actual test database is available to validate it.
-- =============================================================================

CREATE TABLE IF NOT EXISTS "ImportRun" (
    "ImportRunID"            BIGSERIAL PRIMARY KEY,

    -- Nullable: see the tenant-ownership note above. Proper FK, unlike
    -- PaperMetadataJob/PaperSubmission's bare-int TenantID (see header).
    "TenantID"               INTEGER NULL REFERENCES "Tenant"("TenantID"),

    -- NULL for an unattended CLI/cron invocation -- there is no
    -- authenticated "importing user" for a script run from a terminal.
    "InitiatedByUserID"      INTEGER NULL REFERENCES "Users"("UserID"),

    -- Exactly the 7 production ResearchPaper-insert paths confirmed by the
    -- Phase 3 audit (manual_paper_service.py, paper_submission_service.py,
    -- scrapers/scholar.py [+scholar_new_papers.py], scrapers/orcid.py
    -- [reused by scopus.py/openalex_new_papers.py], scrapers/manual.py,
    -- scopus_attribution_fix.py). Deliberately NOT including a 'SYNC' value
    -- for SyncJob -- that table stays independent per Phase 3.0's open
    -- decision #2, not folded into ImportRun in this phase.
    "ImportType"             VARCHAR(32) NOT NULL
                               CHECK ("ImportType" IN (
                                   'MANUAL_ENTRY', 'DOI_SUBMISSION', 'SCHOLAR',
                                   'OPENALEX', 'SCOPUS', 'ORCID', 'MANUAL_SCRAPE'
                               )),

    -- External provider, where one applies (NULL for MANUAL_ENTRY).
    "Provider"               VARCHAR(32) NULL,

    "Status"                 VARCHAR(24) NOT NULL DEFAULT 'QUEUED'
                               CHECK ("Status" IN (
                                   'QUEUED', 'RUNNING', 'COMPLETED',
                                   'PARTIALLY_COMPLETED', 'FAILED', 'CANCELLED'
                               )),

    "StartedAt"              TIMESTAMPTZ NULL,
    "CompletedAt"            TIMESTAMPTZ NULL,

    "TotalRecords"           INTEGER NOT NULL DEFAULT 0 CHECK ("TotalRecords" >= 0),
    "SuccessfulRecords"      INTEGER NOT NULL DEFAULT 0 CHECK ("SuccessfulRecords" >= 0),
    "FailedRecords"          INTEGER NOT NULL DEFAULT 0 CHECK ("FailedRecords" >= 0),
    "SkippedRecords"         INTEGER NOT NULL DEFAULT 0 CHECK ("SkippedRecords" >= 0),

    "ErrorSummary"           TEXT NULL,

    -- e.g. {"dry_run": true, "budget": 50, "force": false} -- whatever CLI
    -- flags/config were in effect for this specific run, for reproducibility.
    "ConfigurationSnapshot"  JSONB NULL,

    "CreatedAt"              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Tenant-scoped run listing ("my tenant's recent imports").
CREATE INDEX IF NOT EXISTS idx_importrun_tenant_created
    ON "ImportRun" ("TenantID", "CreatedAt" DESC);

-- "My own import runs" (Django-service-initiated runs only; NULL for CLI).
CREATE INDEX IF NOT EXISTS idx_importrun_initiator_created
    ON "ImportRun" ("InitiatedByUserID", "CreatedAt" DESC)
    WHERE "InitiatedByUserID" IS NOT NULL;

-- Operational dashboards: "what's currently running/queued, by type."
CREATE INDEX IF NOT EXISTS idx_importrun_type_status
    ON "ImportRun" ("ImportType", "Status");


CREATE TABLE IF NOT EXISTS "PaperImportRecord" (
    "RecordID"          BIGSERIAL PRIMARY KEY,

    -- No ON DELETE clause anywhere in this migration (defaults to NO
    -- ACTION) -- an ImportRun or ResearchPaper with dependent audit rows
    -- cannot be silently deleted out from under them (Section 4's
    -- requirement). This table's rows are audit history, not cache.
    "ImportRunID"        BIGINT NOT NULL REFERENCES "ImportRun"("ImportRunID"),

    -- Required, not inherited from PaperID (which is nullable) -- this is
    -- what makes a FAILED/REJECTED record's ownership recoverable even
    -- when no ResearchPaper was ever created. Proper FK (see header note).
    "TenantID"           INTEGER NOT NULL REFERENCES "Tenant"("TenantID"),

    -- Nullable only for a genuinely researcher-independent operation (none
    -- of the 7 confirmed production paths currently has one, but the
    -- column must not force a value that isn't always knowable).
    "ResearcherID"       INTEGER NULL REFERENCES "Users"("UserID"),

    -- Nullable: a FAILED/PENDING_APPROVAL/REJECTED/DUPLICATE_CANDIDATE
    -- record represents an attempt, not necessarily a created paper.
    "PaperID"            INTEGER NULL REFERENCES "ResearchPaper"("PaperID"),

    -- External reference for this attempt (a DOI, Scholar/OpenAlex ID, a
    -- PaperSubmission.SubmissionID, etc.) -- a plain string, not a FK to
    -- PaperMetadataJob/PaperSubmission, because those two tables' own
    -- migration files state they are schema artifacts only, not confirmed
    -- applied in the target environment (see header). A hard FK to a
    -- possibly-nonexistent table would make this migration unsafe to run
    -- independently of theirs.
    "SourceRecordID"     VARCHAR(255) NULL,

    "OperationType"      VARCHAR(24) NOT NULL
                           CHECK ("OperationType" IN (
                               'CREATED', 'UPDATED', 'SKIPPED', 'DUPLICATE_CANDIDATE',
                               'FAILED', 'PENDING_APPROVAL', 'REJECTED'
                           )),

    "Status"             VARCHAR(16) NOT NULL DEFAULT 'RESOLVED'
                           CHECK ("Status" IN ('PENDING', 'RESOLVED')),

    "ErrorDetails"        TEXT NULL,

    "CreatedAt"           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    "UpdatedAt"           TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Status represents whether the import record's own determination is
    -- pending or resolved. It does not represent downstream duplicate-merge
    -- resolution (Phase 3.1C Task 1) -- a DUPLICATE_CANDIDATE row is
    -- RESOLVED the moment it is written, even though the separate,
    -- protected Duplicate Merge subsystem may act on it later.
    CONSTRAINT chk_pir_pending_iff_approval CHECK (
        ("OperationType" = 'PENDING_APPROVAL') = ("Status" = 'PENDING')
    )
);

-- Retry/idempotency: at most one row per (run, external reference) -- a
-- retry of the SAME item within the SAME run is an UPDATE of this existing
-- row (Status/ErrorDetails/UpdatedAt), never a second INSERT. Deliberately
-- scoped to ImportRunID, NOT global: the same DOI/Scholar-ID legitimately
-- gets a brand-new row in a brand-new run next week/month -- a global
-- unique constraint on SourceRecordID alone would incorrectly block that
-- (Section 3's explicit question). Partial (WHERE NOT NULL) mirrors this
-- schema's existing convention (uq_paper_doi, uq_paper_submission_active_doi).
CREATE UNIQUE INDEX IF NOT EXISTS uq_paperimportrecord_run_source
    ON "PaperImportRecord" ("ImportRunID", "SourceRecordID")
    WHERE "SourceRecordID" IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_paperimportrecord_run
    ON "PaperImportRecord" ("ImportRunID");

CREATE INDEX IF NOT EXISTS idx_paperimportrecord_paper
    ON "PaperImportRecord" ("PaperID")
    WHERE "PaperID" IS NOT NULL;

-- The motivating query from the Phase 3.0C design: "show me all failed
-- Scopus imports for researcher X," which must work with no ResearchPaper
-- at all.
CREATE INDEX IF NOT EXISTS idx_paperimportrecord_tenant_researcher
    ON "PaperImportRecord" ("TenantID", "ResearcherID", "CreatedAt" DESC)
    WHERE "ResearcherID" IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_paperimportrecord_tenant_operationtype
    ON "PaperImportRecord" ("TenantID", "OperationType", "CreatedAt" DESC);


CREATE TABLE IF NOT EXISTS "PaperFieldProvenance" (
    "ProvenanceID"        BIGSERIAL PRIMARY KEY,

    -- Always required -- a provenance row only ever exists once a real
    -- ResearchPaper exists (Section 4's requirement). No ON DELETE clause:
    -- a ResearchPaper with provenance history cannot be silently deleted.
    "PaperID"             INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),

    -- Nullable: a field correction made outside any tracked import (e.g. a
    -- direct admin edit) legitimately has no ImportRun to point to.
    "ImportRunID"         BIGINT NULL REFERENCES "ImportRun"("ImportRunID"),

    -- Nullable only when provenance originates outside a per-paper import
    -- record (same reasoning as ImportRunID above).
    "PaperImportRecordID" BIGINT NULL REFERENCES "PaperImportRecord"("RecordID"),

    "FieldName"           VARCHAR(64) NOT NULL,
    "SourceProvider"      VARCHAR(32) NOT NULL,
    "SourceRecordID"      VARCHAR(255) NULL,
    "RetrievedAt"         TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- sha256 hex digests (64 chars), not full text -- avoids unbounded
    -- growth from repeatedly re-recording an UNCHANGED title/abstract on
    -- every refresh run (Section 3's explicit concern). AppliedValue is
    -- kept in full because it is the one value that matters operationally,
    -- and there is exactly one of it per row, never a duplicate-on-no-op.
    "PreviousValueHash"   VARCHAR(64) NULL,
    "IncomingValueHash"   VARCHAR(64) NULL,
    "AppliedValue"        TEXT NULL,

    "Decision"            VARCHAR(24) NOT NULL
                           CHECK ("Decision" IN (
                               'APPLIED_EMPTY', 'PRESERVED', 'REPLACED',
                               'UNCHANGED', 'REJECTED_VALIDATION'
                           )),

    -- A short human/machine-readable reason distinct from Decision itself
    -- (e.g. Decision='REJECTED_VALIDATION', DecisionReason='pub_year out of range').
    "DecisionReason"      VARCHAR(255) NULL,

    "CreatedAt"           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The retrieval contract's primary access pattern: get_field_provenance(paper_id, field_name).
CREATE INDEX IF NOT EXISTS idx_paperfieldprovenance_paper_field
    ON "PaperFieldProvenance" ("PaperID", "FieldName", "RetrievedAt" DESC);

CREATE INDEX IF NOT EXISTS idx_paperfieldprovenance_run
    ON "PaperFieldProvenance" ("ImportRunID")
    WHERE "ImportRunID" IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_paperfieldprovenance_record
    ON "PaperFieldProvenance" ("PaperImportRecordID")
    WHERE "PaperImportRecordID" IS NOT NULL;

-- Deliberately NOT adding "TenantID" to this table (Phase 3.0C's approved
-- decision, reaffirmed here) -- PaperID is never nullable here, so
-- tenant-scoped access always joins through ResearchPaper.TenantID; a
-- fourth copy of the same value would be redundant, not a real integrity
-- benefit (unlike PaperImportRecord.TenantID, which is not redundant
-- because its PaperID *is* nullable).
