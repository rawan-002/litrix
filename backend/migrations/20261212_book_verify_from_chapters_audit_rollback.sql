-- Rollback for 20261212_book_verify_from_chapters_audit.sql.
--
-- Only drops the audit table itself -- NEVER touches "ResearchPaper".
-- Run this ONLY after confirming (via apply_book_verify_from_chapters.py
-- --revert, or manual review of every row) that no row's verification
-- effect still needs to be revertible -- dropping this table permanently
-- loses the audit trail of which PaperIDs were touched and what their
-- prior state was, with no way to recover it afterward.
DROP TABLE IF EXISTS "BookVerifyFromChaptersAudit";
