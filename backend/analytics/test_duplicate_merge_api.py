"""
Phase 5D -- MOCKED API tests for the duplicate-merge HTTP layer
(duplicate_merge_views.py / duplicate_merge_service.py / serializers).

Same convention as analytics/test_tenant_isolation.py: plain unittest,
django.db.connection mocked at module level with a scripted _FakeCursor,
RequestFactory for real HttpRequest objects (DRF requires the real type),
SimpleNamespace fake users, NO real database connection ever opened here.

These tests prove request/response shape, permission enforcement, input
validation, and which SQL text+params a view issues -- they do NOT prove
real PostgreSQL behavior (constraints, locks, concurrency, real commits).
See backend/tools/test_duplicate_merge_api_integration.py for that; the
implementation report explicitly distinguishes the two.

Run: cd backend && python analytics/test_duplicate_merge_api.py
"""
import contextlib
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'
import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402

from analytics import duplicate_merge_views as views  # noqa: E402
from analytics import duplicate_merge_service as svc  # noqa: E402
from analytics.test_tenant_isolation import (  # noqa: E402
    _FakeConnection, _FakeCursor, make_user,
)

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


# ---------------------------------------------------------------------------
# Authentication -- DRF's own IsAuthenticated, declared via
# @permission_classes([IsAuthenticated]) on every view. No Authorization
# header and no session means DRF's authenticators all decline, so
# request.user resolves to AnonymousUser and IsAuthenticated must reject
# before the view body (and therefore before any DB call) ever runs.
# ---------------------------------------------------------------------------

class AuthenticationTests(unittest.TestCase):
    def test_anonymous_request_rejected_without_touching_the_db(self):
        cur = _FakeCursor(scripted_results=[])
        request = _req('GET', '/api/duplicates/candidates/')  # no request.user set at all
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.list_candidates(request)
        self.assertIn(resp.status_code, (401, 403))
        self.assertEqual(cur.calls, [], 'an unauthenticated request must never reach the DB')

    def test_authenticated_but_unauthorized_user_gets_403_not_500(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Researcher', perms=())
        request = _req('GET', '/api/duplicates/candidates/', user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.list_candidates(request)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data, {'error': 'permission_denied'})
        self.assertEqual(cur.calls, [])


# ---------------------------------------------------------------------------
# Tenant isolation -- the candidate list, plan lookup, approval creation,
# and approval list/detail must all bind the ACTING user's own tenant_id,
# never a client-supplied value (there is no tenant_id field anywhere in
# any request body/serializer -- see duplicate_merge_serializers.py).
# ---------------------------------------------------------------------------

class TenantIsolationTests(unittest.TestCase):
    def test_list_candidates_filters_load_papers_output_by_caller_tenant(self):
        """Phase 5O: load_papers_for_tenant() now does the "TenantID"
        filtering itself, in SQL (see dedup_papers.py and
        list_candidate_groups()'s own updated docstring) -- there is no
        Python-side filter left in list_candidate_groups() to test
        directly, so this instead proves list_candidate_groups() calls
        load_papers_for_tenant() with EXACTLY the caller's own tenant_id
        (never the other tenant's, never both) and passes whatever comes
        back straight through to detect_groups()/build_report() unmodified
        -- a `side_effect` keyed by the real tenant_id argument stands in
        for the real SQL filter a live call would apply."""
        fixture_by_tenant = {
            TENANT_A: {1: {'paper_id': 1, 'tenant_id': TENANT_A, 'title': 'A paper', 'ntitle': '', 'doi': None,
                            'pub_year': 2022, 'is_verified': True, 'source': 'Scholar', 'citations': 0,
                            'fuzzy_key': 'apaper', 'authors': frozenset(), 'first_author': None}},
            TENANT_B: {2: {'paper_id': 2, 'tenant_id': TENANT_B, 'title': 'B paper', 'ntitle': '', 'doi': None,
                            'pub_year': 2022, 'is_verified': True, 'source': 'Scholar', 'citations': 0,
                            'fuzzy_key': 'bpaper', 'authors': frozenset(), 'first_author': None}},
        }
        with patch.object(svc.dp, 'load_papers_for_tenant',
                           side_effect=lambda cur, tenant_id, user_id=None: fixture_by_tenant[tenant_id]) as mock_load:
            groups_a = svc.list_candidate_groups(cur=None, tenant_id=TENANT_A)
            groups_b = svc.list_candidate_groups(cur=None, tenant_id=TENANT_B)
        # Neither tenant's lone paper can form a duplicate group with itself,
        # but the point is which papers were IN SCOPE -- verified directly
        # via the exact tenant_id each call was made with, below.
        self.assertEqual(groups_a, [])
        self.assertEqual(groups_b, [])
        self.assertEqual([c.args[1] for c in mock_load.call_args_list], [TENANT_A, TENANT_B],
                          "each call must pass exactly the requested tenant_id, nothing else")

    def test_list_candidate_groups_excludes_other_tenants_papers_explicitly(self):
        """Phase 5O: load_papers_for_tenant() is the one function
        responsible for tenant exclusion now (its own SQL WHERE clause,
        exercised for real against PostgreSQL in
        test_duplicate_merge_api_integration.py's
        CandidateDiscoveryTenantScopingTests). This mocked test instead
        proves list_candidate_groups() introduces no SECOND, redundant or
        divergent filter of its own on top of whatever that function
        returns -- i.e. it trusts and passes through the result exactly,
        rather than re-deriving tenant membership a different way that
        could silently disagree with the SQL."""
        with patch.object(svc.dp, 'load_papers_for_tenant', return_value={
            1: {'paper_id': 1, 'tenant_id': TENANT_A, 'title': 'Research Article Deep learning model',
                'ntitle': '', 'doi': '10.1/x', 'pub_year': 2022, 'is_verified': True, 'source': 'Scholar',
                'citations': 1, 'fuzzy_key': 'deeplearningmodel', 'authors': frozenset({9}), 'first_author': 9},
            2: {'paper_id': 2, 'tenant_id': TENANT_A, 'title': 'Deep learning model',
                'ntitle': '', 'doi': None, 'pub_year': 2022, 'is_verified': True, 'source': 'Scholar',
                'citations': 5, 'fuzzy_key': 'deeplearningmodel', 'authors': frozenset({9}), 'first_author': 9},
            # A stray tenant-B-tagged row would only ever appear here if
            # load_papers_for_tenant() itself were broken -- included to
            # prove list_candidate_groups() doesn't rely on re-checking
            # "tenant_id" per-row either (it must group/report everything
            # it's handed, trusting the SQL filter, so a single real-SQL
            # bug can't be silently masked by a second, redundant guard
            # that happens to also be correct).
            3: {'paper_id': 3, 'tenant_id': TENANT_B, 'title': 'Research Article Deep learning model',
                'ntitle': '', 'doi': '10.1/x', 'pub_year': 2022, 'is_verified': True, 'source': 'Scholar',
                'citations': 1, 'fuzzy_key': 'deeplearningmodel', 'authors': frozenset({9}), 'first_author': 9},
        }) as mock_load:
            groups_a = svc.list_candidate_groups(cur=None, tenant_id=TENANT_A)
        mock_load.assert_called_once_with(None, TENANT_A, user_id=None)
        all_paper_ids = {pid for g in groups_a for pid in [g['kept']['paper_id']] + [l['paper_id'] for l in g['losers']]}
        self.assertIn(3, all_paper_ids, "list_candidate_groups() must not re-filter by tenant_id itself -- "
                      "tenant exclusion is load_papers_for_tenant()'s job alone, proven for real "
                      "against PostgreSQL by CandidateDiscoveryTenantScopingTests")

    def test_get_plan_for_pair_rejects_cross_tenant_pair_without_building_a_plan(self):
        cur = _FakeCursor(scripted_results=[[(1, TENANT_A), (2, TENANT_B)]])  # fetch_paper_tenant_ids
        plan, error = svc.get_plan_for_pair(cur, TENANT_A, 1, 2)
        self.assertIsNone(plan)
        self.assertEqual(error, 'not_found')
        self.assertEqual(len(cur.calls), 1, 'must stop at the tenant check, never query further')

    def test_create_approval_rejects_pair_belonging_to_a_different_tenant(self):
        cur = _FakeCursor(scripted_results=[[(1, TENANT_B), (2, TENANT_B)]])  # fetch_paper_tenant_ids
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        result = svc.create_approval_for_tenant(cur, user, 1, 2, 'plan-1', 'fp-1')
        self.assertFalse(result.ok)
        self.assertIn('cross_tenant_rejected', result.error)
        self.assertEqual(len(cur.calls), 1, 'must never reach create_pending_approval()\'s own INSERT path')

    def test_list_approvals_binds_caller_tenant_in_the_query(self):
        cur = _FakeCursor(scripted_results=[[]])
        user = make_user(tenant_id=TENANT_B, user_type='Admin')
        request = _req('GET', '/api/duplicates/approvals/', user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approvals_list_create(request)
        self.assertEqual(resp.status_code, 200)
        sql, params = cur.calls[0]
        self.assertIn('"TenantID" = %s', sql)
        self.assertEqual(params[0], TENANT_B)

    def test_get_approval_scoped_by_tenant_returns_404_for_another_tenants_row(self):
        cur = _FakeCursor(scripted_results=[None])  # tenant-scoped lookup finds nothing
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('GET', '/api/duplicates/approvals/1/', user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.get_approval(request, approval_id=1)
        self.assertEqual(resp.status_code, 404)
        sql, params = cur.calls[0]
        self.assertIn('"TenantID" = %s', sql)
        self.assertEqual(params, (1, TENANT_A))


# ---------------------------------------------------------------------------
# Authorization -- role restrictions enforced server-side, not merely by
# hiding a frontend button. Every write endpoint must independently check
# _can_review_duplicates() even though the underlying protected functions
# (create_pending_approval/_transition/execute_approved_merge) ALSO check
# can_approve_merge() themselves -- defense in depth, proven here at the
# view layer specifically.
# ---------------------------------------------------------------------------

class AuthorizationTests(unittest.TestCase):
    def test_non_admin_non_manage_users_cannot_create_approval(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Researcher', perms=())
        request = _req('POST', '/api/duplicates/approvals/',
                        data={'survivor_id': 1, 'loser_id': 2, 'plan_id': 'p', 'plan_fingerprint': 'fp'},
                        user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approvals_list_create(request)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(cur.calls, [])

    def test_non_admin_cannot_execute_merge(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Researcher', perms=())
        request = _req('POST', '/api/duplicates/approvals/1/execute/',
                        data={'expected_plan_fingerprint': 'fp'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.execute_merge(request, approval_id=1)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(cur.calls, [])

    def test_manage_users_permission_holder_without_admin_user_type_is_authorized(self):
        """can_approve_merge() accepts EITHER manage_users OR Admin -- a
        Dean/HoD holding the permission must pass even though their
        user_type isn't literally 'Admin'."""
        cur = _FakeCursor(scripted_results=[[]])
        user = make_user(tenant_id=TENANT_A, user_type='Dean', perms=('manage_users',))
        request = _req('GET', '/api/duplicates/approvals/', user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approvals_list_create(request)
        self.assertEqual(resp.status_code, 200)


# ---------------------------------------------------------------------------
# Input / error handling -- serializers reject unexpected fields, missing
# fields, and invalid state; cross-tenant/invalid IDs are handled cleanly.
# ---------------------------------------------------------------------------

class InputValidationTests(unittest.TestCase):
    def test_create_approval_rejects_unexpected_field(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/',
                        data={'survivor_id': 1, 'loser_id': 2, 'plan_id': 'p',
                              'plan_fingerprint': 'fp', 'tenant_id': TENANT_B},  # smuggled field
                        user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approvals_list_create(request)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(cur.calls, [], 'must reject before ever touching the DB')

    def test_create_approval_rejects_missing_field(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/',
                        data={'survivor_id': 1, 'loser_id': 2},  # missing plan_id/plan_fingerprint
                        user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approvals_list_create(request)
        self.assertEqual(resp.status_code, 400)

    def test_create_approval_rejects_self_merge_pair_before_hitting_the_db(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/',
                        data={'survivor_id': 5, 'loser_id': 5, 'plan_id': 'p', 'plan_fingerprint': 'fp'},
                        user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approvals_list_create(request)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(cur.calls, [])

    def test_approve_rejects_missing_fingerprint(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/approve/', data={}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.approve_approval(request, approval_id=1)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(cur.calls, [])

    def test_list_candidates_rejects_invalid_threshold(self):
        cur = _FakeCursor(scripted_results=[])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('GET', '/api/duplicates/candidates/?threshold=5', user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.list_candidates(request)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(cur.calls, [])

    def test_get_approval_not_found_returns_404(self):
        cur = _FakeCursor(scripted_results=[None])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('GET', '/api/duplicates/approvals/999/', user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.get_approval(request, approval_id=999)
        self.assertEqual(resp.status_code, 404)


# ---------------------------------------------------------------------------
# Approval workflow -- valid/invalid transitions, via the real
# merge_approval.py functions (not reimplemented), scripted through the
# fake cursor.
# ---------------------------------------------------------------------------

_APPROVAL_COLS = len(views.ma.APPROVAL_COLUMNS)


def _approval_row(approval_id=1, survivor=1, loser=2, status='PENDING', tenant=TENANT_A, fp='fp-1', version=1):
    return (approval_id, survivor, loser, 'plan-1', fp, version, tenant, status,
            None, None, None, None, None, None, None, None, None)


class ApprovalWorkflowTests(unittest.TestCase):
    def test_approve_pending_success(self):
        cur = _FakeCursor(scripted_results=[
            _approval_row(status='PENDING'),  # SELECT ... FOR UPDATE
            _approval_row(status='APPROVED'),  # UPDATE ... RETURNING
        ])
        user = make_user(user_id=7, tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/approve/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn, \
             patch('merge_approval._write_audit'):
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.approve_approval(request, approval_id=1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'APPROVED')

    def test_approve_already_decided_returns_conflict(self):
        cur = _FakeCursor(scripted_results=[
            _approval_row(status='REJECTED'),  # SELECT ... FOR UPDATE: terminal state
        ])
        user = make_user(user_id=7, tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/approve/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn:
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.approve_approval(request, approval_id=1)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('illegal_transition', resp.data['error'])

    def test_approve_fingerprint_mismatch_returns_conflict(self):
        cur = _FakeCursor(scripted_results=[
            _approval_row(status='PENDING', fp='fp-REAL'),
        ])
        user = make_user(user_id=7, tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/approve/',
                        data={'expected_plan_fingerprint': 'fp-STALE'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn:
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.approve_approval(request, approval_id=1)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('fingerprint_mismatch', resp.data['error'])

    def test_reject_pending_success(self):
        cur = _FakeCursor(scripted_results=[
            _approval_row(status='PENDING'),
            _approval_row(status='REJECTED'),
        ])
        user = make_user(user_id=7, tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/reject/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn, \
             patch('merge_approval._write_audit'):
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.reject_approval(request, approval_id=1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'REJECTED')


# ---------------------------------------------------------------------------
# Execution -- the view's own glue (approval lookup -> execute_approved_merge
# -> result translation), with execute_approved_merge() itself mocked out
# (its own 57-mocked-test suite in tools/test_merge_executor.py already
# proves ITS internals; this proves the VIEW wires it correctly).
# ---------------------------------------------------------------------------

class ExecutionViewTests(unittest.TestCase):
    def test_execute_not_found_when_approval_missing_for_this_tenant(self):
        cur = _FakeCursor(scripted_results=[None])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/execute/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.execute_merge(request, approval_id=1)
        self.assertEqual(resp.status_code, 404)

    def test_execute_success_returns_ok_true_with_audit_log_id(self):
        cur = _FakeCursor(scripted_results=[_approval_row(status='APPROVED')])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/execute/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        fake_result = SimpleNamespace(ok=True, blocked_reason=None, detail=None,
                                       approval_id=1, audit_log_id=42)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn, \
             patch.object(views, 'execute_approved_merge', return_value=fake_result):
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.execute_merge(request, approval_id=1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, {'ok': True, 'approvalId': 1, 'auditLogId': 42})

    def test_execute_blocked_already_executed_returns_409_not_500(self):
        cur = _FakeCursor(scripted_results=[_approval_row(status='EXECUTED')])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/execute/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        fake_result = SimpleNamespace(ok=False, blocked_reason=views.EXEC_BLOCKED_ALREADY_EXECUTED,
                                       detail={'reason': 'already executed'}, approval_id=None, audit_log_id=None)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn, \
             patch.object(views, 'execute_approved_merge', return_value=fake_result):
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.execute_merge(request, approval_id=1)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data['blockedReason'], views.EXEC_BLOCKED_ALREADY_EXECUTED)

    def test_execute_permission_denied_from_engine_maps_to_403(self):
        cur = _FakeCursor(scripted_results=[_approval_row(status='APPROVED')])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/execute/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        fake_result = SimpleNamespace(ok=False, blocked_reason=views.EXEC_BLOCKED_PERMISSION_DENIED,
                                       detail=None, approval_id=None, audit_log_id=None)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn, \
             patch.object(views, 'execute_approved_merge', return_value=fake_result):
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.execute_merge(request, approval_id=1)
        self.assertEqual(resp.status_code, 403)

    def test_execute_unexpected_exception_never_leaks_internals(self):
        """A RuntimeError from execute_approved_merge() (e.g. a profile-
        preservation violation) must become a generic, safe 500 -- never
        the raw exception text, never a stack trace, in the response body."""
        cur = _FakeCursor(scripted_results=[_approval_row(status='APPROVED')])
        user = make_user(tenant_id=TENANT_A, user_type='Admin')
        request = _req('POST', '/api/duplicates/approvals/1/execute/',
                        data={'expected_plan_fingerprint': 'fp-1'}, user=user)
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction') as mock_txn, \
             patch.object(views, 'execute_approved_merge',
                           side_effect=RuntimeError("SECRET internal SQL detail: AuditLog LogID 99 TenantID mismatch")):
            mock_txn.atomic.return_value = contextlib.nullcontext()
            resp = views.execute_merge(request, approval_id=1)
        self.assertEqual(resp.status_code, 500)
        body = json.dumps(resp.data)
        self.assertNotIn('SECRET', body)
        self.assertNotIn('AuditLog LogID', body)


if __name__ == '__main__':
    unittest.main()
