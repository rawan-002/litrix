-- Verification SELECTs for 20261212_journal_issnl_fill_support.sql.

SELECT column_name, data_type, character_maximum_length, is_nullable
  FROM information_schema.columns
 WHERE table_name = 'Journals' AND column_name = 'IssnL';
-- expect: one row, varchar(20), nullable

SELECT column_name, data_type, is_nullable
  FROM information_schema.columns
 WHERE table_name = 'JournalIssnFillAudit'
 ORDER BY ordinal_position;
-- expect: IssnFillAuditID, JournalID, OldIssnL, NewIssnL, RunID, AppliedAt, RevertedAt

SELECT conname, pg_get_constraintdef(oid)
  FROM pg_constraint
 WHERE conrelid = '"JournalIssnFillAudit"'::regclass;
-- expect: primary key on IssnFillAuditID, FK JournalID -> Journals(JournalID)

SELECT indexname FROM pg_indexes WHERE tablename = 'JournalIssnFillAudit';
-- expect: primary key index + idx_journalissnfillaudit_runid +
-- idx_journalissnfillaudit_journalid + idx_journalissnfillaudit_unreverted

SELECT count(*) FROM "JournalIssnFillAudit";
