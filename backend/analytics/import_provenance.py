"""
Shared helper for wiring ingestion paths to ImportRun / PaperImportRecord /
PaperFieldProvenance (Phase 3.2, Slice 1 -- Manual Entry only; the other 6
confirmed ResearchPaper-insert paths are not wired by this module yet).

Split by durability requirement, not by table:
  - create_and_commit_import_run() / record_tenant_resolution_failure() /
    record_failure_independently() each open their OWN transaction.atomic()
    block and commit before returning -- they must survive regardless of
    what happens to the caller's own, separate write attempt. A FAILED
    outcome recorded inside the same transaction that is about to roll
    back would be erased along with it (Phase 3.2 "Gap C").
  - record_success() takes the CALLER's own cursor and participates in the
    caller's own transaction -- on success, everything commits together,
    which is correct: there is nothing to protect against on that path.

ATOMIC_REQUESTS is confirmed absent (Django default False) in
litrix_backend/settings.py (verified by direct grep, Phase 3.2), so a bare
`with transaction.atomic():` opened outside an already-open one is a
genuine, independent transaction here, not a nested savepoint.

PaperImportRecord.TenantID is NOT NULL (verified live in litrix_mt_test,
Phase 3.1G) -- record_tenant_resolution_failure() therefore never writes a
PaperImportRecord row; there is no valid value for that column when
resolution itself is what failed. The failure is recorded only in
ImportRun.ErrorSummary (nullable), per the explicit Phase 3.2 decision.
"""
from django.db import transaction, connection


def resolve_tenant_for_user(cur, user_id):
    """Returns Users.TenantID for user_id, or None if the user doesn't
    exist or has no tenant. Never guesses, never defaults to anything."""
    cur.execute('SELECT "TenantID" FROM "Users" WHERE "UserID" = %s', (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def create_and_commit_import_run(tenant_id, initiated_by_user_id, import_type):
    """Creates ImportRun(Status='RUNNING') and commits it in its own,
    independent transaction, BEFORE the caller's own write attempt begins.
    Returns the new ImportRunID."""
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(
                '''
                INSERT INTO "ImportRun"
                    ("TenantID", "InitiatedByUserID", "ImportType", "Status", "StartedAt")
                VALUES (%s, %s, %s, 'RUNNING', NOW())
                RETURNING "ImportRunID"
                ''',
                (tenant_id, initiated_by_user_id, import_type),
            )
            return cur.fetchone()[0]


def _close_run_failed_no_record(import_run_id, error_summary):
    """Shared by record_tenant_resolution_failure() and
    record_unexpected_failure(): both cases write NO PaperImportRecord (no
    valid TenantID in one case, no paper/attempt-level outcome at all in
    the other), so TotalRecords/FailedRecords stay 0 -- FailedRecords
    counts PaperImportRecord rows only, per the explicit Phase 3.2
    decision, and neither of these two paths writes one. Own, independent
    transaction."""
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(
                '''
                UPDATE "ImportRun"
                SET "Status" = 'FAILED', "CompletedAt" = NOW(),
                    "ErrorSummary" = %s, "TotalRecords" = 0, "FailedRecords" = 0
                WHERE "ImportRunID" = %s
                ''',
                (error_summary, import_run_id),
            )


def record_tenant_resolution_failure(import_run_id, user_id, reason):
    """Closes an ImportRun as FAILED when TenantID itself could not be
    resolved. Writes no PaperImportRecord -- see module docstring."""
    _close_run_failed_no_record(import_run_id, f"UserID {user_id}: {reason}")


def record_unexpected_failure(import_run_id, exc):
    """Closes an ImportRun as FAILED when an exception OTHER than the two
    known business exceptions (DuplicateDoiConflict/TitleDuplicatesFound)
    propagated out of the main write attempt. Writes no PaperImportRecord:
    transaction.atomic() has already rolled back any partial ResearchPaper
    write, so there is no paper-level outcome to attach one to -- this is
    a system-level failure, recorded at the ImportRun level only, same as
    record_tenant_resolution_failure(). The caller is responsible for
    re-raising `exc` after calling this -- it is not swallowed here."""
    summary = f"{type(exc).__name__}: {exc}"[:500]
    _close_run_failed_no_record(import_run_id, summary)


def record_failure_independently(import_run_id, tenant_id, researcher_id,
                                   source_record_id, operation_type, error_details):
    """Writes a FAILED or DUPLICATE_CANDIDATE PaperImportRecord and closes
    the ImportRun, in a fresh, independent transaction -- survives
    regardless of what happens to the caller's own (already-failed) write
    attempt, or to anything else that happens afterward in the same
    request. TenantID here is always a real, already-resolved value
    (resolution itself did not fail; the ResearchPaper write did).

    `operation_type` must be 'FAILED' (a real write attempt failed, e.g. a
    DOI conflict) or 'DUPLICATE_CANDIDATE' (a title-fuzzy match was found
    and rejected before any write was attempted) -- the two are NOT the
    same outcome and must not share one hardcoded value."""
    assert operation_type in ('FAILED', 'DUPLICATE_CANDIDATE'), operation_type
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(
                '''
                INSERT INTO "PaperImportRecord"
                    ("ImportRunID", "TenantID", "ResearcherID", "PaperID",
                     "SourceRecordID", "OperationType", "ErrorDetails")
                VALUES (%s, %s, %s, NULL, %s, %s, %s)
                ''',
                (import_run_id, tenant_id, researcher_id, source_record_id,
                 operation_type, error_details),
            )
            cur.execute(
                '''
                UPDATE "ImportRun"
                SET "Status" = 'FAILED', "CompletedAt" = NOW(),
                    "ErrorSummary" = %s, "TotalRecords" = 1, "FailedRecords" = 1
                WHERE "ImportRunID" = %s
                ''',
                (error_details, import_run_id),
            )


def record_success(cur, import_run_id, tenant_id, researcher_id, paper_id,
                    source_record_id, field_values, source_provider):
    """Writes one CREATED PaperImportRecord + one PaperFieldProvenance row
    per non-None field, and closes the ImportRun as COMPLETED -- all using
    the CALLER's own cursor/transaction, so it commits atomically together
    with the ResearchPaper write that just succeeded."""
    cur.execute(
        '''
        INSERT INTO "PaperImportRecord"
            ("ImportRunID", "TenantID", "ResearcherID", "PaperID", "SourceRecordID", "OperationType")
        VALUES (%s, %s, %s, %s, %s, 'CREATED')
        RETURNING "RecordID"
        ''',
        (import_run_id, tenant_id, researcher_id, paper_id, source_record_id),
    )
    record_id = cur.fetchone()[0]

    for field_name, value in field_values.items():
        if value is None:
            continue
        cur.execute(
            '''
            INSERT INTO "PaperFieldProvenance"
                ("PaperID", "ImportRunID", "PaperImportRecordID", "FieldName",
                 "SourceProvider", "AppliedValue", "Decision")
            VALUES (%s, %s, %s, %s, %s, %s, 'APPLIED_EMPTY')
            ''',
            (paper_id, import_run_id, record_id, field_name, source_provider, str(value)),
        )

    cur.execute(
        '''
        UPDATE "ImportRun"
        SET "Status" = 'COMPLETED', "CompletedAt" = NOW(),
            "TotalRecords" = 1, "SuccessfulRecords" = 1
        WHERE "ImportRunID" = %s
        ''',
        (import_run_id,),
    )
