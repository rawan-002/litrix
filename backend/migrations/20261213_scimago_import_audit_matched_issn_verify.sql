-- Verification SELECTs for 20261213_scimago_import_audit_matched_issn.sql.

SELECT column_name, data_type, character_maximum_length, is_nullable
  FROM information_schema.columns
 WHERE table_name = 'ScimagoImportAudit' AND column_name = 'MatchedIssn';
-- expect: MatchedIssn, character varying, 20, YES

SELECT count(*) AS total_rows,
       count("MatchedIssn") AS rows_with_matched_issn
  FROM "ScimagoImportAudit";
