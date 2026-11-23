"""
MOCKED API tests for the paper-submission HTTP layer
(paper_submission_views.py / paper_submission_service.py / serializers).

Same convention as analytics/test_duplicate_merge_api.py /
test_manual_paper_api.py: plain unittest, django.db.connection mocked at
module level with a scripted _FakeCursor, RequestFactory for real
HttpRequest objects (DRF requires the real type), SimpleNamespace fake
users, NO real database connection ever opened here.

_FakeCursor takes a single FLAT list of scripted_results, popped in call
order from the front regardless of whether fetchone() or fetchall() is the
one consuming a given entry (confirmed by reading test_tenant_isolation.py's
real implementation directly before writing this -- not assumed from an
earlier phase's report of its own shape, after that earlier phase's own
author caught themselves making exactly this mistake once already).
_FakeConnection takes the cursor object directly, not a list of cursors.

NOT RUN in this phase's sandbox -- this file calls django.setup(), which
triggers backend/litrix_backend/settings.py's unconditional load_dotenv()
against the root .env (confirmed, same blocker as test_duplicate_merge_api.py
and test_manual_paper_api.py). Written and statically reviewed against the
real fixture signatures, but its correctness against the real view code is
unverified by execution.

Run (outside this sandbox): cd backend && python analytics/test_paper_submission_api.py
"""
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'litrix_backend.settings')
import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402

from analytics import paper_submission_views as views  # noqa: E402
from analytics.test_tenant_isolation import _FakeConnection, _FakeCursor, make_user  # noqa: E402

TENANT_A = 101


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


class AuthenticationTests(unittest.TestCase):
    def test_anonymous_create_rejected_without_touching_the_db(self):
        with patch('django.db.connection', _FakeConnection(_FakeCursor([]))):
            resp = views.submissions_list_create(_req('POST', '/api/paper-submissions/', data={'jobId': 1}))
        self.assertEqual(resp.status_code, 401)


class CreateSubmissionTests(unittest.TestCase):
    def test_unknown_field_rejected_by_strict_serializer(self):
        user = make_user(user_id=1, tenant_id=TENANT_A)
        with patch('django.db.connection', _FakeConnection(_FakeCursor([]))):
            resp = views.submissions_list_create(
                _req('POST', '/api/paper-submissions/', data={'jobId': 1, 'tenantId': 999}, user=user)
            )
        self.assertEqual(resp.status_code, 400)

    def test_job_not_found_returns_404(self):
        user = make_user(user_id=1, tenant_id=TENANT_A)
        # One scripted entry: the job lookup's fetchone() -> None.
        cur = _FakeCursor([None])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.submissions_list_create(
                _req('POST', '/api/paper-submissions/', data={'jobId': 1}, user=user)
            )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.data['error'], 'job_not_found')


class ApproveRejectPermissionTests(unittest.TestCase):
    def test_reject_without_reason_is_400(self):
        user = make_user(user_id=77, tenant_id=TENANT_A)
        with patch('django.db.connection', _FakeConnection(_FakeCursor([]))):
            resp = views.reject_submission(
                _req('POST', '/api/paper-submissions/900/reject/', data={}, user=user),
                submission_id=900,
            )
        self.assertEqual(resp.status_code, 400)

    def test_approve_by_non_reviewer_returns_403(self):
        user = make_user(user_id=999, tenant_id=TENANT_A)
        row = (900, TENANT_A, 1, "10.1038/s41598-025-91911-2", {"paper_title": "T"},
               "PENDING_REVIEW", 77, "DEPARTMENT")
        # One scripted entry: _lock_submission_for_tenant()'s fetchone().
        cur = _FakeCursor([row])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.approve_submission(
                _req('POST', '/api/paper-submissions/900/approve/', user=user),
                submission_id=900,
            )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data['error'], 'permission_denied')


class GetSubmissionTenantIsolationTests(unittest.TestCase):
    def test_get_not_found_or_not_yours_returns_404(self):
        user = make_user(user_id=1, tenant_id=TENANT_A)
        cur = _FakeCursor([None])
        with patch('django.db.connection', _FakeConnection(cur)):
            resp = views.get_submission(_req('GET', '/api/paper-submissions/900/', user=user), submission_id=900)
        self.assertEqual(resp.status_code, 404)


if __name__ == '__main__':
    unittest.main()
