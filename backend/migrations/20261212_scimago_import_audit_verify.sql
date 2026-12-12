-- Verification SELECTs for 20261212_scimago_import_audit.sql.

SELECT column_name, data_type, is_nullable
  FROM information_schema.columns
 WHERE table_name = 'ScimagoImportAudit'
 ORDER BY ordinal_position;
-- expect: ImportAuditID, RankingID, RunID, ImportedAt, RevertedAt

SELECT conname, pg_get_constraintdef(oid)
  FROM pg_constraint
 WHERE conrelid = '"ScimagoImportAudit"'::regclass;
-- expect: primary key on ImportAuditID, FK RankingID -> JournalRankings(RankingID)

SELECT indexname FROM pg_indexes WHERE tablename = 'ScimagoImportAudit';
-- expect: primary key index + idx_scimago_import_audit_runid +
-- idx_scimago_import_audit_rankingid

SELECT count(*) FROM "ScimagoImportAudit";
