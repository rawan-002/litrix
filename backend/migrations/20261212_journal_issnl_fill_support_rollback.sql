-- Rollback for 20261212_journal_issnl_fill_support.sql.
--
-- Drops only the audit table -- NOT the "IssnL" column itself, since
-- journals-normalization's own migration (see the forward migration's
-- comment) may also depend on that column existing for an unrelated
-- tool; dropping it here could break that branch's own data once
-- merged. If "IssnL" truly needs to go, drop it separately once both
-- consumers are confirmed gone.
--
-- Destructive: loses revert history for any apply_journal_issnl_fill.py
-- run. Only run this after reverting (or deliberately keeping) every
-- run you care about.

BEGIN;

DROP TABLE IF EXISTS "JournalIssnFillAudit";

COMMIT;
