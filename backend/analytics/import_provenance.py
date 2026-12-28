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

Phase 3.2, Slice 3 fix: a self-deadlock was found (and empirically
reproduced) where a duplicate SourceRecordID within one run causes
record_failure_independently_psycopg2()'s own INSERT to wait forever on
the caller's still-uncommitted row with the same
(ImportRunID, SourceRecordID) key -- while the caller's only thread is
the one blocked inside that very call. The real fix is in-run dedup at
the caller (scholar.py/scholar_new_papers.py skip a repeated
SourceRecordID before any write); every independent-connection function
below ALSO now runs `SET lock_timeout = '5s'` immediately after
connecting, as a safety net against any other way two connections could
conflict on the same unique key -- turning a permanent hang into a
bounded wait followed by a raised, loggable exception.
"""
from django.db import transaction, connection
from psycopg2.extras import Json


def resolve_tenant_for_user(cur, user_id):
    """Returns Users.TenantID for user_id, or None if the user doesn't
    exist or has no tenant. Never guesses, never defaults to anything."""
    cur.execute('SELECT "TenantID" FROM "Users" WHERE "UserID" = %s', (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def create_and_commit_import_run(tenant_id, initiated_by_user_id, import_type, config_snapshot=None):
    """Creates ImportRun(Status='RUNNING') and commits it in its own,
    independent transaction, BEFORE the caller's own write attempt begins.
    Returns the new ImportRunID.

    `config_snapshot` (Phase 3.2, Slice 4 addition, mirroring the
    psycopg2 variant's own Slice 3 addition) is an optional dict stored
    in ImportRun.ConfigurationSnapshot (JSONB). Defaults to None (column
    stays NULL), so Slice 1 callers that never pass it are completely
    unaffected. DOI Submission doesn't use this at creation time either
    (the submission_id it wants to store isn't known until AFTER the
    PaperSubmission row is inserted) -- see
    record_doi_submission_pending_and_close() below, which sets it later
    in the same statement that closes the run."""
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(
                '''
                INSERT INTO "ImportRun"
                    ("TenantID", "InitiatedByUserID", "ImportType", "Status", "StartedAt",
                     "ConfigurationSnapshot")
                VALUES (%s, %s, %s, 'RUNNING', NOW(), %s)
                RETURNING "ImportRunID"
                ''',
                (tenant_id, initiated_by_user_id, import_type,
                 Json(config_snapshot) if config_snapshot is not None else None),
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
                    source_record_id, field_values, source_provider, provider_by_field=None):
    """Writes one CREATED PaperImportRecord + one PaperFieldProvenance row
    per non-None field, and closes the ImportRun as COMPLETED -- all using
    the CALLER's own cursor/transaction, so it commits atomically together
    with the ResearchPaper write that just succeeded. `provider_by_field`:
    see record_outcome_psycopg2()."""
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
            (paper_id, import_run_id, record_id, field_name,
             (provider_by_field or {}).get(field_name, source_provider), str(value)),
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


# =============================================================================
# DOI Submission additions (Phase 3.2, Slice 4) -- for
# paper_submission_service.py/paper_submission_views.py. Still Django-side
# (CALLER's own cursor/transaction.atomic(), same as record_success() above)
# -- these are NOT independent-connection helpers like
# record_failure_independently(), because a DOI Submission's provenance
# writes always happen inside a transaction that is either committing for
# real (approval succeeded) or about to roll back everything including the
# PaperSubmission row itself (approval failed) -- there is no "must survive
# the caller's own rollback" case here the way there is for a FAILED/
# DUPLICATE_CANDIDATE outcome on the other paths.
# =============================================================================

def record_submission_validation_failure(import_run_id, error_code):
    """Closes an ImportRun as FAILED with a raw error CODE (e.g.
    'duplicate_active_submission') as ErrorSummary -- used when a DOI
    Submission's own validation (SubmissionError) rejects it before any
    PaperImportRecord-worthy outcome exists (no DOI/paper identity to
    attach one to). Writes no PaperImportRecord, same reasoning as
    record_tenant_resolution_failure()."""
    _close_run_failed_no_record(import_run_id, error_code)


def record_doi_submission_pending_and_close(cur, import_run_id, tenant_id, researcher_id,
                                             source_record_id, config_snapshot):
    """Writes ONE PaperImportRecord (OperationType='PENDING_APPROVAL',
    Status='PENDING', PaperID=NULL) for a newly-created DOI Submission,
    then closes the ImportRun as COMPLETED and stores `config_snapshot`
    on it (e.g. {'submission_id': <id>}) -- all using the CALLER's own
    cursor/transaction, so it commits atomically together with the
    PaperSubmission insert that just succeeded. Unlike record_success(),
    no PaperFieldProvenance is written here -- nothing has been applied
    to a paper yet; approval is what does that later (see
    write_doi_submission_provenance() below)."""
    cur.execute(
        '''
        INSERT INTO "PaperImportRecord"
            ("ImportRunID", "TenantID", "ResearcherID", "PaperID", "SourceRecordID",
             "OperationType", "Status")
        VALUES (%s, %s, %s, NULL, %s, 'PENDING_APPROVAL', 'PENDING')
        ''',
        (import_run_id, tenant_id, researcher_id, source_record_id),
    )
    cur.execute(
        '''
        UPDATE "ImportRun"
        SET "Status" = 'COMPLETED', "CompletedAt" = NOW(),
            "TotalRecords" = 1, "SuccessfulRecords" = 1,
            "ConfigurationSnapshot" = %s
        WHERE "ImportRunID" = %s
        ''',
        (Json(config_snapshot), import_run_id),
    )


def find_doi_submission_import_run(cur, submission_id):
    """Finds the ImportRun created for a DOI Submission via
    ConfigurationSnapshot ->> 'submission_id' -- NEVER by DOI (the same
    DOI can legitimately have several submissions over time: submit,
    reject, resubmit -- each gets its OWN ImportRun). Returns None if no
    such ImportRun exists (a "legacy" submission that predates this
    wiring, or one that was never written for some other reason).

    Raises RuntimeError if MORE THAN ONE ImportRun matches -- that is a
    genuine data-integrity error (submission_id is unique per ImportRun
    by construction, set exactly once at submission time), never treated
    as "pick one and continue"."""
    cur.execute(
        '''
        SELECT "ImportRunID" FROM "ImportRun"
        WHERE "ImportType" = 'DOI_SUBMISSION'
        AND "ConfigurationSnapshot" ->> 'submission_id' = %s
        ''',
        (str(submission_id),),
    )
    rows = cur.fetchall()
    if len(rows) > 1:
        raise RuntimeError(
            f"Data error: {len(rows)} ImportRun rows found for DOI Submission "
            f"submission_id={submission_id} (expected at most 1): "
            f"{[r[0] for r in rows]}"
        )
    return rows[0][0] if rows else None


def find_pending_approval_record(cur, import_run_id):
    """Given a DOI Submission's ImportRun, finds its PENDING_APPROVAL/
    PENDING PaperImportRecord. Returns (RecordID, TenantID, ResearcherID)
    or None if absent -- shouldn't happen for a run returned by
    find_doi_submission_import_run() (exactly one is always written at
    submission time), but checked rather than assumed."""
    cur.execute(
        '''
        SELECT "RecordID", "TenantID", "ResearcherID" FROM "PaperImportRecord"
        WHERE "ImportRunID" = %s AND "OperationType" = 'PENDING_APPROVAL'
        ''',
        (import_run_id,),
    )
    return cur.fetchone()


def mark_pending_approval_resolved(cur, record_id, paper_id):
    """Transitions a PENDING_APPROVAL/PENDING PaperImportRecord to
    CREATED/RESOLVED with the newly-created PaperID, in ONE UPDATE
    statement -- chk_pir_pending_iff_approval ties OperationType and
    Status together, so both columns must change in the same statement,
    never as two separate UPDATEs that could leave an inconsistent
    intermediate row visible to the constraint."""
    cur.execute(
        '''
        UPDATE "PaperImportRecord"
        SET "OperationType" = 'CREATED', "Status" = 'RESOLVED', "PaperID" = %s
        WHERE "RecordID" = %s
        ''',
        (paper_id, record_id),
    )


def mark_pending_approval_rejected(cur, record_id):
    """Transitions a PENDING_APPROVAL/PENDING PaperImportRecord to
    REJECTED/RESOLVED, in ONE UPDATE statement (same
    chk_pir_pending_iff_approval reasoning as mark_pending_approval_resolved()
    above). ErrorDetails is a fixed marker, NOT a copy of the reviewer's
    free-text rejection reason -- that reason stays in
    PaperSubmissionReview only, per the explicit Phase 3.2 decision."""
    cur.execute(
        '''
        UPDATE "PaperImportRecord"
        SET "OperationType" = 'REJECTED', "Status" = 'RESOLVED',
            "ErrorDetails" = 'rejected_by_reviewer'
        WHERE "RecordID" = %s
        ''',
        (record_id,),
    )


def mark_pending_approval_claimed(cur, record_id, existing_paper_id):
    """Phase 3.3. Transitions a PENDING_APPROVAL/PENDING PaperImportRecord
    to SKIPPED/RESOLVED, in ONE UPDATE statement (same
    chk_pir_pending_iff_approval reasoning as mark_pending_approval_resolved()
    above). Used for a CLAIM approval, which never creates or changes a
    ResearchPaper field -- only an Authors linkage -- so PaperID is set to
    the EXISTING paper being claimed (not a newly-created one) and the
    caller writes NO PaperFieldProvenance rows at all (there is nothing to
    attribute: no field was applied, empty or otherwise)."""
    cur.execute(
        '''
        UPDATE "PaperImportRecord"
        SET "OperationType" = 'SKIPPED', "Status" = 'RESOLVED', "PaperID" = %s
        WHERE "RecordID" = %s
        ''',
        (existing_paper_id, record_id),
    )


def write_doi_submission_provenance(cur, import_run_id, record_id, paper_id,
                                     field_values_and_sources, fallback_source_provider=None):
    """Writes one PaperFieldProvenance row (Decision='APPLIED_EMPTY') per
    field in `field_values_and_sources` -- {field_name: (value, source)}
    -- using the CALLER's own cursor/transaction. A field whose value is
    None/empty is skipped (nothing was actually applied to it). A field
    WITH a value but no resolvable source (neither its own `source` nor
    `fallback_source_provider`) gets NO row either -- its name is
    returned instead of guessing a provider, per the explicit Phase 3.2
    decision. Returns the list of such field names."""
    missing_source_fields = []
    for field_name, (value, source) in field_values_and_sources.items():
        if value is None or value == '':
            continue
        resolved_source = source or fallback_source_provider
        if not resolved_source:
            missing_source_fields.append(field_name)
            continue
        cur.execute(
            '''
            INSERT INTO "PaperFieldProvenance"
                ("PaperID", "ImportRunID", "PaperImportRecordID", "FieldName",
                 "SourceProvider", "AppliedValue", "Decision")
            VALUES (%s, %s, %s, %s, %s, %s, 'APPLIED_EMPTY')
            ''',
            (paper_id, import_run_id, record_id, field_name, resolved_source, str(value)),
        )
    return missing_source_fields


def create_legacy_import_run_and_record(cur, tenant_id, researcher_id, paper_id,
                                         submission_id, source_record_id, operation_type='CREATED'):
    """For a submission approved with NO existing ImportRun found (one
    predating this wiring, or otherwise not found by
    find_doi_submission_import_run()). Creates a NEW ImportRun + a single
    RESOLVED PaperImportRecord retroactively documenting this approval,
    using the CALLER's own cursor/transaction -- the SAME atomic block as
    the paper creation (or, for a CLAIM, the Authors linkage) this
    approval just did.

    `operation_type` defaults to 'CREATED' (NEW-path approval, this
    function's original and only behavior through Phase 3.2) -- Phase
    3.3 adds 'SKIPPED' as a pure addition for a legacy CLAIM approval
    (no ResearchPaper was created, only an Authors row linked/appended).
    Every Phase 3.2/Slice 4 call site keeps passing nothing, so its
    behavior is byte-for-byte unchanged.

    Deliberately NOT independently committed like
    create_and_commit_import_run(): if the approval as a whole rolls back
    (e.g. a later guard fails), this retroactive record should roll back
    with it too, since nothing real happened. Returns
    (import_run_id, record_id)."""
    cur.execute(
        '''
        INSERT INTO "ImportRun"
            ("TenantID", "InitiatedByUserID", "ImportType", "Status", "StartedAt",
             "CompletedAt", "TotalRecords", "SuccessfulRecords", "ConfigurationSnapshot")
        VALUES (%s, %s, 'DOI_SUBMISSION', 'COMPLETED', NOW(), NOW(), 1, 1, %s)
        RETURNING "ImportRunID"
        ''',
        (tenant_id, researcher_id, Json({"submission_id": submission_id, "legacy": True})),
    )
    import_run_id = cur.fetchone()[0]
    cur.execute(
        '''
        INSERT INTO "PaperImportRecord"
            ("ImportRunID", "TenantID", "ResearcherID", "PaperID", "SourceRecordID",
             "OperationType", "Status")
        VALUES (%s, %s, %s, %s, %s, %s, 'RESOLVED')
        RETURNING "RecordID"
        ''',
        (import_run_id, tenant_id, researcher_id, paper_id, source_record_id, operation_type),
    )
    record_id = cur.fetchone()[0]
    return import_run_id, record_id


def recompute_import_run_counts(cur, import_run_id):
    """Recomputes an ImportRun's aggregate counts (TotalRecords/
    SuccessfulRecords/FailedRecords) from its PaperImportRecord rows,
    using the CALLER's own cursor/transaction. Does NOT touch Status/
    CompletedAt/ErrorSummary -- unlike close_import_run_with_aggregate_
    counts_psycopg2(), this is for refreshing counts on an ALREADY-closed
    run whose record changed after the fact (e.g. DOI Submission approval
    moving a record from PENDING_APPROVAL to CREATED)."""
    cur.execute(
        '''
        UPDATE "ImportRun" SET
            "TotalRecords" = (SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID" = %s),
            "SuccessfulRecords" = (SELECT COUNT(*) FROM "PaperImportRecord"
                                   WHERE "ImportRunID" = %s AND "OperationType" IN ('CREATED','UPDATED','SKIPPED')),
            "FailedRecords" = (SELECT COUNT(*) FROM "PaperImportRecord"
                               WHERE "ImportRunID" = %s AND "OperationType" = 'FAILED')
        WHERE "ImportRunID" = %s
        ''',
        (import_run_id, import_run_id, import_run_id, import_run_id),
    )


# =============================================================================
# psycopg2 variants (Phase 3.2, Slice 2) -- for standalone CLI scraper
# scripts (backend/scrapers/, backend/tools/, backend/*.py) that talk to
# psycopg2 directly via litrix_db.db(), per CLAUDE.md's "two write paths"
# doctrine: scrapers never depend on Django. These are fully independent
# implementations of the same contracts as the Django-based functions
# above -- they do not call, import from, or alter the behavior of any
# function above. Verified (Phase 3.2, Slice 2) that this module's
# existing `from django.db import transaction, connection` import is safe
# to leave in place for a non-Django caller: `django.db.connection` is a
# lazy proxy that only raises ImproperlyConfigured when actually USED
# (e.g. `.cursor()`), not at import time -- confirmed by direct test,
# this phase -- so a psycopg2-only script importing this module never
# triggers Django settings/setup.
#
# `db_connect` below is a zero-arg callable returning a NEW psycopg2
# connection (callers pass litrix_db.db) -- each "independent" helper
# opens, uses, commits, and closes its OWN connection, so its durability
# never depends on whatever connection/transaction the caller's main work
# loop is using.
# =============================================================================

def resolve_tenant_for_user_psycopg2(cur, user_id):
    """psycopg2 counterpart to resolve_tenant_for_user() above -- same
    contract, takes a plain psycopg2 cursor instead of a Django one."""
    cur.execute('SELECT "TenantID" FROM "Users" WHERE "UserID" = %s', (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def create_and_commit_import_run_psycopg2(db_connect, tenant_id, initiated_by_user_id, import_type,
                                            config_snapshot=None):
    """Creates ImportRun(Status='RUNNING') and commits it on its own,
    independent connection, BEFORE the caller's own work begins. Returns
    the new ImportRunID.

    `config_snapshot` (Phase 3.2, Slice 3 addition) is an optional dict
    stored in ImportRun.ConfigurationSnapshot (JSONB) -- e.g. the script
    name, mode, and CLI args a batch run was invoked with. Defaults to
    None (column stays NULL), so Slice 2 callers that never pass it are
    completely unaffected."""
    conn = db_connect()
    try:
        cur = conn.cursor()
        # Phase 3.2, Slice 3 fix: bound how long this independent
        # connection will ever wait on a lock. Without this, a conflicting
        # in-flight write on another connection (e.g. the duplicate-
        # SourceRecordID self-deadlock this fix addresses) can block here
        # forever instead of raising.
        cur.execute("SET lock_timeout = '5s'")
        cur.execute(
            '''
            INSERT INTO "ImportRun"
                ("TenantID", "InitiatedByUserID", "ImportType", "Status", "StartedAt",
                 "ConfigurationSnapshot")
            VALUES (%s, %s, %s, 'RUNNING', NOW(), %s)
            RETURNING "ImportRunID"
            ''',
            (tenant_id, initiated_by_user_id, import_type,
             Json(config_snapshot) if config_snapshot is not None else None),
        )
        run_id = cur.fetchone()[0]
        conn.commit()
        return run_id
    finally:
        conn.close()


def _close_run_failed_no_record_psycopg2(db_connect, import_run_id, error_summary):
    """psycopg2 counterpart to _close_run_failed_no_record() above --
    same reasoning: no PaperImportRecord is written here (no valid
    TenantID in one caller's case, no paper-level outcome at all in the
    other), so TotalRecords/FailedRecords stay 0."""
    conn = db_connect()
    try:
        cur = conn.cursor()
        cur.execute("SET lock_timeout = '5s'")  # Phase 3.2, Slice 3 fix -- see module docstring
        cur.execute(
            '''
            UPDATE "ImportRun"
            SET "Status" = 'FAILED', "CompletedAt" = NOW(),
                "ErrorSummary" = %s, "TotalRecords" = 0, "FailedRecords" = 0
            WHERE "ImportRunID" = %s
            ''',
            (error_summary, import_run_id),
        )
        conn.commit()
    finally:
        conn.close()


def record_tenant_resolution_failure_psycopg2(db_connect, import_run_id, user_id, reason):
    """psycopg2 counterpart to record_tenant_resolution_failure()."""
    _close_run_failed_no_record_psycopg2(db_connect, import_run_id, f"UserID {user_id}: {reason}")


def record_unexpected_failure_psycopg2(db_connect, import_run_id, exc):
    """psycopg2 counterpart to record_unexpected_failure(). The caller is
    responsible for re-raising `exc` afterward -- not swallowed here."""
    summary = f"{type(exc).__name__}: {exc}"[:500]
    _close_run_failed_no_record_psycopg2(db_connect, import_run_id, summary)


def record_failure_independently_psycopg2(db_connect, import_run_id, tenant_id, researcher_id,
                                            source_record_id, operation_type, error_details):
    """psycopg2 counterpart to record_failure_independently() -- writes a
    FAILED or DUPLICATE_CANDIDATE PaperImportRecord on its own,
    independent connection/commit, exactly as the "commit-on-failure"
    decision for scholar.py requires: called right after
    ROLLBACK TO SAVEPOINT, it survives regardless of the main loop's own
    connection/transaction state."""
    assert operation_type in ('FAILED', 'DUPLICATE_CANDIDATE'), operation_type
    conn = db_connect()
    try:
        cur = conn.cursor()
        # Phase 3.2, Slice 3 fix: this is the exact connection that used to
        # hang forever on a duplicate SourceRecordID within one run -- its
        # INSERT would wait indefinitely for the main connection's still-
        # uncommitted row with the same (ImportRunID, SourceRecordID) key
        # to resolve, while the main connection's only thread was the one
        # blocked on THIS call. In-run dedup (the caller's
        # seen_source_record_ids) now prevents that specific case from
        # ever reaching here at all; this bounded timeout is the safety
        # net for any other way two connections could conflict on the
        # same key. The caller wraps this call in its own try/except and
        # continues on failure -- never lets recording a failure become a
        # second failure that takes down the whole run.
        cur.execute("SET lock_timeout = '5s'")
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
        conn.commit()
    finally:
        conn.close()


def record_outcome_psycopg2(cur, import_run_id, tenant_id, researcher_id, paper_id,
                             source_record_id, operation_type, field_values, source_provider,
                             provider_by_field=None):
    """Writes one PaperImportRecord (CREATED/UPDATED/SKIPPED) + one
    PaperFieldProvenance row per non-None item in field_values, using the
    CALLER's own cursor/connection -- commits together with whatever else
    the caller's main loop is doing (e.g. scholar.py's existing periodic
    every-50-articles commit). Unlike record_success() above, this does
    NOT close the ImportRun -- a scraper run spans many articles; closure
    happens once, at the very end of the whole run, via
    close_import_run_with_aggregate_counts_psycopg2().

    `provider_by_field` (Phase 3.2, Slice 6 addition -- PURE addition,
    optional, defaults to None) is an optional {field_name: provider}
    dict for a caller whose fields come from DIFFERENT sources within
    ONE paper -- manual.py's own case: Title always from its hardcoded
    config ('Manual'), but PubYear/DOI/JournalID each independently
    'OpenAlex' or 'Manual' depending on whether that specific field's
    value came from an OpenAlex match or fell back to the config. A
    field name not present in `provider_by_field` (or the dict itself
    being None, i.e. omitted entirely) falls back to the single,
    uniform `source_provider` -- so every existing Slice 2/3/5 call site
    (which never passes this) behaves identically to before."""
    assert operation_type in ('CREATED', 'UPDATED', 'SKIPPED'), operation_type
    cur.execute(
        '''
        INSERT INTO "PaperImportRecord"
            ("ImportRunID", "TenantID", "ResearcherID", "PaperID", "SourceRecordID", "OperationType")
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING "RecordID"
        ''',
        (import_run_id, tenant_id, researcher_id, paper_id, source_record_id, operation_type),
    )
    record_id = cur.fetchone()[0]

    # One statement for all fields: an import page can write 1,000 papers at once.
    rows = [(paper_id, import_run_id, record_id, field_name,
             (provider_by_field or {}).get(field_name, source_provider), str(value))
            for field_name, value in field_values.items() if value is not None]
    if rows:
        cur.execute(
            '''
            INSERT INTO "PaperFieldProvenance"
                ("PaperID", "ImportRunID", "PaperImportRecordID", "FieldName",
                 "SourceProvider", "AppliedValue", "Decision")
            VALUES ''' + ', '.join(["(%s, %s, %s, %s, %s, %s, 'APPLIED_EMPTY')"] * len(rows)),
            [value for row in rows for value in row],
        )


def close_import_run_with_aggregate_counts_psycopg2(db_connect, import_run_id, status, error_summary=None,
                                                      had_run_level_errors=False):
    """Closes a scraper-style ImportRun. Counts are computed via an
    aggregate query over PaperImportRecord -- never incremented manually
    during the run, per the explicit Phase 3.2 Slice 2 decision. Used for
    BOTH the normal end-of-run close AND an outer-level crash close (any
    exception, including KeyboardInterrupt) -- a crash must still report
    whatever was actually committed before it happened, never a forced
    0/0 (that is what _close_run_failed_no_record_psycopg2 is for
    instead -- the genuinely-nothing-was-attempted case).

    If `status='COMPLETED'` but the aggregate FailedRecords count is > 0,
    this downgrades the final status to 'PARTIALLY_COMPLETED' -- a run
    that actually had failures is never reported as a clean COMPLETED,
    whether this is the normal end-of-run call or a crash close.

    `had_run_level_errors` (Phase 3.2, Slice 3 addition) does the same
    COMPLETED -> PARTIALLY_COMPLETED downgrade for a run-level condition
    that never produced a FAILED PaperImportRecord at all -- e.g. a
    researcher skipped for a NULL TenantID, or the SerpAPI budget running
    out mid-batch. Defaults to False, so Slice 2 callers (which never
    pass it) behave identically to before."""
    conn = db_connect()
    try:
        cur = conn.cursor()
        cur.execute("SET lock_timeout = '5s'")  # Phase 3.2, Slice 3 fix -- see module docstring
        cur.execute(
            'SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID" = %s AND "OperationType" = \'FAILED\'',
            (import_run_id,),
        )
        failed_count = cur.fetchone()[0]
        if status == 'COMPLETED' and (failed_count > 0 or had_run_level_errors):
            status = 'PARTIALLY_COMPLETED'
        cur.execute(
            '''
            UPDATE "ImportRun" SET
                "Status" = %s, "CompletedAt" = NOW(),
                "ErrorSummary" = COALESCE(%s, "ErrorSummary"),
                "TotalRecords" = (SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID" = %s),
                "SuccessfulRecords" = (SELECT COUNT(*) FROM "PaperImportRecord"
                                       WHERE "ImportRunID" = %s AND "OperationType" IN ('CREATED','UPDATED','SKIPPED')),
                "FailedRecords" = (SELECT COUNT(*) FROM "PaperImportRecord"
                                   WHERE "ImportRunID" = %s AND "OperationType" = 'FAILED')
            WHERE "ImportRunID" = %s
            ''',
            (status, error_summary, import_run_id, import_run_id, import_run_id, import_run_id),
        )
        conn.commit()
    finally:
        conn.close()
