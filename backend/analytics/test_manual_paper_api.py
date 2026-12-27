"""
MOCKED API tests for the manual paper-entry HTTP layer
(manual_paper_views.py / manual_paper_service.py / serializers).

Same convention as analytics/test_duplicate_merge_api.py /
test_tenant_isolation.py: plain unittest, django.db.connection mocked at
module level with a scripted _FakeCursor, RequestFactory for real
HttpRequest objects (DRF requires the real type), SimpleNamespace fake
users, NO real database connection ever opened here.

These tests prove request/response shape, permission enforcement, input
validation, and which SQL text+params a view/service issues -- they do
NOT prove real PostgreSQL behavior (constraints, the uq_paper_doi_normalized
unique index actually firing under a genuine race, locks, real commits).
That would require a real-Postgres integration test, which this repo has
no safe way to run in this sandbox (see the implementation report's
"Tests not executed" section) -- none is included here for that reason.

Run: cd backend && python analytics/test_manual_paper_api.py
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

from analytics import manual_paper_views as views  # noqa: E402
from analytics import manual_paper_service as svc  # noqa: E402
from analytics.test_tenant_isolation import _FakeConnection, _FakeCursor, make_user  # noqa: E402

views.crossref_dates.issue_year = lambda doi: None     # never the network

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


class PermissionTests(unittest.TestCase):
    def test_check_duplicates_rejects_user_without_trigger_sync_permission(self):
        user = make_user(perms=())
        resp = views.check_duplicates(_req('POST', '/api/manual-papers/check-duplicates/',
                                            data={'title': 'Something'}, user=user))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data['error'], 'permission_denied')

    def test_create_paper_rejects_user_without_trigger_sync_permission(self):
        user = make_user(perms=())
        resp = views.create_paper(_req('POST', '/api/manual-papers/', data={'title': 'Something'}, user=user))
        self.assertEqual(resp.status_code, 403)

    def test_anonymous_request_rejected_without_touching_the_db(self):
        rf = RequestFactory()
        request = rf.post('/api/manual-papers/', data=json.dumps({'title': 'X'}), content_type='application/json')
        request.user = SimpleNamespace(is_authenticated=False)
        resp = views.create_paper(request)
        self.assertIn(resp.status_code, (401, 403))


class ValidationTests(unittest.TestCase):
    def test_missing_title_rejected_with_400_and_no_db_call(self):
        user = make_user(perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[])
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.create_paper(_req('POST', '/api/manual-papers/', data={}, user=user))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error'], 'invalid_request')
        self.assertEqual(cur.calls, [])

    def test_blank_title_rejected(self):
        user = make_user(perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[])
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.create_paper(_req('POST', '/api/manual-papers/', data={'title': '   '}, user=user))
        self.assertEqual(resp.status_code, 400)

    def test_unknown_field_rejected_strict_serializer(self):
        user = make_user(perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[])
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.create_paper(_req('POST', '/api/manual-papers/',
                                            data={'title': 'A Valid Title Here', 'tenant_id': 999}, user=user))
        self.assertEqual(resp.status_code, 400)

    def test_invalid_pub_year_rejected(self):
        user = make_user(perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[])
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.create_paper(_req('POST', '/api/manual-papers/',
                                            data={'title': 'A Valid Title Here', 'pub_year': 3000}, user=user))
        self.assertEqual(resp.status_code, 400)


class DoiNormalizationTests(unittest.TestCase):
    def test_doi_with_url_wrapper_normalizes_before_lookup(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[None])  # find_doi_exact_match -> no match
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.check_duplicates(_req(
                'POST', '/api/manual-papers/check-duplicates/',
                data={'title': 'Some Unrelated Title Text', 'doi': 'https://doi.org/10.1000/XYZ123.'},
                user=user,
            ))
        self.assertEqual(resp.status_code, 200)
        sql, params = cur.calls[0]
        self.assertIn('lower(trim("DOI"))', sql)
        self.assertEqual(params[0], TENANT_A)
        self.assertEqual(params[1], '10.1000/xyz123')  # wrapper/trailing dot stripped, lowercased


class DuplicateDetectionTests(unittest.TestCase):
    def test_exact_doi_match_returned_by_check_duplicates(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[(5, 'Existing Paper', 2021)])
        with patch.object(views, 'connection', _FakeConnection(cur)):
            resp = views.check_duplicates(_req(
                'POST', '/api/manual-papers/check-duplicates/',
                data={'title': 'Irrelevant Title For This Check', 'doi': '10.1000/abc'},
                user=user,
            ))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['doiExactMatch']['paperId'], 5)

    def test_title_candidate_found_via_fuzzy_match_blocks_create_without_confirmation(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        title = "Sustainable Learning of Computer Programming Languages"
        existing_rows = [(9, title + " ", None, None, 2020, True, 'Scholar', 0, TENANT_A)]
        cur = _FakeCursor(scripted_results=[existing_rows])
        # import_provenance is mocked here (not just `connection`) because
        # create_paper() calls import_provenance.create_and_commit_import_run()
        # UNCONDITIONALLY, before the duplicate check even runs -- and that
        # function uses django.db.connection DIRECTLY (its own module-level
        # import), never the `views.connection` this test patches, so it
        # would otherwise try to open a REAL database connection, violating
        # this file's own "NO real database connection ever opened here"
        # contract (module docstring).
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'import_provenance'):
            resp = views.create_paper(_req(
                'POST', '/api/manual-papers/', data={'title': title}, user=user,
            ))
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data['error'], 'duplicate_candidates_found')
        self.assertEqual(len(resp.data['titleCandidates']), 1)
        self.assertEqual(resp.data['titleCandidates'][0]['paperId'], 9)

    def test_confirm_despite_duplicates_proceeds_past_title_candidates(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        title = "Sustainable Learning of Computer Programming Languages"
        existing_rows = [(9, title + " ", None, None, 2020, True, 'Scholar', 0, TENANT_A)]
        # find_title_candidates() -> dedup_papers.load_papers_for_tenant()
        # issues 3 queries once `papers` is non-empty (the main SELECT, an
        # Authors join, a first-author join) -- the two `[]` entries are
        # those last two (no linked authors on the fixture row). Then
        # (123,) is the new ResearchPaper's RETURNING "PaperID", and the
        # final (1,) is the RecordID from import_provenance.record_success()'s
        # own INSERT ... RETURNING "RecordID" -- that call runs for real
        # (through manual_paper_service.py's own import_provenance
        # reference, unaffected by patching `views.import_provenance`
        # above) against this SAME shared fake cursor.
        cur = _FakeCursor(scripted_results=[existing_rows, [], [], (123,), (1,)])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction', _NullAtomic()), \
             patch.object(views, 'audit') as mock_audit, \
             patch.object(views, 'import_provenance'), \
             patch.object(views, 'affiliation_auto_verify') as mock_verify:
            resp = views.create_paper(_req(
                'POST', '/api/manual-papers/',
                data={'title': title, 'confirm_despite_duplicates': True}, user=user,
            ))
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['paperId'], 123)
        mock_audit.assert_called_once()
        self.assertEqual(mock_audit.call_args.kwargs['action'], 'paper.manual_create')
        self.assertEqual(mock_audit.call_args.kwargs['target_id'], 123)
        # Phase 3.6, Slice 2: a successful manual create triggers the
        # auto-verify follow-up (via on_commit) with the NEW paper's ID.
        mock_verify.trigger_verify_for_paper.assert_called_once_with(123)

    def test_duplicate_doi_conflict_never_triggers_auto_verify(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[(5, 'Existing Paper', 2021)])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'import_provenance'), \
             patch.object(views, 'affiliation_auto_verify') as mock_verify:
            resp = views.create_paper(_req(
                'POST', '/api/manual-papers/',
                data={'title': 'Some Other Title Long Enough', 'doi': '10.1000/abc'}, user=user,
            ))
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data['error'], 'doi_conflict')
        mock_verify.trigger_verify_for_paper.assert_not_called()

    def test_title_duplicates_found_never_triggers_auto_verify(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        title = "Sustainable Learning of Computer Programming Languages"
        existing_rows = [(9, title + " ", None, None, 2020, True, 'Scholar', 0, TENANT_A)]
        cur = _FakeCursor(scripted_results=[existing_rows])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'import_provenance'), \
             patch.object(views, 'affiliation_auto_verify') as mock_verify:
            resp = views.create_paper(_req(
                'POST', '/api/manual-papers/', data={'title': title}, user=user,
            ))
        self.assertEqual(resp.status_code, 409)
        mock_verify.trigger_verify_for_paper.assert_not_called()


class TenantIsolationTests(unittest.TestCase):
    def test_title_candidate_search_binds_caller_tenant_not_a_client_supplied_value(self):
        user = make_user(tenant_id=TENANT_B, perms=('trigger_sync',))
        cur = _FakeCursor(scripted_results=[[]])
        with patch.object(views, 'connection', _FakeConnection(cur)):
            views.check_duplicates(_req(
                'POST', '/api/manual-papers/check-duplicates/',
                data={'title': 'Some Title Long Enough To Normalize', 'tenant_id': 999999},
                user=user,
            ))
        sql, params = cur.calls[0]
        self.assertIn('"TenantID" = %s', sql)
        self.assertIn(TENANT_B, params)
        self.assertNotIn(999999, params)

    def test_author_user_id_from_another_tenant_is_not_linked(self):
        user = make_user(tenant_id=TENANT_A, perms=('trigger_sync',))
        # 4th entry (1,) is the RecordID returned by import_provenance.
        # record_success()'s own INSERT ... RETURNING "RecordID" (see the
        # identical note above test_confirm_despite_duplicates_proceeds_
        # past_title_candidates).
        cur = _FakeCursor(scripted_results=[[], (123,), None, (1,)])  # no dup, new paper, Users lookup misses, RecordID
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'transaction', _NullAtomic()), \
             patch.object(views, 'audit'), \
             patch.object(views, 'import_provenance'), \
             patch.object(views, 'affiliation_auto_verify'):
            resp = views.create_paper(_req(
                'POST', '/api/manual-papers/',
                data={'title': 'A Title Long Enough To Pass Validation Easily',
                      'authors': [{'name_raw': 'Someone Else', 'user_id': 777}]},
                user=user,
            ))
        self.assertEqual(resp.status_code, 201)
        # Found by content, not position -- import_provenance.record_success()
        # (patched out above via `views.import_provenance`, but still called
        # for real from INSIDE manual_paper_service.py's own unaffected
        # reference) issues further calls after this one.
        insert_authors_call = next(c for c in cur.calls if 'INSERT INTO "Authors"' in c[0])
        sql, params = insert_authors_call
        self.assertIsNone(params[0])  # UserID bound as NULL, not the cross-tenant 777


class _NullAtomic:
    """Stand-in for django.db.transaction when the test never lets a real
    query reach Django's actual default connection -- every real query in
    these tests goes through the FakeCursor instead. atomic() here is a
    plain no-op context manager (it is never asked to roll back in any
    test above; create_manual_paper()'s own exceptions are raised BEFORE
    any write in the blocked-duplicate tests, and the success tests never
    raise)."""
    def atomic(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def set_rollback(self, _):
        pass

    def on_commit(self, func):
        # __exit__ above never reports a rollback in any test that uses
        # this stand-in, so firing immediately is equivalent to the real
        # thing for test purposes.
        func()


if __name__ == '__main__':
    unittest.main()
