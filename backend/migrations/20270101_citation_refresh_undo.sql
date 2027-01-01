-- The old values of every paper a citation refresh writes, so that a run can be
-- undone after a server restart. Until now they were only in files under
-- data/citation_audit, and Render loses those at every restart.
--
-- Written by citations/refresh_hybrid.py --apply in the same transaction as the
-- paper. Read by its --undo-run and --list-runs.
--
-- Apply this BEFORE deploying the code: --apply refuses to run without the table.
--
-- "PaperID" has no foreign key on purpose: deleting or merging a paper must still
-- work, and --undo-run reports a paper that no longer exists.
--
-- Safe to run twice. Changes no existing table.
BEGIN;

CREATE TABLE IF NOT EXISTS "CitationRefreshUndo" (
    "RunID"     VARCHAR(64) NOT NULL,
    "PaperID"   INTEGER     NOT NULL,
    "OldTotal"  INTEGER     NOT NULL,
    "NewTotal"  INTEGER     NOT NULL,
    "Old"       JSONB       NOT NULL,
    "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
    "UndoneAt"  TIMESTAMPTZ,
    PRIMARY KEY ("RunID", "PaperID")
);

COMMIT;
