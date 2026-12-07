# Phase 3.3 -- Backend Slice 3, Section A: inline metadata processing.
# Real-DB tests against ::1:5433/litrix_mt_test exercising the actual
# create_job()/get_job() views + paper_metadata_service.process_job_inline()/
# recover_stale_jobs_for_tenant() + paper_metadata_job_queue.claim_job_by_id() --
# every DB write is real; the ONLY thing mocked is the external HTTP
# provider (paper_metadata_service.paper_metadata_by_doi, patched at the
# point it is imported into that module) -- no network call is ever made.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_paper_metadata_inline_processing.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same
# Django bootstrap as the sibling Phase 3.2/3.3 test files.
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test` or
# `pytest`.
import os
import sys
import json
import datetime
from unittest.mock import patch

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from analytics import paper_metadata_views as views  # noqa: E402
from analytics import paper_metadata_service as svc  # noqa: E402
from analytics import paper_metadata_job_queue as queue  # noqa: E402
from analytics.lookups.core import ProviderTransientError  # noqa: E402

TABLES = ["PaperMetadataJob", "AuditLog", "Tenant", "Users"]

MARKER = "[TEST-INLINE]"
MARKER_DOI_PREFIX = "10.9999/test-inline-"

FAKE_RESULT_TEMPLATE = {
    "paper_title": f"{MARKER} A Study of Things", "journal": "Journal of Examples",
    "issn": ["1234-5678"], "publisher": "Example Press", "year": 2024,
    "type": "journal-article", "authors": [{"name": "A. Author", "orcid": None, "affiliation": None}],
    "abstract": "An abstract.", "field_sources": {"paper_title": "CrossRef", "year": "CrossRef"},
    "source": "CrossRef",
}


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def snapshot_counts(conn):
    cur = conn.cursor()
    out = {}
    for t in TABLES:
        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = cur.fetchone()[0]
    cur.close()
    return out


class FakeUser:
    def __init__(self, user_id, tenant_id, orcid_id=None):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True
        self.orcid_id = orcid_id

    def has_litrix_perm(self, perm):
        return False


def make_request(rf, url, body, user, method='post'):
    fn = getattr(rf, method)
    req = fn(url, data=json.dumps(body), content_type='application/json')
    req.user = user
    return req


def make_get_request(rf, url, params, user):
    req = rf.get(url, params)
    req.user = user
    return req


def main():
    conn = raw_conn()
    cur = conn.cursor()

    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 2')
    tenant_rows = cur.fetchall()
    if len(tenant_rows) < 2:
        print("FAIL: need >=2 Tenant rows")
        sys.exit(1)
    tenant_a, tenant_b = tenant_rows[0][0], tenant_rows[1][0]
    print(f"Using tenant_a={tenant_a}, tenant_b={tenant_b}")

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_user_ids = []
    created_job_ids = []
    results = {}
    _counter = [0]

    def create_user(tenant_id):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-INLINETEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def insert_job(tenant_id, user_id, raw_doi, status, attempts=0, max_attempts=queue.DEFAULT_MAX_ATTEMPTS,
                    next_retry_offset_seconds=0, locked_seconds_ago=None):
        """Direct fixture insert, bypassing enqueue_job() -- lets a test
        set up Attempts/NextRetryAt/LockedAt combinations enqueue_job()
        itself would never produce, to exercise claim_job_by_id()'s own
        guards and recover_stale_jobs_for_tenant() precisely."""
        normalized_doi = normalize_doi(raw_doi)
        locked_at = None
        if locked_seconds_ago is not None:
            locked_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=locked_seconds_ago)
        cur.execute('''
            INSERT INTO "PaperMetadataJob"
                ("TenantID", "RequestedByUserID", "Doi", "Status", "Attempts", "MaxAttempts",
                 "NextRetryAt", "LockedAt", "LockedBy", "StartedAt")
            VALUES (%s, %s, %s, %s, %s, %s, NOW() + INTERVAL '1 second' * %s, %s,
                    CASE WHEN %s IS NOT NULL THEN 'pre-existing-worker' ELSE NULL END,
                    CASE WHEN %s IS NOT NULL THEN NOW() ELSE NULL END)
            RETURNING "JobID"
        ''', (tenant_id, user_id, normalized_doi, status, attempts, max_attempts,
              next_retry_offset_seconds, locked_at, locked_at, locked_at))
        job_id = cur.fetchone()[0]
        created_job_ids.append(job_id)
        conn.commit()
        return job_id, normalized_doi

    def job_row(job_id):
        cur.execute('SELECT "Status", "Attempts", "LockedAt", "ErrorCode" FROM "PaperMetadataJob" '
                     'WHERE "JobID" = %s', (job_id,))
        return cur.fetchone()

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: brand-new DOI, provider succeeds quickly -> processed
    # inline, SUCCEEDED in the create response itself (no polling).
    # Also confirms the provider was called WITH the inline timeout
    # bound, not the worker's own 25s default.
    # ------------------------------------------------------------------
    user1 = create_user(tenant_a)
    doi1 = f"{MARKER_DOI_PREFIX}t1"
    fake1 = dict(FAKE_RESULT_TEMPLATE, doi=normalize_doi(doi1))
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fake1) as mock1:
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi1}, FakeUser(user1, tenant_a))
        resp1 = views.create_job(req)
    if resp1.status_code == 202 and 'jobId' in resp1.data:
        created_job_ids.append(resp1.data['jobId']) if resp1.data['jobId'] not in created_job_ids else None
    mock1_call_kwargs = mock1.call_args.kwargs if mock1.called else {}

    t1_pass = (
        resp1.status_code == 202 and resp1.data.get('status') == queue.STATUS_SUCCEEDED
        and resp1.data.get('result') is not None
        and mock1.call_count == 1
        and mock1_call_kwargs.get('timeout') == svc.INLINE_TIMEOUT_SECONDS
        and 'suggestedAuthorOrder' in resp1.data  # review fix 1: present even with no match (None)
        and resp1.data.get('suggestedAuthorOrder') is None
    )
    results['1_new_doi_processed_inline_succeeded_in_create_response'] = t1_pass
    print(f"\nTest 1 (new DOI, provider succeeds): status={resp1.status_code} "
          f"job_status={resp1.data.get('status')} provider_calls={mock1.call_count} "
          f"timeout_kwarg={mock1_call_kwargs.get('timeout')} "
          f"suggestedAuthorOrder={resp1.data.get('suggestedAuthorOrder')} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 1b (review fix 1): create_job()'s response includes
    # suggestedAuthorOrder too, computed for the REQUESTING user, not
    # just get_job()'s -- inline processing usually finishes within the
    # create call itself, so the client should not need a second GET
    # just to learn the suggestion.
    # ------------------------------------------------------------------
    user1b = create_user(tenant_a)
    doi1b = f"{MARKER_DOI_PREFIX}t1b"
    fake1b = dict(FAKE_RESULT_TEMPLATE, doi=normalize_doi(doi1b),
                  authors=[{"name": "Other Author", "orcid": "0000-0001-1111-1111"},
                           {"name": "Me", "orcid": "https://orcid.org/0000-0002-2222-2222"}])
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fake1b):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi1b},
                            FakeUser(user1b, tenant_a, orcid_id="0000-0002-2222-2222"))
        resp1b = views.create_job(req)
    if resp1b.status_code == 202:
        created_job_ids.append(resp1b.data['jobId']) if resp1b.data['jobId'] not in created_job_ids else None

    t1b_pass = resp1b.status_code == 202 and resp1b.data.get('suggestedAuthorOrder') == 2
    results['1b_create_job_response_includes_suggested_author_order'] = t1b_pass
    print(f"\nTest 1b (create_job includes suggestedAuthorOrder): status={resp1b.status_code} "
          f"suggestedAuthorOrder={resp1b.data.get('suggestedAuthorOrder')} -> {'PASS' if t1b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2 (review fix 2): provider finds nothing at all -- a CLEAN
    # NOT_FOUND, every provider responded with no usable data -- is now
    # TERMINAL immediately, even though attempts remain (1 of 5).
    # Previously this requeued with backoff; that behavior is now
    # reserved for a TRANSIENT failure only (Test 3/3b below).
    # ------------------------------------------------------------------
    user2 = create_user(tenant_a)
    doi2 = f"{MARKER_DOI_PREFIX}t2"
    with patch.object(svc, 'paper_metadata_by_doi', return_value=None):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi2}, FakeUser(user2, tenant_a))
        resp2 = views.create_job(req)
    if resp2.status_code == 202:
        created_job_ids.append(resp2.data['jobId']) if resp2.data['jobId'] not in created_job_ids else None
    db_status2, db_attempts2, _, _ = job_row(resp2.data['jobId']) if resp2.status_code == 202 else (None, None, None, None)

    t2_pass = (
        resp2.status_code == 202 and resp2.data.get('status') == queue.STATUS_FAILED
        and resp2.data.get('errorCode') == 'NOT_FOUND'
        and db_status2 == queue.STATUS_FAILED and db_attempts2 == 1  # FAILED after exactly 1 attempt
    )
    results['2_not_found_is_terminal_after_one_attempt_never_retried'] = t2_pass
    print(f"\nTest 2 (clean NOT_FOUND, terminal immediately): status={resp2.status_code} "
          f"job_status={resp2.data.get('status')} errorCode={resp2.data.get('errorCode')} "
          f"db_status={db_status2} db_attempts={db_attempts2} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2b (review fix 2, worker path): the SAME NOT_FOUND-is-terminal
    # correction applies to process_paper_metadata_jobs.py's own
    # worker-loop body, not just the inline path -- exercised directly
    # at the queue layer (claim_next_job + complete_job_failure), since
    # the worker command itself has no dedicated test file and is left
    # otherwise untouched by this phase.
    # ------------------------------------------------------------------
    worker_user = create_user(tenant_a)
    worker_job_id, _ = insert_job(tenant_a, worker_user, f"{MARKER_DOI_PREFIX}t2b", queue.STATUS_QUEUED)
    conn.commit()
    worker_claimed = queue.claim_next_job(cur, "test-worker-1")
    queue.complete_job_failure(
        cur, worker_claimed.job_id, worker_claimed.attempts, worker_claimed.max_attempts,
        'NOT_FOUND', 'No metadata found for this DOI from any provider', retryable=False,
    )
    conn.commit()
    cur.execute('SELECT "Status", "Attempts" FROM "PaperMetadataJob" WHERE "JobID" = %s', (worker_job_id,))
    worker_status_after, worker_attempts_after = cur.fetchone()

    t2b_pass = worker_status_after == queue.STATUS_FAILED and worker_attempts_after == 1
    results['2b_worker_path_not_found_also_terminal_after_one_attempt'] = t2b_pass
    print(f"\nTest 2b (worker path, NOT_FOUND terminal): status={worker_status_after} "
          f"attempts={worker_attempts_after} -> {'PASS' if t2b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: provider raises a generic exception outright -> caught,
    # LOOKUP_EXCEPTION, the real exception text never reaches the
    # client, same requeue-with-backoff semantics (attempts remain) --
    # UNCHANGED by review fix 2, which only affects a clean NOT_FOUND.
    # ------------------------------------------------------------------
    user3 = create_user(tenant_a)
    doi3 = f"{MARKER_DOI_PREFIX}t3"
    with patch.object(svc, 'paper_metadata_by_doi', side_effect=RuntimeError("secret internal detail")):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi3}, FakeUser(user3, tenant_a))
        resp3 = views.create_job(req)
    if resp3.status_code == 202:
        created_job_ids.append(resp3.data['jobId']) if resp3.data['jobId'] not in created_job_ids else None

    t3_pass = (
        resp3.status_code == 202 and resp3.data.get('status') == queue.STATUS_QUEUED
        and resp3.data.get('errorCode') == 'LOOKUP_EXCEPTION'
        and 'secret internal detail' not in (resp3.data.get('errorMessage') or '')
    )
    results['3_provider_exception_caught_sanitized_never_stuck_running'] = t3_pass
    print(f"\nTest 3 (provider raises): status={resp3.status_code} job_status={resp3.data.get('status')} "
          f"errorCode={resp3.data.get('errorCode')} errorMessage={resp3.data.get('errorMessage')!r} "
          f"-> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3b (review fix 2): a genuine provider TIMEOUT -- modeled as
    # lookups.core.ProviderTransientError, exactly what
    # paper_metadata_by_doi() now raises for a network-level failure or
    # an HTTP 5xx (see that module's own review-fix-2 changes) -- is
    # caught by the SAME generic exception handler as Test 3 above,
    # becomes LOOKUP_EXCEPTION, and is retried with backoff AS BEFORE --
    # explicitly NOT treated as the new terminal NOT_FOUND.
    # ------------------------------------------------------------------
    user3b = create_user(tenant_a)
    doi3b = f"{MARKER_DOI_PREFIX}t3b"
    with patch.object(svc, 'paper_metadata_by_doi', side_effect=ProviderTransientError("timed out")):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi3b}, FakeUser(user3b, tenant_a))
        resp3b = views.create_job(req)
    if resp3b.status_code == 202:
        created_job_ids.append(resp3b.data['jobId']) if resp3b.data['jobId'] not in created_job_ids else None
    db_status3b = job_row(resp3b.data['jobId'])[0] if resp3b.status_code == 202 else None

    t3b_pass = (
        resp3b.status_code == 202 and resp3b.data.get('status') == queue.STATUS_QUEUED
        and resp3b.data.get('errorCode') == 'LOOKUP_EXCEPTION'
        and db_status3b == queue.STATUS_QUEUED  # retry scheduled, never FAILED outright
    )
    results['3b_provider_timeout_still_retried_with_backoff_not_terminal'] = t3b_pass
    print(f"\nTest 3b (ProviderTransientError/timeout, still retried): status={resp3b.status_code} "
          f"job_status={resp3b.data.get('status')} errorCode={resp3b.data.get('errorCode')} "
          f"db_status={db_status3b} -> {'PASS' if t3b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: attempts already exhausted BEFORE this claim (Attempts=4,
    # MaxAttempts=5) -> claim bumps to 5 -> provider still finds nothing
    # -> FAILED, not requeued, not stuck RUNNING. Exercised via GET
    # (get_job's own inline-processing path), on a directly-inserted
    # QUEUED fixture (enqueue_job() itself never produces Attempts>0 on
    # a fresh row).
    # ------------------------------------------------------------------
    user4 = create_user(tenant_a)
    job4_id, _ = insert_job(tenant_a, user4, f"{MARKER_DOI_PREFIX}t4", queue.STATUS_QUEUED,
                             attempts=queue.DEFAULT_MAX_ATTEMPTS - 1, max_attempts=queue.DEFAULT_MAX_ATTEMPTS)
    with patch.object(svc, 'paper_metadata_by_doi', return_value=None):
        req = make_get_request(rf, f'/api/paper-metadata/jobs/{job4_id}/', {}, FakeUser(user4, tenant_a))
        resp4 = views.get_job(req, job4_id)

    t4_pass = (
        resp4.status_code == 200 and resp4.data.get('status') == queue.STATUS_FAILED
        and resp4.data.get('errorCode') == 'NOT_FOUND'
    )
    results['4_attempts_exhausted_on_claim_marks_failed'] = t4_pass
    print(f"\nTest 4 (attempts exhausted on this claim): status={resp4.status_code} "
          f"job_status={resp4.data.get('status')} errorCode={resp4.data.get('errorCode')} "
          f"-> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: a stale RUNNING job (LockedAt far older than
    # STALE_RUNNING_AFTER_SECONDS) is recovered to QUEUED by
    # recover_stale_jobs_for_tenant() at the top of GET, then processed
    # inline in that SAME GET call -- the client never has to poll a
    # worker that may not even be running.
    # ------------------------------------------------------------------
    user5 = create_user(tenant_a)
    job5_id, doi5_norm = insert_job(
        tenant_a, user5, f"{MARKER_DOI_PREFIX}t5", queue.STATUS_RUNNING,
        attempts=1, locked_seconds_ago=queue.STALE_RUNNING_AFTER_SECONDS + 10,
    )
    fake5 = dict(FAKE_RESULT_TEMPLATE, doi=doi5_norm)
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fake5):
        req = make_get_request(rf, f'/api/paper-metadata/jobs/{job5_id}/', {}, FakeUser(user5, tenant_a))
        resp5 = views.get_job(req, job5_id)

    t5_pass = (
        resp5.status_code == 200 and resp5.data.get('status') == queue.STATUS_SUCCEEDED
        and resp5.data.get('result') is not None
    )
    results['5_stale_running_recovered_and_processed_on_next_get'] = t5_pass
    print(f"\nTest 5 (stale RUNNING -> recovered -> processed on GET): status={resp5.status_code} "
          f"job_status={resp5.data.get('status')} -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: a REUSED existing QUEUED job (enqueue_job()'s own dedup
    # policy hands back the SAME row for the same tenant+DOI, created=False)
    # is also processed inline on create -- not just a brand-new row.
    # ------------------------------------------------------------------
    user6 = create_user(tenant_a)
    job6_id, doi6_norm = insert_job(tenant_a, user6, f"{MARKER_DOI_PREFIX}t6", queue.STATUS_QUEUED)
    fake6 = dict(FAKE_RESULT_TEMPLATE, doi=doi6_norm)
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fake6):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': f"{MARKER_DOI_PREFIX}t6"},
                            FakeUser(user6, tenant_a))
        resp6 = views.create_job(req)

    t6_pass = (
        resp6.status_code == 202 and resp6.data.get('jobId') == job6_id  # the SAME, reused row
        and resp6.data.get('status') == queue.STATUS_SUCCEEDED
    )
    results['6_reused_queued_job_processed_on_create'] = t6_pass
    print(f"\nTest 6 (reused QUEUED job processed on create): status={resp6.status_code} "
          f"jobId={resp6.data.get('jobId')} expected={job6_id} job_status={resp6.data.get('status')} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: a due QUEUED job belonging to a DIFFERENT tenant, same
    # DOI, is NEVER touched by tenant_a's own create_job call --
    # claim_job_by_id()'s TenantID scoping holds even through the full
    # view/service path (ClaimByIdTests in test_paper_metadata_job_queue.py
    # already proves this at the queue layer in isolation; this proves
    # it end-to-end).
    # ------------------------------------------------------------------
    user7a = create_user(tenant_a)
    user7b = create_user(tenant_b)
    doi7 = f"{MARKER_DOI_PREFIX}t7"
    job7b_id, _ = insert_job(tenant_b, user7b, doi7, queue.STATUS_QUEUED)
    fake7 = dict(FAKE_RESULT_TEMPLATE, doi=normalize_doi(doi7))
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fake7):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi7}, FakeUser(user7a, tenant_a))
        resp7 = views.create_job(req)
    if resp7.status_code == 202:
        created_job_ids.append(resp7.data['jobId']) if resp7.data['jobId'] not in created_job_ids else None
    job7b_status_after = job_row(job7b_id)[0]

    t7_pass = (
        resp7.status_code == 202 and resp7.data.get('jobId') != job7b_id  # a NEW job for tenant_a
        and resp7.data.get('status') == queue.STATUS_SUCCEEDED
        and job7b_status_after == queue.STATUS_QUEUED  # tenant_b's own job completely untouched
    )
    results['7_cross_tenant_job_never_claimed_end_to_end'] = t7_pass
    print(f"\nTest 7 (cross-tenant isolation, end-to-end): tenant_a_jobId={resp7.data.get('jobId')} "
          f"tenant_b_jobId={job7b_id} tenant_b_status_after={job7b_status_after} "
          f"-> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8 (provider-fallback follow-up, scenario 6): a SUSTAINED
    # transient failure (every single attempt raises ProviderTransientError)
    # keeps being retried with backoff -- QUEUED, never FAILED -- for as
    # long as attempts remain, and becomes FAILED only once attempts are
    # truly exhausted (DEFAULT_MAX_ATTEMPTS). Each iteration force-sets
    # NextRetryAt to NOW() to skip waiting out the real backoff delay
    # between attempts -- the backoff VALUE itself is already covered by
    # test_paper_metadata_job_queue.py's own CompletionTests.
    # ------------------------------------------------------------------
    user8 = create_user(tenant_a)
    job8_id, _ = insert_job(tenant_a, user8, f"{MARKER_DOI_PREFIX}t8", queue.STATUS_QUEUED)
    statuses_seen = []
    with patch.object(svc, 'paper_metadata_by_doi', side_effect=ProviderTransientError("timed out")):
        for _attempt_num in range(queue.DEFAULT_MAX_ATTEMPTS):
            cur.execute('UPDATE "PaperMetadataJob" SET "NextRetryAt" = NOW() WHERE "JobID" = %s', (job8_id,))
            conn.commit()
            req = make_get_request(rf, f'/api/paper-metadata/jobs/{job8_id}/', {}, FakeUser(user8, tenant_a))
            resp8 = views.get_job(req, job8_id)
            statuses_seen.append(resp8.data.get('status'))

    t8_pass = (
        statuses_seen[:-1] == [queue.STATUS_QUEUED] * (queue.DEFAULT_MAX_ATTEMPTS - 1)
        and statuses_seen[-1] == queue.STATUS_FAILED
    )
    results['8_sustained_transient_failure_retried_then_failed_at_max_attempts'] = t8_pass
    print(f"\nTest 8 (sustained transient failure, retry-then-exhaust): statuses_seen={statuses_seen} "
          f"-> {'PASS' if t8_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Test 9 (regression -- raw-cursor jsonb-as-str footgun,
    # json_utils.as_json()): a real production bug had Job.to_dict()'s
    # "result" field come back as a JSON-encoded STRING, not a dict, in
    # the ACTUAL DRF response -- every "successful metadata job" response
    # was double-JSON-encoded, breaking any frontend field access (e.g.
    # `result.paper_title`) despite the job genuinely succeeding with full
    # data. complete_job_success() never RETURNING the row it just wrote,
    # the response is always built from a FRESH SELECT via
    # get_job_for_tenant()/_row_to_job() -- so this only reproduces
    # end-to-end through the real views, never from the in-memory dict
    # the test handed to the mocked provider. Covers both create_job()
    # (Test 1's own path) AND get_job() (a later GET on the same job).
    # ------------------------------------------------------------------
    user9 = create_user(tenant_a)
    doi9 = f"{MARKER_DOI_PREFIX}t9"
    fake9 = dict(FAKE_RESULT_TEMPLATE, doi=normalize_doi(doi9))
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fake9):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi9}, FakeUser(user9, tenant_a))
        resp9_create = views.create_job(req)
    if resp9_create.status_code == 202:
        created_job_ids.append(resp9_create.data['jobId']) if resp9_create.data['jobId'] not in created_job_ids else None

    job9_id = resp9_create.data.get('jobId')
    req = make_get_request(rf, f'/api/paper-metadata/jobs/{job9_id}/', {}, FakeUser(user9, tenant_a))
    resp9_get = views.get_job(req, job9_id)

    t9_pass = (
        resp9_create.status_code == 202
        and isinstance(resp9_create.data.get('result'), dict)
        and resp9_create.data['result'].get('paper_title') == fake9['paper_title']
        and resp9_get.status_code == 200
        and isinstance(resp9_get.data.get('result'), dict)
        and resp9_get.data['result'].get('paper_title') == fake9['paper_title']
    )
    results['9_result_is_a_real_dict_not_a_json_string_create_and_get'] = t9_pass
    print(f"\nTest 9 (result is a real dict, not a JSON string): "
          f"create.result_type={type(resp9_create.data.get('result')).__name__} "
          f"get.result_type={type(resp9_get.data.get('result')).__name__} -> {'PASS' if t9_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order).
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    created_job_ids_unique = list(dict.fromkeys(created_job_ids))
    if created_job_ids_unique:
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "JobID" = ANY(%s)', (created_job_ids_unique,))
    if created_user_ids:
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_job_ids_unique)} jobs, {len(created_user_ids)} users.")

    # Marker-based safety sweep.
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = [r[0] for r in cur.fetchall()]
    if leftover_users:
        print(f"Leftover-sweep found {len(leftover_users)} marker-matched orphan users: {leftover_users}")
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "RequestedByUserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (leftover_users,))
    cur.execute('SELECT "JobID" FROM "PaperMetadataJob" WHERE "Doi" LIKE %s', (f'{MARKER_DOI_PREFIX}%',))
    leftover_jobs = [r[0] for r in cur.fetchall()]
    if leftover_jobs:
        print(f"Leftover-sweep found {len(leftover_jobs)} marker-matched orphan jobs: {leftover_jobs}")
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "JobID" = ANY(%s)', (leftover_jobs,))
    conn.commit()

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER cleanup (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {after[t]}")
    counts_match = (before == after)
    print(f"\nCounts identical to pre-run snapshot: {counts_match}")
    if not counts_match:
        for t in TABLES:
            if before[t] != after[t]:
                print(f"  MISMATCH: {t} before={before[t]} after={after[t]}")

    cur.close()
    conn.close()

    print(f"\n=== RESULTS ===\n{json.dumps(results, indent=2)}")
    all_pass = all(results.values()) and counts_match
    print(f"\nVERDICT: {'SLICE 3 SECTION A PASSED' if all_pass else 'SLICE 3 SECTION A FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
