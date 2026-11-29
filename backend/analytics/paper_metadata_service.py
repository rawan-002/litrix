"""
Tenant-scoped service layer for the DOI metadata job API. Mirrors
manual_paper_service.py's/duplicate_merge_service.py's shape: every
function takes the ALREADY-AUTHENTICATED tenant_id/user explicitly from
the caller (the view, which reads it from request.user -- never from
request data), and delegates all real queue logic to the plain-Python,
Django-free paper_metadata_job_queue module.

Phase 3.3 adds `process_job_inline()` and `recover_stale_jobs_for_tenant()`
below -- the first Django-facing (transaction.atomic()/connection.cursor())
code in this file, and the first place it calls an external HTTP provider
(lookups.core.paper_metadata_by_doi()) at all. Both are the request-path
counterparts to process_paper_metadata_jobs.py's own worker-loop logic;
see process_job_inline()'s own docstring for why this file, not
paper_metadata_job_queue.py (which must stay Django-free and network-free
by its own module docstring), is where they live.
"""
import logging

from django.db import connection, transaction

from doi_pipeline.normalize import normalize_doi

from . import paper_metadata_job_queue as queue
from .lookups.core import paper_metadata_by_doi

logger = logging.getLogger(__name__)

# Phase 3.3: the inline (request-path) provider-call timeout, deliberately
# much tighter than lookups.core.REQUEST_TIMEOUT (25s, the worker's own
# default) -- this runs synchronously inside an HTTP request/response
# cycle, so it must leave comfortable headroom under the web server's own
# request timeout. Worst case is TWO sequential calls (CrossRef, then
# OpenAlex only if something is still missing) -- see
# paper_metadata_by_doi()'s own docstring -- so the worst-case total wait
# this can impose is 2 * INLINE_TIMEOUT_SECONDS = 14s, plus a small, fixed
# amount of DB/Django overhead for the two short transactions around it
# (single-digit milliseconds against litrix_mt_test; a few tens of ms is
# a safe real-world bound even against Neon). See this phase's
# implementation report for the resulting gunicorn --timeout recommendation.
INLINE_TIMEOUT_SECONDS = 7


def recover_stale_jobs_for_tenant(cur, tenant_id: int) -> int:
    """Thin wrapper over queue.recover_stale_jobs(), scoped to one
    tenant -- called at the top of BOTH create_job() and get_job() (the
    views, not this module's own request_metadata_job()/get_job()) so a
    job stuck RUNNING by a crashed inline attempt (or a dead worker) in
    THIS tenant is recovered before that same tenant's very next request,
    rather than waiting for the worker's own periodic sweep (which may
    not even be running -- see this phase's report, section A.7, on the
    worker being an optional, not-yet-deployed Background Worker
    service). Caller must already be inside a short transaction.atomic()."""
    return queue.recover_stale_jobs(cur, tenant_id=tenant_id)


def process_job_inline(job_id: int, tenant_id: int) -> bool:
    """Synchronously claims and processes ONE QUEUED, due job by its
    exact JobID, scoped to tenant_id -- the request-path counterpart to
    process_paper_metadata_jobs.py's own worker-loop body
    (_claim_and_process_one()), same three-step shape and the SAME
    retry/backoff semantics (queue.complete_job_failure()'s own
    attempts-remain-vs-exhausted branching for a TRANSIENT failure --
    LOOKUP_EXCEPTION, i.e. paper_metadata_by_doi() itself raised, most
    commonly lookups.core.ProviderTransientError -- unchanged). A clean
    NOT_FOUND (every provider responded, none had anything for this DOI)
    is, as of this same phase's correction, NEVER retried -- see
    complete_job_failure()'s own `retryable` param:

        1. Claim: queue.claim_job_by_id(), inside its own short
           transaction.atomic() -- NEVER queue.claim_next_job(), which
           would claim WHATEVER due job sorts first across the whole
           table, not necessarily this one (Phase 3.3 correction: the
           request path must claim exactly the job the request names).
        2. Call the provider: paper_metadata_by_doi(job.doi,
           timeout=INLINE_TIMEOUT_SECONDS), deliberately OUTSIDE any open
           transaction or lock -- this is the one potentially-slow step,
           and the whole reason this function exists split into three
           parts rather than one.
        3. Complete: queue.complete_job_success()/complete_job_failure(),
           inside its own, SEPARATE short transaction.atomic().

    Why this lives here, in the Django-facing service layer, and not in
    paper_metadata_job_queue.py: that module's own docstring requires it
    stay free of both Django imports AND any network call ("NOTHING in
    this module ever makes an external HTTP request") specifically so it
    stays unit-testable with a mocked cursor and zero django.setup() --
    this function needs both transaction.atomic()/connection.cursor() AND
    the real provider call, so it belongs with the rest of this file's
    Django-facing orchestration instead.

    Returns True if a claim+process cycle actually ran to completion
    (regardless of whether the outcome was SUCCEEDED or FAILED/requeued)
    -- False if there was nothing to claim at all (not QUEUED, not yet
    due, wrong tenant, or the JobID doesn't exist). The caller
    (paper_metadata_views.create_job()/get_job()) uses this return value
    ONLY to decide whether to re-read the job's fresh state afterward --
    never to infer success, which the re-read Job's own .status already
    carries. Fully synchronous -- no threads, no background task, no
    polling: by the time this returns, the job is in its final state for
    this attempt (SUCCEEDED, FAILED, or QUEUED-with-backoff for the next
    attempt)."""
    with transaction.atomic():
        with connection.cursor() as cur:
            job = queue.claim_job_by_id(cur, job_id, tenant_id)
    if job is None:
        return False

    error_code = None
    error_message = None
    retry_after = None
    result = None
    try:
        result = paper_metadata_by_doi(job.doi, timeout=INLINE_TIMEOUT_SECONDS)
    except Exception as exc:
        # Never let the real exception text reach the stored ErrorMessage
        # (which the GET endpoint exposes to the client) -- log the full
        # exception server-side only. Same posture as
        # process_paper_metadata_jobs.py's own catch-all.
        logger.exception('paper_metadata_by_doi raised for JobID %s (inline)', job.job_id)
        error_code = 'LOOKUP_EXCEPTION'
        error_message = 'Metadata provider lookup raised an unexpected error'
        # Phase 3.3 follow-up: honor a 429's own Retry-After hint instead
        # of the generic backoff when present -- see
        # lookups.core.ProviderTransientError.retry_after /
        # complete_job_failure()'s own `retry_after_seconds` docstring.
        retry_after = getattr(exc, 'retry_after', None)

    with transaction.atomic():
        with connection.cursor() as cur:
            if error_code:
                queue.complete_job_failure(
                    cur, job.job_id, job.attempts, job.max_attempts,
                    error_code, error_message, retry_after_seconds=retry_after,
                )
            elif result is None:
                # Phase 3.3 correction: a clean "no provider has anything
                # for this DOI" is NEVER retried, regardless of attempts
                # remaining -- same reasoning, and the identical fix, as
                # process_paper_metadata_jobs.py's own worker-loop body.
                queue.complete_job_failure(
                    cur, job.job_id, job.attempts, job.max_attempts,
                    'NOT_FOUND', 'No metadata found for this DOI from any provider',
                    retryable=False,
                )
            else:
                queue.complete_job_success(
                    cur, job.job_id, result, result.get('source', 'unknown'),
                )
    return True


class InvalidDoi(Exception):
    """Raised when the client-supplied DOI doesn't normalize to a real
    DOI shape. normalize_doi() never guesses or repairs a malformed DOI
    -- this exception is the service layer's way of surfacing that as a
    clean 400, never a job created for an unusable value."""
    def __init__(self, raw_doi):
        self.raw_doi = raw_doi
        super().__init__(f"could not normalize DOI: {raw_doi!r}")


def request_metadata_job(cur, user, raw_doi: str):
    """Normalizes `raw_doi`, then creates a new QUEUED job or returns an
    existing active/recent one for this tenant+DOI (see
    paper_metadata_job_queue.enqueue_job()'s re-request policy). Returns
    (Job, created: bool). Raises InvalidDoi if raw_doi doesn't normalize."""
    normalized = normalize_doi(raw_doi)
    if not normalized:
        raise InvalidDoi(raw_doi)
    return queue.enqueue_job(cur, user.tenant_id, user.user_id, normalized)


def get_job(cur, tenant_id: int, job_id: int):
    """Tenant-scoped read -- see paper_metadata_job_queue.get_job_for_tenant()."""
    return queue.get_job_for_tenant(cur, tenant_id, job_id)
