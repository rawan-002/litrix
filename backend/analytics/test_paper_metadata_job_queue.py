"""
Pure-Python tests for paper_metadata_job_queue.py. NO Django import
anywhere in this file (confirmed by its own absence below) -- same
convention as backend/tools/test_merge_executor.py/test_dedup_papers.py,
which this module's own queue functions are themselves modeled on. A
small, purpose-built in-memory fake cursor simulates just the SQL shapes
this module actually issues; no real database connection is ever opened.

Run: cd backend && python analytics/test_paper_metadata_job_queue.py
"""
import datetime
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analytics import paper_metadata_job_queue as queue


class _FakeCursor:
    """In-memory simulation of exactly the SQL shapes
    paper_metadata_job_queue.py issues against "PaperMetadataJob". Not a
    real SQL engine -- dispatches on distinguishing substrings in the
    query text, in order from most to least specific."""

    def __init__(self, rows=None, next_id=1, now=None):
        self.rows = rows if rows is not None else {}   # job_id -> dict
        self._next_id = next_id
        self.now = now or datetime.datetime(2026, 1, 1, 12, 0, 0)
        self._result = []
        self.rowcount = 0
        self.executed = []

    def _row_tuple(self, r):
        return tuple(r.get(c) for c in queue.JOB_COLUMNS)

    def execute(self, sql, params=None):
        params = params or ()
        self.executed.append(sql)

        if 'INSERT INTO "PaperMetadataJob"' in sql:
            tenant_id, user_id, doi, max_attempts = params
            job_id = self._next_id
            self._next_id += 1
            row = {
                "JobID": job_id, "TenantID": tenant_id, "RequestedByUserID": user_id,
                "Doi": doi, "Status": queue.STATUS_QUEUED, "Attempts": 0,
                "MaxAttempts": max_attempts, "NextRetryAt": self.now,
                "LockedAt": None, "LockedBy": None, "StartedAt": None,
                "CompletedAt": None, "ErrorCode": None, "ErrorMessage": None,
                "ResultPayload": None, "ProviderUsed": None, "CreatedAt": self.now,
            }
            self.rows[job_id] = row
            self._result = [self._row_tuple(row)]
            self.rowcount = 1
            return

        if "FOR UPDATE SKIP LOCKED" in sql:
            (worker_id,) = params
            candidates = sorted(
                (r for r in self.rows.values()
                 if r["Status"] == queue.STATUS_QUEUED and r["NextRetryAt"] <= self.now),
                key=lambda r: r["NextRetryAt"],
            )
            if not candidates:
                self._result = []
                self.rowcount = 0
                return
            row = candidates[0]
            row["Status"] = queue.STATUS_RUNNING
            row["LockedAt"] = self.now
            row["LockedBy"] = worker_id
            row["StartedAt"] = self.now
            row["Attempts"] += 1
            self._result = [self._row_tuple(row)]
            self.rowcount = 1
            return

        # Phase 3.3: claim_job_by_id()'s UPDATE -- same "SET Status =
        # RUNNING" shape as the SKIP LOCKED claim above, but scoped to one
        # exact JobID+TenantID instead of "whatever sorts first" -- the
        # "FOR UPDATE SKIP LOCKED" branch above already returned if this
        # was actually that query, so reaching here means it is this one.
        if 'SET "Status" = \'RUNNING\'' in sql and '"TenantID" = %s' in sql:
            worker_id, job_id, tenant_id = params
            row = self.rows.get(job_id)
            if (row and row["TenantID"] == tenant_id
                    and row["Status"] == queue.STATUS_QUEUED and row["NextRetryAt"] <= self.now):
                row["Status"] = queue.STATUS_RUNNING
                row["LockedAt"] = self.now
                row["LockedBy"] = worker_id
                row["StartedAt"] = self.now
                row["Attempts"] += 1
                self._result = [self._row_tuple(row)]
                self.rowcount = 1
            else:
                self._result = []
                self.rowcount = 0
            return

        if 'SET "Status" = CASE WHEN "Attempts" >= "MaxAttempts"' in sql:
            if len(params) == 2:
                stale_after_seconds, tenant_id = params
            else:
                (stale_after_seconds,) = params
                tenant_id = None
            cutoff = self.now - datetime.timedelta(seconds=stale_after_seconds)
            recovered = 0
            for row in self.rows.values():
                if tenant_id is not None and row["TenantID"] != tenant_id:
                    continue
                if row["Status"] == queue.STATUS_RUNNING and row["LockedAt"] is not None \
                        and row["LockedAt"] < cutoff:
                    exhausted = row["Attempts"] >= row["MaxAttempts"]
                    row["Status"] = queue.STATUS_FAILED if exhausted else queue.STATUS_QUEUED
                    if exhausted:
                        row["ErrorCode"] = "STALE_WORKER"
                        row["ErrorMessage"] = "Worker became unresponsive and attempts were exhausted"
                        row["CompletedAt"] = self.now
                    row["NextRetryAt"] = self.now
                    row["LockedAt"] = None
                    row["LockedBy"] = None
                    recovered += 1
            self.rowcount = recovered
            return

        if '"ResultPayload" = %s::jsonb' in sql:
            result_payload, provider_used, job_id = params
            row = self.rows.get(job_id)
            if row and row["Status"] == queue.STATUS_RUNNING:
                row["Status"] = queue.STATUS_SUCCEEDED
                row["CompletedAt"] = self.now
                row["ResultPayload"] = json.loads(result_payload)
                row["ProviderUsed"] = provider_used
                row["LockedAt"] = None
                row["LockedBy"] = None
                self.rowcount = 1
            else:
                self.rowcount = 0
            return

        if '"ErrorCode" = %s, "ErrorMessage" = %s' in sql and len(params) == 3:
            error_code, error_message, job_id = params
            row = self.rows.get(job_id)
            if row and row["Status"] == queue.STATUS_RUNNING:
                row["Status"] = queue.STATUS_FAILED
                row["CompletedAt"] = self.now
                row["ErrorCode"] = error_code
                row["ErrorMessage"] = error_message[:500]
                row["LockedAt"] = None
                row["LockedBy"] = None
                self.rowcount = 1
            else:
                self.rowcount = 0
            return

        if '"ErrorCode" = %s, "ErrorMessage" = %s' in sql and len(params) == 4:
            error_code, error_message, delay, job_id = params
            row = self.rows.get(job_id)
            if row and row["Status"] == queue.STATUS_RUNNING:
                row["Status"] = queue.STATUS_QUEUED
                row["ErrorCode"] = error_code
                row["ErrorMessage"] = error_message[:500]
                row["NextRetryAt"] = self.now + datetime.timedelta(seconds=delay)
                row["LockedAt"] = None
                row["LockedBy"] = None
                self.rowcount = 1
            else:
                self.rowcount = 0
            return

        if '"JobID" = %s AND "TenantID" = %s' in sql:
            job_id, tenant_id = params
            row = self.rows.get(job_id)
            if row and row["TenantID"] == tenant_id:
                self._result = [self._row_tuple(row)]
            else:
                self._result = []
            return

        if '"TenantID" = %s AND "Doi" = %s' in sql:
            tenant_id, doi, reuse_window = params
            cutoff = self.now - datetime.timedelta(seconds=reuse_window)
            candidates = [
                r for r in self.rows.values()
                if r["TenantID"] == tenant_id and r["Doi"] == doi
                and (r["Status"] in (queue.STATUS_QUEUED, queue.STATUS_RUNNING)
                     or (r["Status"] == queue.STATUS_SUCCEEDED
                         and r["CompletedAt"] is not None and r["CompletedAt"] > cutoff))
            ]
            candidates.sort(key=lambda r: r["CreatedAt"], reverse=True)
            self._result = [self._row_tuple(candidates[0])] if candidates else []
            return

        raise AssertionError(f"_FakeCursor: unrecognized SQL:\n{sql}")

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)


class EnqueueTests(unittest.TestCase):
    def test_creates_new_job_when_none_exists(self):
        cur = _FakeCursor()
        job, created = queue.enqueue_job(cur, tenant_id=1, user_id=10, normalized_doi="10.1/abc")
        self.assertTrue(created)
        self.assertEqual(job.status, queue.STATUS_QUEUED)
        self.assertEqual(job.doi, "10.1/abc")
        self.assertEqual(job.tenant_id, 1)

    def test_reuses_existing_queued_job_same_tenant_and_doi(self):
        cur = _FakeCursor()
        first, created1 = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        second, created2 = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first.job_id, second.job_id)

    def test_does_not_reuse_across_tenants(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job, created = queue.enqueue_job(cur, 2, 20, "10.1/abc")
        self.assertTrue(created)
        self.assertEqual(job.tenant_id, 2)

    def test_reuses_recent_succeeded_job(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        queue.claim_next_job(cur, "w1")
        queue.complete_job_success(cur, job.job_id, {"paper_title": "X"}, "CrossRef")
        second, created = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        self.assertFalse(created)
        self.assertEqual(second.status, queue.STATUS_SUCCEEDED)

    def test_does_not_reuse_old_succeeded_job(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        queue.claim_next_job(cur, "w1")
        queue.complete_job_success(cur, job.job_id, {"paper_title": "X"}, "CrossRef")
        cur.now = now + datetime.timedelta(seconds=queue.SUCCEEDED_REUSE_WINDOW_SECONDS + 1)
        second, created = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        self.assertTrue(created)
        self.assertNotEqual(second.job_id, job.job_id)

    def test_does_not_reuse_failed_job(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "w1")
        queue.complete_job_failure(cur, job.job_id, attempts=queue.DEFAULT_MAX_ATTEMPTS,
                                    max_attempts=queue.DEFAULT_MAX_ATTEMPTS,
                                    error_code="NOT_FOUND", error_message="no hit")
        second, created = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        self.assertTrue(created)


class ClaimTests(unittest.TestCase):
    def test_claims_a_queued_due_job(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        self.assertIsNotNone(job)
        self.assertEqual(job.status, queue.STATUS_RUNNING)
        self.assertEqual(job.locked_by, "worker-1")
        self.assertEqual(job.attempts, 1)

    def test_returns_none_when_nothing_due(self):
        cur = _FakeCursor()
        job = queue.claim_next_job(cur, "worker-1")
        self.assertIsNone(job)

    def test_two_workers_never_claim_the_same_job(self):
        """Simulates two sequential claim attempts against the same
        underlying table state -- proves the SECOND claim cannot see the
        job the first already moved to RUNNING, which is exactly what a
        real FOR UPDATE SKIP LOCKED guarantees under genuine concurrency.
        A true two-connection concurrency test is NOT performed here --
        this is an single-process, sequential proof that the claim
        predicate (Status = 'QUEUED') correctly excludes an
        already-claimed row, not a proof of real lock contention."""
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        first = queue.claim_next_job(cur, "worker-1")
        second = queue.claim_next_job(cur, "worker-2")
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_claims_in_next_retry_at_order(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/a")
        queue.enqueue_job(cur, 1, 10, "10.1/b")
        cur.rows[1]["NextRetryAt"] = cur.now + datetime.timedelta(seconds=10)
        job = queue.claim_next_job(cur, "worker-1")
        self.assertEqual(job.doi, "10.1/b")

    def test_does_not_claim_a_job_not_yet_due(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        cur.rows[1]["NextRetryAt"] = cur.now + datetime.timedelta(seconds=30)
        job = queue.claim_next_job(cur, "worker-1")
        self.assertIsNone(job)


class ClaimByIdTests(unittest.TestCase):
    """Phase 3.3: claim_job_by_id() -- the request-path counterpart to
    claim_next_job() that claims exactly one named job, never whatever
    sorts first."""

    def test_claims_own_queued_due_job(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        claimed = queue.claim_job_by_id(cur, job.job_id, tenant_id=1)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.job_id, job.job_id)
        self.assertEqual(claimed.status, queue.STATUS_RUNNING)
        self.assertEqual(claimed.locked_by, queue.INLINE_LOCKED_BY)
        self.assertEqual(claimed.attempts, 1)

    def test_never_claims_another_tenants_job(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        claimed = queue.claim_job_by_id(cur, job.job_id, tenant_id=2)
        self.assertIsNone(claimed)
        # And the row itself must be untouched -- still QUEUED.
        self.assertEqual(cur.rows[job.job_id]["Status"], queue.STATUS_QUEUED)

    def test_never_claims_a_different_job_even_if_it_is_due(self):
        """The whole point of claiming BY ID: a request about job A must
        never accidentally claim a different due job B, even in the same
        tenant -- unlike claim_next_job(), which would happily claim
        whichever of the two sorts first."""
        cur = _FakeCursor()
        job_a, _ = queue.enqueue_job(cur, 1, 10, "10.1/a")
        job_b, _ = queue.enqueue_job(cur, 1, 10, "10.1/b")
        claimed = queue.claim_job_by_id(cur, job_a.job_id, tenant_id=1)
        self.assertEqual(claimed.job_id, job_a.job_id)
        self.assertEqual(cur.rows[job_b.job_id]["Status"], queue.STATUS_QUEUED)

    def test_does_not_claim_a_non_queued_job(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        queue.claim_next_job(cur, "worker-1")  # already RUNNING now
        claimed = queue.claim_job_by_id(cur, job.job_id, tenant_id=1)
        self.assertIsNone(claimed)

    def test_does_not_claim_a_job_not_yet_due(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        cur.rows[job.job_id]["NextRetryAt"] = cur.now + datetime.timedelta(seconds=30)
        claimed = queue.claim_job_by_id(cur, job.job_id, tenant_id=1)
        self.assertIsNone(claimed)

    def test_returns_none_for_nonexistent_job(self):
        cur = _FakeCursor()
        claimed = queue.claim_job_by_id(cur, 9999, tenant_id=1)
        self.assertIsNone(claimed)


class StaleRecoveryTests(unittest.TestCase):
    def test_recovers_stale_running_job_back_to_queued(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        queue.claim_next_job(cur, "worker-1")
        cur.now = now + datetime.timedelta(seconds=queue.STALE_RUNNING_AFTER_SECONDS + 1)
        n = queue.recover_stale_jobs(cur)
        self.assertEqual(n, 1)
        self.assertEqual(cur.rows[1]["Status"], queue.STATUS_QUEUED)
        self.assertIsNone(cur.rows[1]["LockedAt"])

    def test_recovers_exhausted_stale_job_to_failed_not_queued(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        cur.rows[1]["Attempts"] = cur.rows[1]["MaxAttempts"]
        queue.claim_next_job(cur, "worker-1")
        cur.now = now + datetime.timedelta(seconds=queue.STALE_RUNNING_AFTER_SECONDS + 1)
        queue.recover_stale_jobs(cur)
        self.assertEqual(cur.rows[1]["Status"], queue.STATUS_FAILED)
        self.assertEqual(cur.rows[1]["ErrorCode"], "STALE_WORKER")

    def test_does_not_touch_a_fresh_running_job(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        queue.claim_next_job(cur, "worker-1")
        n = queue.recover_stale_jobs(cur)
        self.assertEqual(n, 0)
        self.assertEqual(cur.rows[1]["Status"], queue.STATUS_RUNNING)

    def test_a_recovered_job_can_be_claimed_again(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        queue.claim_next_job(cur, "worker-1")
        cur.now = now + datetime.timedelta(seconds=queue.STALE_RUNNING_AFTER_SECONDS + 1)
        queue.recover_stale_jobs(cur)
        job = queue.claim_next_job(cur, "worker-2")
        self.assertIsNotNone(job)
        self.assertEqual(job.attempts, 2)

    def test_tenant_scoped_recovery_only_touches_that_tenant(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        job_a, _ = queue.enqueue_job(cur, 1, 10, "10.1/a")
        job_b, _ = queue.enqueue_job(cur, 2, 20, "10.1/b")
        # Two due jobs, two claims -- claims both RUNNING regardless of
        # which one each individual claim_next_job() call happened to
        # pick first.
        queue.claim_next_job(cur, "worker-1")
        queue.claim_next_job(cur, "worker-1")
        cur.now = now + datetime.timedelta(seconds=queue.STALE_RUNNING_AFTER_SECONDS + 1)
        n = queue.recover_stale_jobs(cur, tenant_id=1)
        self.assertEqual(n, 1)
        self.assertEqual(cur.rows[job_a.job_id]["Status"], queue.STATUS_QUEUED)
        self.assertEqual(cur.rows[job_b.job_id]["Status"], queue.STATUS_RUNNING)  # untouched

    def test_tenant_scoped_recovery_ignores_other_tenants_stale_job(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        job_b, _ = queue.enqueue_job(cur, 2, 20, "10.1/b")
        queue.claim_next_job(cur, "worker-1")
        cur.now = now + datetime.timedelta(seconds=queue.STALE_RUNNING_AFTER_SECONDS + 1)
        n = queue.recover_stale_jobs(cur, tenant_id=1)  # tenant 1 has nothing stale
        self.assertEqual(n, 0)
        self.assertEqual(cur.rows[job_b.job_id]["Status"], queue.STATUS_RUNNING)


class CompletionTests(unittest.TestCase):
    def test_success_marks_succeeded_with_payload(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        ok = queue.complete_job_success(cur, job.job_id, {"paper_title": "X"}, "CrossRef")
        self.assertTrue(ok)
        self.assertEqual(cur.rows[job.job_id]["Status"], queue.STATUS_SUCCEEDED)
        self.assertEqual(cur.rows[job.job_id]["ResultPayload"], {"paper_title": "X"})
        self.assertEqual(cur.rows[job.job_id]["ProviderUsed"], "CrossRef")

    def test_success_is_noop_if_job_not_running(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        ok = queue.complete_job_success(cur, 1, {"paper_title": "X"}, "CrossRef")
        self.assertFalse(ok)
        self.assertEqual(cur.rows[1]["Status"], queue.STATUS_QUEUED)

    def test_failure_requeues_with_backoff_when_attempts_remain(self):
        # Queue-layer test of the DEFAULT retryable=True shape itself --
        # this error_code string ("NOT_FOUND") is purely illustrative
        # here, not a claim about what the real call sites do with it;
        # see RetryableParamTests below for that distinction (Phase 3.3
        # review fix 2: the real NOT_FOUND call sites now always pass
        # retryable=False).
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        queue.complete_job_failure(cur, job.job_id, attempts=1, max_attempts=5,
                                    error_code="NOT_FOUND", error_message="no hit")
        row = cur.rows[job.job_id]
        self.assertEqual(row["Status"], queue.STATUS_QUEUED)
        self.assertEqual(row["ErrorCode"], "NOT_FOUND")
        self.assertEqual(row["NextRetryAt"], now + datetime.timedelta(seconds=30))

    def test_failure_marks_failed_when_attempts_exhausted(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        queue.complete_job_failure(cur, job.job_id, attempts=5, max_attempts=5,
                                    error_code="NOT_FOUND", error_message="no hit")
        row = cur.rows[job.job_id]
        self.assertEqual(row["Status"], queue.STATUS_FAILED)
        self.assertIsNotNone(row["CompletedAt"])


class RetryableParamTests(unittest.TestCase):
    """Phase 3.3 review fix 2: complete_job_failure()'s `retryable` param
    -- the real callers (the worker, process_job_inline()) pass
    retryable=False for NOT_FOUND specifically, and leave it at its
    default (True) for LOOKUP_EXCEPTION/any transient failure."""

    def test_retryable_false_marks_failed_even_with_attempts_remaining(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        self.assertEqual(job.attempts, 1)  # well under max_attempts=5
        queue.complete_job_failure(cur, job.job_id, attempts=job.attempts, max_attempts=job.max_attempts,
                                    error_code="NOT_FOUND", error_message="no hit anywhere",
                                    retryable=False)
        row = cur.rows[job.job_id]
        self.assertEqual(row["Status"], queue.STATUS_FAILED)
        self.assertIsNotNone(row["CompletedAt"])

    def test_retryable_true_default_is_unchanged(self):
        """Omitting `retryable` entirely behaves EXACTLY as it always
        has -- the pre-existing attempts-remain-vs-exhausted branching,
        with no new parameter in the way."""
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        queue.complete_job_failure(cur, job.job_id, attempts=1, max_attempts=5,
                                    error_code="LOOKUP_EXCEPTION", error_message="boom")
        row = cur.rows[job.job_id]
        self.assertEqual(row["Status"], queue.STATUS_QUEUED)
        self.assertEqual(row["NextRetryAt"], now + datetime.timedelta(seconds=30))

    def test_retry_after_within_range_passed_through_unchanged(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        queue.complete_job_failure(cur, job.job_id, attempts=1, max_attempts=5,
                                    error_code="LOOKUP_EXCEPTION", error_message="rate limited",
                                    retry_after_seconds=45)
        row = cur.rows[job.job_id]
        self.assertEqual(row["NextRetryAt"], now + datetime.timedelta(seconds=45))

    def test_retry_after_zero_clamped_up_to_one(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        queue.complete_job_failure(cur, job.job_id, attempts=1, max_attempts=5,
                                    error_code="LOOKUP_EXCEPTION", error_message="rate limited",
                                    retry_after_seconds=0)
        row = cur.rows[job.job_id]
        self.assertEqual(row["NextRetryAt"], now + datetime.timedelta(seconds=1))

    def test_retry_after_huge_value_clamped_down_to_900(self):
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        cur = _FakeCursor(now=now)
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        queue.complete_job_failure(cur, job.job_id, attempts=1, max_attempts=5,
                                    error_code="LOOKUP_EXCEPTION", error_message="rate limited",
                                    retry_after_seconds=999_999)
        row = cur.rows[job.job_id]
        self.assertEqual(row["NextRetryAt"], now + datetime.timedelta(seconds=900))

    def test_failure_truncates_long_error_message(self):
        cur = _FakeCursor()
        queue.enqueue_job(cur, 1, 10, "10.1/abc")
        job = queue.claim_next_job(cur, "worker-1")
        long_msg = "x" * 10_000
        queue.complete_job_failure(cur, job.job_id, attempts=5, max_attempts=5,
                                    error_code="LOOKUP_EXCEPTION", error_message=long_msg)
        self.assertEqual(len(cur.rows[job.job_id]["ErrorMessage"]), 500)

    def test_backoff_is_bounded_exponential(self):
        self.assertEqual(queue.compute_backoff_seconds(1), 30)
        self.assertEqual(queue.compute_backoff_seconds(2), 60)
        self.assertEqual(queue.compute_backoff_seconds(3), 120)
        self.assertEqual(queue.compute_backoff_seconds(4), 240)
        self.assertEqual(queue.compute_backoff_seconds(10), 900)  # capped, never infinite


class TenantIsolationTests(unittest.TestCase):
    def test_get_job_for_tenant_returns_own_job(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        found = queue.get_job_for_tenant(cur, 1, job.job_id)
        self.assertIsNotNone(found)
        self.assertEqual(found.job_id, job.job_id)

    def test_get_job_for_tenant_hides_other_tenants_job(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        found = queue.get_job_for_tenant(cur, 2, job.job_id)
        self.assertIsNone(found)

    def test_get_job_for_tenant_returns_none_for_missing_job(self):
        cur = _FakeCursor()
        found = queue.get_job_for_tenant(cur, 1, 9999)
        self.assertIsNone(found)


class JobToDictTests(unittest.TestCase):
    def test_to_dict_shape(self):
        cur = _FakeCursor()
        job, _ = queue.enqueue_job(cur, 1, 10, "10.1/abc")
        d = job.to_dict()
        self.assertEqual(d["jobId"], job.job_id)
        self.assertEqual(d["doi"], "10.1/abc")
        self.assertEqual(d["status"], queue.STATUS_QUEUED)
        self.assertIn("createdAt", d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
