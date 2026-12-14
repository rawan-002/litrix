-- Support for apply_duplicate_exclusion.py (2026-12-14, phase 2 of the
-- duplicate-paper audit, see reports/duplicate_audit_2026-12-14/
-- design_note_phase2.md): reversible soft-exclusion of the non-survivor
-- ("loser") of an approved duplicate pair -- the loser row is NEVER
-- deleted. "ExcludedReason" already exists and already has this exact
-- soft-exclusion convention ('preprint', 'erratum', 'committee_or_
-- editorial', ...); this migration adds one new nullable column and one
-- new audit table, no changes to any existing column.
BEGIN;

ALTER TABLE "ResearchPaper" ADD COLUMN IF NOT EXISTS "DuplicateOfPaperID" INTEGER
    REFERENCES "ResearchPaper" ("PaperID") ON DELETE SET NULL;
-- ON DELETE SET NULL (not NO ACTION/CASCADE): if the survivor row is
-- ever deleted by some unrelated process, the loser merely loses its
-- pointer rather than blocking that delete or cascading a second one.

CREATE INDEX IF NOT EXISTS "idx_researchpaper_duplicateof" ON "ResearchPaper" ("DuplicateOfPaperID")
    WHERE "DuplicateOfPaperID" IS NOT NULL;

-- One row per (RunID, LoserPaperID) exclusion actually applied. Unlike
-- "MergeApproval"."LoserPaperID" (deliberately FK-less, because that
-- table's own merge path DELETES the loser row), both PaperIDs here get
-- a real FK -- this design never deletes either row.
CREATE TABLE IF NOT EXISTS "DuplicateExclusionAudit" (
    "ExclusionAuditID"           SERIAL PRIMARY KEY,
    "RunID"                      VARCHAR(64) NOT NULL,
    "SurvivorPaperID"            INTEGER NOT NULL REFERENCES "ResearchPaper" ("PaperID"),
    "LoserPaperID"               INTEGER NOT NULL REFERENCES "ResearchPaper" ("PaperID"),
    "InsertedAuthorLinkIds"      INTEGER[] NOT NULL DEFAULT '{}',
    "InsertedExternalAuthorIds"  INTEGER[] NOT NULL DEFAULT '{}',
    "SurvivorCitationsBefore"    INTEGER,
    "LoserCitationsAtMerge"      INTEGER,
    "LoserExcludedReasonBefore"  VARCHAR(50),
    "AppliedAt"                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    "RevertedAt"                 TIMESTAMPTZ,
    CONSTRAINT "duplicate_exclusion_audit_no_self_merge" CHECK ("SurvivorPaperID" <> "LoserPaperID")
);

CREATE INDEX IF NOT EXISTS "idx_duplicateexclusionaudit_runid" ON "DuplicateExclusionAudit" ("RunID");
CREATE INDEX IF NOT EXISTS "idx_duplicateexclusionaudit_loser" ON "DuplicateExclusionAudit" ("LoserPaperID");
CREATE INDEX IF NOT EXISTS "idx_duplicateexclusionaudit_unreverted" ON "DuplicateExclusionAudit" ("RevertedAt")
    WHERE "RevertedAt" IS NULL;

COMMIT;
