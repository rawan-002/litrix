"""
Render worker entry point for the DOI-metadata job queue
(PaperMetadataJob). See this phase's implementation report, section 7,
for the full Render deployment recommendation this command is designed
to run under.

Usage:
    python manage.py process_paper_metadata_jobs
        One claim-and-process cycle (claims at most one job), then exits.
        Useful for a cron-style invocation if a Background Worker service
        is not available on the current Render plan.

    python manage.py process_paper_metadata_jobs --loop
        Runs continuously: claims and processes jobs as they become due,
        sleeping --poll-interval seconds between empty claim attempts,
        until SIGTERM/SIGINT (Render's own graceful-stop signal on
        deploy/restart). This is the Background Worker service's actual
        entry point.

Concurrency: safe to run more than one instance of this command at once
(including two Background Worker replicas, or this command plus a
one-shot cron invocation overlapping) -- paper_metadata_job_queue.
claim_next_job() uses FOR UPDATE SKIP LOCKED, so two workers never claim
the same row.

The actual CrossRef/OpenAlex HTTP call (paper_metadata_by_doi()) always
happens strictly BETWEEN two short transactions -- the claim and the
completion -- never inside either. No database transaction is ever held
open while waiting on an external provider.
"""
import logging
import os
import signal
import time

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from analytics import paper_metadata_job_queue as queue
from analytics.lookups.core import paper_metadata_by_doi

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Claim and process PaperMetadataJob rows (Render worker entry point)."

    def add_arguments(self, parser):
        parser.add_argument(
            '--loop', action='store_true',
            help='Run continuously until SIGTERM/SIGINT instead of exiting after one cycle.',
        )
        parser.add_argument(
            '--poll-interval', type=float, default=5.0,
            help='Seconds to sleep between empty claim attempts in --loop mode (default 5).',
        )
        parser.add_argument(
            '--stale-recovery-interval', type=float, default=60.0,
            help='Seconds between stale-RUNNING-job recovery sweeps in --loop mode (default 60).',
        )

    def handle(self, *args, **opts):
        self._stop = False
        # SIGTERM is exactly what Render sends on a deploy/restart/scale-
        # down before killing the process -- handling it lets an in-flight
        # job finish its current claim/process/complete cycle rather than
        # being killed mid-way (which recover_stale_jobs() would later
        # clean up anyway, but a graceful stop avoids relying on that).
        signal.signal(signal.SIGTERM, self._request_stop)
        signal.signal(signal.SIGINT, self._request_stop)

        worker_id = f"pid-{os.getpid()}"
        last_recovery = 0.0

        while True:
            now = time.monotonic()
            if now - last_recovery >= opts['stale_recovery_interval']:
                self._recover_stale()
                last_recovery = now

            processed = self._claim_and_process_one(worker_id)

            if self._stop:
                self.stdout.write(self.style.WARNING(
                    '[worker] stop requested -- shutting down gracefully.'
                ))
                break
            if not opts['loop']:
                break
            if not processed:
                time.sleep(opts['poll_interval'])

    def _request_stop(self, signum, frame):
        self._stop = True

    def _recover_stale(self):
        with transaction.atomic():
            with connection.cursor() as cur:
                n = queue.recover_stale_jobs(cur)
        if n:
            self.stdout.write(f'[worker] recovered {n} stale RUNNING job(s).')

    def _claim_and_process_one(self, worker_id: str) -> bool:
        # Step 1: claim. Short transaction only.
        with transaction.atomic():
            with connection.cursor() as cur:
                job = queue.claim_next_job(cur, worker_id)
        if job is None:
            return False

        # Step 2: the actual provider HTTP call. Deliberately OUTSIDE any
        # open transaction -- this is the whole point of this phase.
        error_code = None
        error_message = None
        retry_after = None
        result = None
        try:
            result = paper_metadata_by_doi(job.doi)
        except Exception as exc:
            # Never let the real exception text reach the stored
            # ErrorMessage (which the GET endpoint exposes to the
            # client) -- log the full exception server-side only.
            logger.exception('paper_metadata_by_doi raised for JobID %s', job.job_id)
            error_code = 'LOOKUP_EXCEPTION'
            error_message = 'Metadata provider lookup raised an unexpected error'
            # A ProviderTransientError from a 429 may carry the
            # provider's own Retry-After hint -- honor it instead of the
            # generic backoff when present (see complete_job_failure()'s
            # own `retry_after_seconds` docstring). Any other exception
            # simply has no such attribute, so this stays None for it.
            retry_after = getattr(exc, 'retry_after', None)

        # Step 3: record the outcome. Short transaction only.
        with transaction.atomic():
            with connection.cursor() as cur:
                if error_code:
                    queue.complete_job_failure(
                        cur, job.job_id, job.attempts, job.max_attempts,
                        error_code, error_message, retry_after_seconds=retry_after,
                    )
                elif result is None:
                    # Phase 3.3 correction: a clean "no provider has
                    # anything for this DOI" is NEVER retried, regardless
                    # of attempts remaining -- unlike a transient failure
                    # (paper_metadata_by_doi() raising, caught above as
                    # LOOKUP_EXCEPTION, which keeps the existing
                    # retry-with-backoff semantics).
                    queue.complete_job_failure(
                        cur, job.job_id, job.attempts, job.max_attempts,
                        'NOT_FOUND', 'No metadata found for this DOI from any provider',
                        retryable=False,
                    )
                else:
                    queue.complete_job_success(
                        cur, job.job_id, result, result.get('source', 'unknown'),
                    )

        self.stdout.write(self.style.SUCCESS(
            f'[worker] processed JobID {job.job_id} ({job.doi})'
        ))
        return True
