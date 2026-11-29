-- =============================================================================
-- Phase 3.3 -- PaperSubmission.SubmissionType / ExistingPaperID /
-- ResearcherAuthorOrder / ClaimedAuthorID (CLAIM flow + author position)
-- =============================================================================
-- A submission is either:
--   NEW   -- the DOI resolves to no existing ResearchPaper. Approval
--            CREATES one (unchanged from Phase 3.2). ResearcherAuthorOrder
--            (nullable) is the 1-based position in the fetched author
--            list the researcher identified as themself; NULL means
--            "I'm not in the list" -- approval appends a new Authors row.
--   CLAIM -- the DOI ALREADY belongs to a ResearchPaper, anywhere (this
--            is a GLOBAL check -- uq_paper_doi_normalized is itself a
--            global constraint, not per-tenant; the shared-paper policy
--            spans tenants). Approval creates NO new ResearchPaper --
--            only links the researcher into the EXISTING paper's
--            Authors, via ClaimedAuthorID (nullable, same "not in the
--            list -> append" meaning as ResearcherAuthorOrder, but
--            pointing at a real, already-existing Authors.AuthorLinkID
--            rather than a position in a not-yet-created list).
--
-- Authors uniqueness: confirmed on production (do NOT re-create here) --
-- "Authors" already has uq_authors_user_paper UNIQUE ("UserID","PaperID"),
-- non-partial (NULL UserIDs never collide with each other, Postgres's
-- standard NULL-uniqueness semantics). paper_submission_service.py uses
-- ON CONFLICT ("UserID","PaperID") DO NOTHING wherever it appends a new
-- Authors row, same convention scholar.py/orcid.py/manual_paper_service.py
-- already use.
--
-- MUST be applied as ONE transaction (wrapped in BEGIN/COMMIT below) --
-- the DROP INDEX + CREATE INDEX pair for uq_paper_submission_active_doi
-- must never be observed with the index missing between them; run_migration.py
-- (and the standalone psycopg2 scripts this phase used instead, per
-- CLAUDE.md's .env-isolation rule) both execute a whole file as the
-- autocommit-off default, but this file is explicit about it rather than
-- relying on that default, since the file could otherwise be hand-run
-- statement-by-statement in e.g. psql with autocommit on. Every statement
-- below (ALTER TABLE ADD/DROP COLUMN/CONSTRAINT, DROP INDEX, a plain
-- non-CONCURRENT CREATE INDEX) is fully transaction-safe in Postgres --
-- the one statement that is NOT (CREATE INDEX CONCURRENTLY) is
-- deliberately not used here. Idempotent: re-running this file on an
-- already-migrated database is a no-op (verified by applying it twice in
-- a row on litrix_mt_test, Phase 3.3 review).
-- =============================================================================

BEGIN;

ALTER TABLE "PaperSubmission"
    ADD COLUMN IF NOT EXISTS "SubmissionType" VARCHAR(8)
        NOT NULL DEFAULT 'NEW'
        CHECK ("SubmissionType" IN ('NEW', 'CLAIM')),
    ADD COLUMN IF NOT EXISTS "ExistingPaperID" INTEGER
        REFERENCES "ResearchPaper"("PaperID"),
    ADD COLUMN IF NOT EXISTS "ResearcherAuthorOrder" SMALLINT,
    ADD COLUMN IF NOT EXISTS "ClaimedAuthorID" INTEGER
        REFERENCES "Authors"("AuthorLinkID");

-- Each type uses only ITS OWN selector field -- ResearcherAuthorOrder is
-- NEW-only, ClaimedAuthorID is CLAIM-only, ExistingPaperID is CLAIM-only
-- (required there, since approval needs it to know what to link into).
-- Neither selector field is required to be NON-NULL -- NULL is a valid,
-- meaningful value for both ("I'm not in the list" -> append a new
-- Authors row on approval) -- this constraint only enforces that the
-- WRONG type's selector is never populated. DROP IF EXISTS first --
-- Postgres has no ADD CONSTRAINT IF NOT EXISTS, so a re-run would
-- otherwise fail with "constraint already exists" instead of being a
-- no-op (review fix: migration-safety idempotency).
ALTER TABLE "PaperSubmission" DROP CONSTRAINT IF EXISTS chk_submission_type_fields;
ALTER TABLE "PaperSubmission"
    ADD CONSTRAINT chk_submission_type_fields CHECK (
        ("SubmissionType" = 'NEW'   AND "ExistingPaperID" IS NULL     AND "ClaimedAuthorID" IS NULL)
        OR
        ("SubmissionType" = 'CLAIM' AND "ExistingPaperID" IS NOT NULL AND "ResearcherAuthorOrder" IS NULL)
    );

-- Re-scope the existing active-DOI guard to NEW submissions only. Before
-- this phase it applied to every SubmissionType; now that CLAIM exists,
-- leaving it unscoped would wrongly block two different co-authors from
-- each having an active CLAIM on the SAME paper/DOI at the same time
-- (correction, Phase 3.3: "Two co-authors in the same tenant must be able
-- to claim the same paper at the same time"). DROP + CREATE rather than
-- an in-place predicate change -- Postgres has no ALTER INDEX for a
-- partial index's WHERE clause. Both statements run inside this same
-- transaction (see header note above) -- the table is never observably
-- without this guard, even for a concurrent writer, since the DROP's
-- lock is held until COMMIT.
DROP INDEX IF EXISTS uq_paper_submission_active_doi;
CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_submission_active_doi
    ON "PaperSubmission" ("TenantID", "Doi")
    WHERE "Status" IN ('PENDING_REVIEW', 'REVIEWER_UNASSIGNED') AND "SubmissionType" = 'NEW';

-- New guard for CLAIM: at most one ACTIVE claim per (tenant, existing
-- paper, researcher) -- scoped by ResearcherUserID specifically so
-- DIFFERENT co-authors claiming the SAME paper never collide with each
-- other, only a single researcher re-claiming the same paper twice.
CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_submission_active_claim
    ON "PaperSubmission" ("TenantID", "ExistingPaperID", "ResearcherUserID")
    WHERE "SubmissionType" = 'CLAIM' AND "Status" IN ('PENDING_REVIEW', 'REVIEWER_UNASSIGNED');

COMMIT;
