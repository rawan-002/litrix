-- Rollback for 20261208_wrong_doi_audit.sql.
--
-- Only drops the audit table itself -- NEVER touches "ResearchPaper".
-- Run this ONLY after confirming (via apply_wrong_doi_fix.py --revert,
-- or manual review of every row) that no row's DOI-removal effect still
-- needs to be revertible -- dropping this table permanently loses the
-- audit trail of which PaperIDs were touched and what their prior state
-- was, with no way to recover it afterward.
DROP TABLE IF EXISTS "WrongDoiAudit";
