"""
MOCKED API tests for the DOI-metadata-job HTTP layer
(paper_metadata_views.py / paper_metadata_service.py / serializers).

Same convention as analytics/test_duplicate_merge_api.py /
test_manual_paper_api.py: plain unittest, django.db.connection mocked at
module level with a scripted _FakeCursor, RequestFactory for real
HttpRequest objects (DRF requires the real type), SimpleNamespace fake
users, NO real database connection ever opened here.

NOT RUN in this phase's sandbox -- this file calls django.setup(), which
transitively triggers litrix_backend/settings.py's unconditional
load_dotenv() against the root .env. Written for correctness and to be
run by a human (or a future phase) outside this sandbox; the plain-Python
test_paper_metadata_job_queue.py and lookups/test_doi_metadata.py cover
the actual queue/parsing logic with zero Django dependency and WERE run.

Run: cd backend && python analytics/test_paper_metadata_api.py
"""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'litrix_backend.settings')
import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402

from analytics import paper_metadata_views as views  # noqa: E402
from analytics import paper_metadata_job_queue as queue  # noqa: E402
from analytics.test_tenant_isolation import _FakeConnection, _FakeCursor, make_user  # noqa: E402

TENANT_A = 101
TENANT_B = 202


def _req(method, path, data=None, user=None):
    rf = RequestFactory()
    if data is not None:
        request = getattr(rf, method.lower())(path, data=json.dumps(data), content_type='application/json')
    else:
        request = getattr(rf, method.lower())(path)
    if user is not None:
        request.user = user
    request._dont_enforce_csrf_checks = True
    return request


_JOB_ROW = (
    1, TENANT_A, 7, "10.1000/xyz123", queue.STATUS_QUEUED, 0, 5,
    "2026-01-01T00:00:00Z", None, None, None, None, None, None, None, None,
    "2026-01-01T00:00:00Z",
)


class _NoInlineProcessingMixin:
    """Phase 3.3: create_job()/get_job() now call
    svc.process_job_inline() whenever the job they just enqueued/read
    comes back QUEUED -- which every pre-existing test below's scripted
    job row (_JOB_ROW, Status=QUEUED) now would, triggering a REAL
    external HTTP call unless something intervenes. Patched to a no-op
    returning False (meaning "nothing claimed/processed") here so every
    pre-existing test's original scripted_results sequence and
    assertions -- written before this phase, with no inline processing
    in mind -- stay valid unchanged. Dedicated inline-processing
    behavior has its own real-DB test file instead
    (tests/test_paper_metadata_inline_processing.py), run in this
    phase's sandbox; this file's own tests are NOT run here at all (see
    module docstring) -- this patch is a correctness update for whoever
    runs this file outside the sandbox, not something verified by this
    phase."""
    def setUp(self):
        super().setUp()
        patcher = patch.object(views.svc, 'process_job_inline', return_value=False)
        self.addCleanup(patcher.stop)
        patcher.start()
        recovery_patcher = patch.object(views.svc, 'recover_stale_jobs_for_tenant', return_value=0)
        self.addCleanup(recovery_patcher.stop)
        recovery_patcher.start()


class AuthenticationTests(unittest.TestCase):
    def test_anonymous_create_rejected_without_touching_the_db(self):
        request = _req('POST', '/api/paper-metadata/jobs/', data={'doi': '10.1/x'})
        with patch('django.db.connection', _FakeConnection(_FakeCursor())):
            resp = views.create_job(request)
        self.assertEqual(resp.status_code, 403)

    def test_anonymous_get_rejected_without_touching_the_db(self):
        request = _req('GET', '/api/paper-metadata/jobs/1/')
        with patch('django.db.connection', _FakeConnection(_FakeCursor())):
            resp = views.get_job(request, job_id=1)
        self.assertEqual(resp.status_code, 403)


class CreateJobTests(_NoInlineProcessingMixin, unittest.TestCase):
    def test_rejects_blank_doi(self):
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('POST', '/api/paper-metadata/jobs/', data={'doi': '   '}, user=user)
        with patch('django.db.connection', _FakeConnection(_FakeCursor())):
            resp = views.create_job(request)
        self.assertEqual(resp.status_code, 400)

    def test_rejects_unknown_field(self):
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('POST', '/api/paper-metadata/jobs/',
                        data={'doi': '10.1/x', 'tenantId': 999}, user=user)
        with patch('django.db.connection', _FakeConnection(_FakeCursor())):
            resp = views.create_job(request)
        self.assertEqual(resp.status_code, 400)

    def test_rejects_unnormalizable_doi(self):
        # normalize_doi() rejects before any SQL is ever issued --
        # InvalidDoi is raised inside the service layer, before
        # enqueue_job()'s first cur.execute() call.
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('POST', '/api/paper-metadata/jobs/', data={'doi': 'not a doi'}, user=user)
        with patch('django.db.connection', _FakeConnection(_FakeCursor())):
            resp = views.create_job(request)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error'], 'invalid_doi')

    def test_creates_job_and_never_accepts_client_tenant_id(self):
        # enqueue_job() issues exactly two cur.execute()+fetchone() pairs:
        # the dedup SELECT (no existing job -> None), then the INSERT
        # RETURNING (-> _JOB_ROW). scripted_results feeds fetchone() calls
        # in that exact order, one value per call (see _FakeCursor above).
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('POST', '/api/paper-metadata/jobs/', data={'doi': '10.1000/xyz123'}, user=user)
        cur = _FakeCursor(scripted_results=[None, _JOB_ROW])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.create_job(request)
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.data['jobId'], 1)
        # The INSERT's own bound params (second captured call) must carry
        # the SERVER-resolved tenant_id (TENANT_A), never any client value
        # -- there is no tenant field on the request body at all.
        insert_sql, insert_params = cur.calls[1]
        self.assertIn('INSERT INTO "PaperMetadataJob"', insert_sql)
        self.assertEqual(insert_params[0], TENANT_A)


class GetJobTests(_NoInlineProcessingMixin, unittest.TestCase):
    def test_returns_404_for_missing_job(self):
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('GET', '/api/paper-metadata/jobs/999/', user=user)
        cur = _FakeCursor(scripted_results=[None])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.get_job(request, job_id=999)
        self.assertEqual(resp.status_code, 404)

    def test_returns_404_not_someone_elses_job_for_cross_tenant_id(self):
        """A job that exists but belongs to a different tenant must be
        indistinguishable from a job that doesn't exist at all -- same
        convention duplicate_merge_views.py/manual_paper_views.py already
        use to avoid cross-tenant existence leakage."""
        user = make_user(user_id=7, tenant_id=TENANT_B)
        request = _req('GET', '/api/paper-metadata/jobs/1/', user=user)
        # get_job_for_tenant's own SQL binds TenantID into the WHERE
        # clause, so a cross-tenant row is never fetched in the first
        # place -- scripting a None result proves the service layer
        # never returns it even if a real query somehow matched.
        cur = _FakeCursor(scripted_results=[None])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.get_job(request, job_id=1)
        self.assertEqual(resp.status_code, 404)
        where_sql, where_params = cur.calls[0]
        self.assertIn('"TenantID" = %s', where_sql)
        self.assertEqual(where_params[1], TENANT_B)

    def test_returns_job_status_and_result_for_own_tenant(self):
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('GET', '/api/paper-metadata/jobs/1/', user=user)
        cur = _FakeCursor(scripted_results=[_JOB_ROW])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.get_job(request, job_id=1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['jobId'], 1)
        self.assertEqual(resp.data['status'], queue.STATUS_QUEUED)

    def test_never_exposes_raw_error_message_beyond_the_stored_errorcode(self):
        """The GET response surfaces only whatever ErrorCode/ErrorMessage
        the worker itself stored (always a short, pre-sanitized string --
        see process_paper_metadata_jobs.py) -- this test documents that
        the view performs no additional exception-message pass-through
        of its own; it is a contract test on the view, not a worker test."""
        failed_row = list(_JOB_ROW)
        failed_row[4] = queue.STATUS_FAILED
        failed_row[12] = 'LOOKUP_EXCEPTION'
        failed_row[13] = 'Metadata provider lookup raised an unexpected error'
        user = make_user(user_id=7, tenant_id=TENANT_A)
        request = _req('GET', '/api/paper-metadata/jobs/1/', user=user)
        cur = _FakeCursor(scripted_results=[tuple(failed_row)])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.get_job(request, job_id=1)
        self.assertEqual(resp.data['errorCode'], 'LOOKUP_EXCEPTION')
        self.assertNotIn('Traceback', resp.data.get('errorMessage') or '')


if __name__ == "__main__":
    unittest.main(verbosity=2)
