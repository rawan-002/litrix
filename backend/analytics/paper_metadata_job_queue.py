"""
Plain-Python core for the DOI metadata job queue (PaperMetadataJob).

No Django import anywhere in this file -- mirrors backend/tools/
dedup_papers.py's/merge_executor.py's own convention of keeping the real
logic testable with a mocked psycopg2-style cursor and zero Django
dependency (confirmed: neither of those files' own test files calls
django.setup() either). The Django-facing layer
(paper_metadata_service.py, the two API views, and the
process_paper_metadata_jobs management command) are thin wrappers around
the functions here -- the one existing precedent for a DB-backed job
queue in this project, send_due_notifications.py, embeds its claim logic
directly inside the management command; this module deliberately
extracts that logic instead, specifically so it can be unit-tested
without any Django import at all.

Every function here takes an already-open DB cursor (`cur`) and performs
no commit/rollback of its own -- the caller is responsible for wrapping
each call in its own short transaction. Critically: NOTHING in this
module ever makes an external HTTP request -- claiming, completing, and
failing a job are all pure, short database operations. The actual
CrossRef/OpenAlex call happens in the worker, strictly between a claim
transaction and a completion transaction, never inside either (Phase 2's
explicit "never hold a transaction open while waiting for an external
HTTP request" requirement).
"""
import json
from dataclasses import dataclass
from typing import Optional

from json_utils import as_json

STATUS_QUEUED = "QUEUED"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
ALL_STATUSES = {STATUS_QUEUED, STATUS_RUNNING, STATUS_SUCCEEDED, STATUS_FAILED}

DEFAULT_MAX_ATTEMPTS = 5

# A single provider call's own timeout (lookups/core.py's REQUEST_TIMEOUT)
# is 25s; a genuinely-alive worker should never hold RUNNING anywhere
# near this long, so 300s (5 min) is a conservative stale-job threshold,
# not a tight one.
STALE_RUNNING_AFTER_SECONDS = 300

# Re-request policy: a SUCCEEDED job under this age is handed back as-is
# instead of re-querying the provider for an identical, very recent
# request. Older SUCCEEDED jobs, and any FAILED job regardless of age,
# always allow a brand-new job to be created.
SUCCEEDED_REUSE_WINDOW_SECONDS = 3600

JOB_COLUMNS = [
    "JobID", "TenantID", "RequestedByUserID", "Doi", "Status", "Attempts",
    "MaxAttempts", "NextRetryAt", "LockedAt", "LockedBy", "StartedAt",
    "CompletedAt", "ErrorCode", "ErrorMessage", "ResultPayload",
    "ProviderUsed", "CreatedAt",
]
_JOB_COLS_SQL = ', '.join(f'"{c}"' for c in JOB_COLUMNS)


@dataclass(frozen=True)
class Job:
    job_id: int
    tenant_id: int
    requested_by_user_id: int
    doi: str
    status: str
    attempts: int
    max_attempts: int
    next_retry_at: object
    locked_at: object
    locked_by: Optional[str]
    started_at: object
    completed_at: object
    error_code: Optional[str]
    error_message: Optional[str]
    result_payload: Optional[dict]
    provider_used: Optional[str]
    created_at: object

    def to_dict(self) -> dict:
        return {
            "jobId": self.job_id,
            "doi": self.doi,
            "status": self.status,
            "attempts": self.attempts,
            "maxAttempts": self.max_attempts,
            "errorCode": self.error_code,
            "errorMessage": self.error_message,
            "result": self.result_payload,
            "providerUsed": self.provider_used,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "startedAt": self.started_at.isoformat() if self.started_at else None,
            "completedAt": self.completed_at.isoformat() if self.completed_at else None,
        }


def _row_to_job(row) -> Optional[Job]:
    if row is None:
        return None
    vals = list(row)
    idx = JOB_COLUMNS.index("ResultPayload")
    # Django's raw cursor (unlike psycopg2.connect() directly) sometimes
    # hands back this jsonb column as a JSON-encoded str instead of an
    # already-parsed dict -- see json_utils.as_json(). Left unnormalized,
    # Job.to_dict()'s "result" field double-encodes in every API response
    # for a successful job (this was the real cause of a production "We
    # couldn't read this paper's title" report for a DOI whose provider
    # data was actually complete).
    vals[idx] = as_json(vals[idx])
    return Job(*vals)


def compute_backoff_seconds(attempts: int) -> int:
    """Bounded exponential backoff: 30s, 60s, 120s, 240s, ... capped at
    900s (15 min). `attempts` is the count INCLUDING the attempt that just
    failed (i.e. 1 after the first failure)."""
    base = 30 * (2 ** max(0, attempts - 1))
    return min(base, 900)


def enqueue_job(cur, tenant_id: int, user_id: int, normalized_doi: str):
    """Create a new QUEUED job, or return an existing active/recent one
    for this (tenant, doi) -- see module docstring's re-request policy.
    Returns (Job, created: bool). Caller must already be inside a short
    transaction.atomic(); `normalized_doi` must already be
    normalize_doi()'s output (see paper_metadata_service.py) -- this
    function performs no DOI validation of its own."""
    cur.execute(
        f'''SELECT {_JOB_COLS_SQL} FROM "PaperMetadataJob"
            WHERE "TenantID" = %s AND "Doi" = %s
              AND ("Status" IN ('QUEUED', 'RUNNING')
                   OR ("Status" = 'SUCCEEDED'
                       AND "CompletedAt" > NOW() - INTERVAL '1 second' * %s))
            ORDER BY "CreatedAt" DESC
            LIMIT 1''',
        (tenant_id, normalized_doi, SUCCEEDED_REUSE_WINDOW_SECONDS),
    )
    existing = _row_to_job(cur.fetchone())
    if existing:
        return existing, False

    cur.execute(
        f'''INSERT INTO "PaperMetadataJob"
                ("TenantID", "RequestedByUserID", "Doi", "Status", "MaxAttempts")
            VALUES (%s, %s, %s, '{STATUS_QUEUED}', %s)
            RETURNING {_JOB_COLS_SQL}''',
        (tenant_id, user_id, normalized_doi, DEFAULT_MAX_ATTEMPTS),
    )
    return _row_to_job(cur.fetchone()), True


INLINE_LOCKED_BY = "inline"


def claim_job_by_id(cur, job_id: int, tenant_id: int):
    """Atomically claims JobID `job_id`, scoped to `tenant_id`, if and
    only if it is currently QUEUED and due (NextRetryAt <= NOW()) -- the
    REQUEST-PATH counterpart to claim_next_job() above. claim_next_job()
    claims WHATEVER due job sorts first across the ENTIRE table, which is
    exactly right for the worker (it has no particular job in mind) but
    exactly wrong here: a request about JobID 7 must never end up
    claiming and processing a DIFFERENT due JobID 9, even one in the same
    tenant, let alone another tenant's. Scoped by TenantID in the WHERE
    clause (never post-filtered) for the same cross-tenant-isolation
    reason every other tenant-scoped query in this project uses.

    Returns the claimed Job, or None if the row doesn't exist, belongs to
    a different tenant, is not QUEUED, or is not yet due -- all four
    cases deliberately indistinguishable to the caller (Phase 3.3's
    process_job_inline() treats None as simply "nothing to do here",
    never as an error). Caller must already be inside a short
    transaction.atomic() -- this function never makes a network call
    itself. NEVER used by the worker (process_paper_metadata_jobs.py) --
    process_job_inline() is its only caller."""
    cur.execute(
        f'''UPDATE "PaperMetadataJob"
            SET "Status" = '{STATUS_RUNNING}', "LockedAt" = NOW(),
                "LockedBy" = %s, "StartedAt" = NOW(), "Attempts" = "Attempts" + 1
            WHERE "JobID" = %s AND "TenantID" = %s
              AND "Status" = '{STATUS_QUEUED}' AND "NextRetryAt" <= NOW()
            RETURNING {_JOB_COLS_SQL}''',
        (INLINE_LOCKED_BY, job_id, tenant_id),
    )
    return _row_to_job(cur.fetchone())


def claim_next_job(cur, worker_id: str):
    """Atomically claim one QUEUED, due (NextRetryAt <= NOW()) job --
    SELECT ... FOR UPDATE SKIP LOCKED inside a single UPDATE statement's
    own subquery, so two workers racing to claim never both succeed on
    the same row (the exact pattern send_due_notifications.py already
    uses for ScheduledNotification, here claiming exactly one row rather
    than a batch, since each job requires its own, individually-timed
    external call). Returns the claimed Job, or None if nothing is due.
    Caller must already be inside a short transaction.atomic() -- this
    function never makes a network call itself."""
    cur.execute(
        f'''UPDATE "PaperMetadataJob"
            SET "Status" = '{STATUS_RUNNING}', "LockedAt" = NOW(),
                "LockedBy" = %s, "StartedAt" = NOW(), "Attempts" = "Attempts" + 1
            WHERE "JobID" = (
                SELECT "JobID" FROM "PaperMetadataJob"
                WHERE "Status" = '{STATUS_QUEUED}' AND "NextRetryAt" <= NOW()
                ORDER BY "NextRetryAt" ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING {_JOB_COLS_SQL}''',
        (worker_id,),
    )
    return _row_to_job(cur.fetchone())


def recover_stale_jobs(cur, stale_after_seconds: int = STALE_RUNNING_AFTER_SECONDS,
                        tenant_id: Optional[int] = None) -> int:
    """Reset any RUNNING job whose LockedAt is older than
    `stale_after_seconds` back to QUEUED (if attempts remain) or straight
    to FAILED (if exhausted) -- recovers from a worker (or, as of Phase
    3.3, an inline request-path attempt) that crashed or was killed
    mid-job without ever reaching complete_job_success/complete_job_failure.
    Returns the number of rows recovered. Caller must already be inside a
    short transaction.atomic().

    `tenant_id` (Phase 3.3 addition, pure/optional -- defaults to None,
    its pre-existing global-sweep behavior, so the worker's own
    unscoped call is completely unchanged) additionally scopes the sweep
    to one tenant -- paper_metadata_service.recover_stale_jobs_for_tenant()
    calls this with it set, from the request path, so a stale job never
    blocks that SAME tenant's next request for the same DOI without
    needing to wait for the worker's own periodic sweep. Deliberately
    NOT a separate, duplicated SQL statement -- the extra WHERE clause is
    appended only when `tenant_id` is given."""
    tenant_clause = ' AND "TenantID" = %s' if tenant_id is not None else ''
    params = (stale_after_seconds,) if tenant_id is None else (stale_after_seconds, tenant_id)
    cur.execute(
        f'''UPDATE "PaperMetadataJob"
            SET "Status" = CASE WHEN "Attempts" >= "MaxAttempts"
                                 THEN '{STATUS_FAILED}' ELSE '{STATUS_QUEUED}' END,
                "ErrorCode" = CASE WHEN "Attempts" >= "MaxAttempts"
                                   THEN 'STALE_WORKER' ELSE "ErrorCode" END,
                "ErrorMessage" = CASE WHEN "Attempts" >= "MaxAttempts"
                                      THEN 'Worker became unresponsive and attempts were exhausted'
                                      ELSE "ErrorMessage" END,
                "CompletedAt" = CASE WHEN "Attempts" >= "MaxAttempts" THEN NOW() ELSE NULL END,
                "NextRetryAt" = NOW(),
                "LockedAt" = NULL, "LockedBy" = NULL
            WHERE "Status" = '{STATUS_RUNNING}'
              AND "LockedAt" < NOW() - INTERVAL '1 second' * %s{tenant_clause}''',
        params,
    )
    return cur.rowcount


def complete_job_success(cur, job_id: int, result_payload: dict, provider_used: str) -> bool:
    """Marks a RUNNING job SUCCEEDED. Returns False (no-op) if the job was
    not actually RUNNING under this JobID -- defensive against a job
    that was concurrently recovered as stale between claim and
    completion. Caller must already be inside a short transaction.atomic()."""
    cur.execute(
        f'''UPDATE "PaperMetadataJob"
            SET "Status" = '{STATUS_SUCCEEDED}', "CompletedAt" = NOW(),
                "ResultPayload" = %s::jsonb, "ProviderUsed" = %s,
                "LockedAt" = NULL, "LockedBy" = NULL
            WHERE "JobID" = %s AND "Status" = '{STATUS_RUNNING}' ''',
        (json.dumps(result_payload), provider_used, job_id),
    )
    return cur.rowcount == 1


def complete_job_failure(cur, job_id: int, attempts: int, max_attempts: int,
                          error_code: str, error_message: str, retryable: bool = True,
                          retry_after_seconds: Optional[int] = None) -> bool:
    """Marks a RUNNING job FAILED (attempts exhausted, OR -- Phase 3.3
    addition -- `retryable=False`) or QUEUED again with a backed-off
    NextRetryAt (attempts remain AND `retryable` is left at its default).
    `error_message` is truncated to the column width -- callers must pass
    a safe, pre-sanitized message, never a raw exception string (see
    process_paper_metadata_jobs.py). Returns False if the job was not
    actually RUNNING under this JobID. Caller must already be inside a
    short transaction.atomic().

    `retryable` (Phase 3.3 addition, defaults True -- every pre-existing
    caller keeps today's exact attempts-remain-vs-exhausted behavior,
    completely unchanged) lets a caller mark an outcome as NEVER worth
    retrying, regardless of attempts remaining -- used for NOT_FOUND
    (no provider has any data for this DOI; a bounded-exponential-backoff
    retry would just ask the same providers the same question again, no
    different outcome expected) but deliberately NOT for LOOKUP_EXCEPTION
    or any transient failure (timeout, connection error, HTTP 429/5xx --
    see lookups.core.ProviderTransientError) -- those keep the existing
    attempts-remain-vs-exhausted branching exactly as before this phase.

    `retry_after_seconds` (Phase 3.3 follow-up addition, optional --
    ignored entirely when retryable is False or attempts are exhausted,
    and every pre-existing caller omits it, so compute_backoff_seconds()'s
    own bounded-exponential delay is unaffected by default) lets a caller
    honor a 429 response's own Retry-After hint instead of the generic
    backoff -- see lookups.core.ProviderTransientError.retry_after.
    Clamped to [1, 900] seconds -- the same upper bound
    compute_backoff_seconds() itself is capped at, and a floor of 1 so a
    provider's own `Retry-After: 0` (or _parse_retry_after_seconds()
    letting 0 through as "present and parseable") can never schedule an
    effectively-immediate re-claim. A value already in range is passed
    through unchanged -- this is a safety clamp, not a replacement for
    the provider's own hint."""
    safe_message = (error_message or "")[:500]
    if not retryable or attempts >= max_attempts:
        cur.execute(
            f'''UPDATE "PaperMetadataJob"
                SET "Status" = '{STATUS_FAILED}', "CompletedAt" = NOW(),
                    "ErrorCode" = %s, "ErrorMessage" = %s,
                    "LockedAt" = NULL, "LockedBy" = NULL
                WHERE "JobID" = %s AND "Status" = '{STATUS_RUNNING}' ''',
            (error_code, safe_message, job_id),
        )
    else:
        if retry_after_seconds is not None:
            delay = max(1, min(retry_after_seconds, 900))
        else:
            delay = compute_backoff_seconds(attempts)
        cur.execute(
            f'''UPDATE "PaperMetadataJob"
                SET "Status" = '{STATUS_QUEUED}',
                    "ErrorCode" = %s, "ErrorMessage" = %s,
                    "NextRetryAt" = NOW() + INTERVAL '1 second' * %s,
                    "LockedAt" = NULL, "LockedBy" = NULL
                WHERE "JobID" = %s AND "Status" = '{STATUS_RUNNING}' ''',
            (error_code, safe_message, delay, job_id),
        )
    return cur.rowcount == 1


def get_job_for_tenant(cur, tenant_id: int, job_id: int):
    """Tenant-scoped read by JobID. Returns None for a job that doesn't
    exist OR belongs to a different tenant -- these are deliberately
    indistinguishable to the caller, matching this project's established
    duplicate-merge/manual-paper-entry convention of never revealing
    cross-tenant existence."""
    cur.execute(
        f'''SELECT {_JOB_COLS_SQL} FROM "PaperMetadataJob"
            WHERE "JobID" = %s AND "TenantID" = %s''',
        (job_id, tenant_id),
    )
    return _row_to_job(cur.fetchone())
