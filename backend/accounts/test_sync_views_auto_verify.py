"""
MOCKED tests for Phase 3.6, Slice 3's additions to accounts/sync_views.py:
_maybe_verify_after_scrape() (the ImportRun-by-run-token lookup + the
affiliation_verifier.py --import-run subprocess call) and _run_scraper()'s
wiring of it into SyncJob.Metadata['verification'], plus trigger_sync()'s
own --run-token generation.

Same convention as analytics/test_manual_paper_api.py: plain unittest,
django.db.connection mocked at module level, NO real database connection
ever opened here. subprocess.run is also mocked throughout -- this file
never spawns a real affiliation_verifier.py process.

Run: cd backend && python accounts/test_sync_views_auto_verify.py
"""
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'
import django  # noqa: E402
django.setup()

from accounts import sync_views as views  # noqa: E402
from analytics.test_tenant_isolation import _FakeConnection as _BaseFakeConnection, _FakeCursor  # noqa: E402


class _FakeConnection(_BaseFakeConnection):
    """sync_views.py's own functions call connection.close() directly
    (the house's idle-connection-bracketing pattern -- see
    _maybe_verify_after_scrape()'s own docstring), which the shared
    analytics._FakeConnection fixture doesn't implement (nothing else
    that reuses it needs to). A no-op here is all a mocked test needs."""
    def close(self):
        pass


class MaybeVerifyAfterScrapeTests(unittest.TestCase):
    def test_no_run_token_skips_entirely(self):
        result = views._maybe_verify_after_scrape(None)
        self.assertEqual(result, {'ran': False, 'reason': 'no_run_token'})

    def test_import_run_not_found_for_token(self):
        cur = _FakeCursor([None])  # the run_token lookup's fetchone() -> no row
        with patch.object(views, 'connection', _FakeConnection(cur)):
            result = views._maybe_verify_after_scrape('tok-123')
        self.assertEqual(result, {'ran': False, 'reason': 'import_run_not_found_for_run_token'})

    def test_zero_created_or_updated_records_skips_the_subprocess(self):
        cur = _FakeCursor([(55,), (0,)])  # ImportRunID=55, then COUNT=0
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views.subprocess, 'run') as mock_run:
            result = views._maybe_verify_after_scrape('tok-123')
        self.assertEqual(
            result,
            {'ran': False, 'reason': 'no_created_or_updated_papers', 'import_run_id': 55},
        )
        mock_run.assert_not_called()

    def test_at_least_one_touched_record_runs_the_verifier_subprocess(self):
        cur = _FakeCursor([(55,), (3,)])  # ImportRunID=55, COUNT=3
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views.subprocess, 'run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = views._maybe_verify_after_scrape('tok-123')

        cmd = mock_run.call_args[0][0]
        self.assertEqual(
            cmd,
            ['python', str(views.BACKEND_DIR / 'affiliation_verifier.py'),
             '--apply', '--import-run', '55'],
        )
        self.assertEqual(result, {'ran': True, 'import_run_id': 55, 'returncode': 0})

    def test_a_lookup_exception_is_caught_and_never_raises(self):
        cur = _FakeCursor([])
        cur.execute = MagicMock(side_effect=RuntimeError("DB is on fire"))
        with patch.object(views, 'connection', _FakeConnection(cur)):
            result = views._maybe_verify_after_scrape('tok-123')  # must not raise
        self.assertFalse(result['ran'])
        self.assertIn('lookup_failed', result['reason'])

    def test_subprocess_timeout_is_reported_not_raised(self):
        cur = _FakeCursor([(55,), (1,)])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views.subprocess, 'run') as mock_run:
            mock_run.side_effect = views.subprocess.TimeoutExpired(cmd='x', timeout=1800)
            result = views._maybe_verify_after_scrape('tok-123')  # must not raise
        self.assertEqual(
            result,
            {'ran': True, 'import_run_id': 55, 'returncode': None, 'error': 'timeout'},
        )


class RunScraperVerificationWiringTests(unittest.TestCase):
    """_run_scraper()'s two-phase write (fix, 2026-12-02): the scrape's
    own Status/FinishedAt/ErrorMessage/stdout_tail -- and a 'queued'
    verification placeholder, when applicable -- commit in ONE update
    BEFORE _maybe_verify_after_scrape() is even called, so a SyncJob is
    never held at 'running' for the whole duration of a step that can
    take up to 30 minutes. The verifier's actual result then lands in a
    SEPARATE, later update that touches ONLY Metadata.verification --
    never Status/FinishedAt again."""

    def _run(self, source, returncode, run_token='tok-1', verify_result=None):
        order = []
        cur = _FakeCursor([])
        original_execute = cur.execute

        def tracking_execute(sql, params=None):
            # Only the two Metadata-bearing updates (the scrape's own
            # completed/failed write, and the later verification-only
            # write) -- excludes the very first 'running' status update
            # at the top of _run_scraper(), which has neither Metadata
            # nor jsonb_build_object.
            if 'jsonb_build_object' in sql:
                order.append(('db_update', sql, params))
            return original_execute(sql, params)
        cur.execute = tracking_execute

        def verify_side_effect(token):
            order.append(('verify_call', token))
            return verify_result if verify_result is not None else {
                'ran': True, 'import_run_id': 9, 'returncode': 0,
            }

        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views.subprocess, 'run') as mock_subprocess_run, \
             patch.object(views, '_maybe_verify_after_scrape', side_effect=verify_side_effect) as mock_verify:
            mock_subprocess_run.return_value = MagicMock(
                returncode=returncode, stdout='', stderr='',
            )
            views._run_scraper(1, source, ['irrelevant', 'args'], run_token)
        return cur, mock_verify, order

    def _db_updates(self, cur):
        return [c for c in cur.calls if 'jsonb_build_object' in c[0]]

    def test_scholar_success_writes_completed_status_before_calling_maybe_verify(self):
        cur, mock_verify, order = self._run(
            'scholar', 0, run_token='tok-1',
            verify_result={'ran': True, 'import_run_id': 9, 'returncode': 0},
        )
        mock_verify.assert_called_once_with('tok-1')

        # Call order: first DB update (Status='completed'), THEN the
        # verifier call, THEN the second, verification-only DB update.
        self.assertEqual([step[0] for step in order], ['db_update', 'verify_call', 'db_update'])

        updates = self._db_updates(cur)
        self.assertEqual(len(updates), 2)

        first_sql, first_params = updates[0]
        self.assertIn('"Status"', first_sql)
        self.assertIn('"FinishedAt"', first_sql)
        self.assertEqual(first_params[0], 'completed')
        self.assertEqual(json.loads(first_params[-2]), {'status': 'queued'})

        second_sql, second_params = updates[1]
        self.assertNotIn('"Status"', second_sql)
        self.assertNotIn('"FinishedAt"', second_sql)
        self.assertEqual(
            json.loads(second_params[0]),
            {'ran': True, 'import_run_id': 9, 'returncode': 0},
        )

    def test_orcid_success_calls_maybe_verify_with_two_updates(self):
        cur, mock_verify, order = self._run('orcid', 0, run_token='tok-2')
        mock_verify.assert_called_once_with('tok-2')
        self.assertEqual(len(self._db_updates(cur)), 2)

    def test_manual_success_never_calls_maybe_verify_single_update_only(self):
        cur, mock_verify, order = self._run('manual', 0, run_token='tok-3')
        mock_verify.assert_not_called()
        updates = self._db_updates(cur)
        self.assertEqual(len(updates), 1)
        _, params = updates[0]
        self.assertEqual(params[0], 'completed')
        self.assertEqual(json.loads(params[-2]), {'ran': False, 'reason': 'not_applicable_for_source'})

    def test_failed_scrape_never_calls_maybe_verify_single_update_only(self):
        cur, mock_verify, order = self._run('scholar', 1, run_token='tok-4')
        mock_verify.assert_not_called()
        updates = self._db_updates(cur)
        self.assertEqual(len(updates), 1)
        _, params = updates[0]
        self.assertEqual(params[0], 'failed')
        self.assertEqual(json.loads(params[-2]), {'ran': False, 'reason': 'scrape_did_not_succeed'})

    def test_a_verification_exception_is_caught_and_never_touches_status(self):
        """Even if _maybe_verify_after_scrape somehow raised (it already
        never does), the scrape's own 'completed' status -- already
        committed in the first update -- must never be overwritten."""
        cur = _FakeCursor([])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views.subprocess, 'run') as mock_subprocess_run, \
             patch.object(views, '_maybe_verify_after_scrape', side_effect=RuntimeError("boom")):
            mock_subprocess_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
            views._run_scraper(1, 'scholar', ['irrelevant'], 'tok-5')  # must not raise

        updates = self._db_updates(cur)
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0][1][0], 'completed')  # first update's Status is untouched
        final_verification = json.loads(updates[1][1][0])
        self.assertFalse(final_verification['ran'])
        self.assertIn('unexpected_error', final_verification['reason'])


class TriggerSyncRunTokenTests(unittest.TestCase):
    """trigger_sync() generates one run_token per call and passes it both
    on the scraper's own CLI args (--run-token) and as _run_scraper()'s
    4th positional argument."""

    def _make_user(self, perms=('trigger_sync',), tenant_id=101, user_id=1):
        from types import SimpleNamespace
        return SimpleNamespace(
            is_authenticated=True, is_active=True, tenant_id=tenant_id, user_id=user_id,
            has_litrix_perm=lambda p: p in perms,
        )

    def _req(self, body, user):
        from django.test import RequestFactory
        rf = RequestFactory()
        request = rf.post('/api/auth/sync/trigger/', data=json.dumps(body), content_type='application/json')
        request.user = user
        request._dont_enforce_csrf_checks = True
        return request

    def test_scholar_sync_appends_run_token_and_passes_it_to_run_scraper(self):
        user = self._make_user()
        # Scripted in call order: (1) Scholar_ID/Orcid_ID/FullName_Ar lookup,
        # (2) check_sync_eligibility()'s own query, (3) SyncJob INSERT RETURNING JobID.
        cur = _FakeCursor([
            ('scholar-abc', None, 'Name'),
            (None, 0),  # first_time -> eligible
            (777,),
        ])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'threading') as mock_threading, \
             patch.object(views.uuid, 'uuid4', return_value='fixed-token'):
            resp = views.trigger_sync(self._req({'user_id': 5, 'source': 'scholar'}, user))

        self.assertEqual(resp.status_code, 201)
        mock_threading.Thread.assert_called_once()
        kwargs = mock_threading.Thread.call_args.kwargs
        job_id, source, args, run_token = kwargs['args']
        self.assertEqual(job_id, 777)
        self.assertEqual(source, 'scholar')
        self.assertEqual(run_token, 'fixed-token')
        self.assertIn('--run-token', args)
        self.assertEqual(args[args.index('--run-token') + 1], 'fixed-token')

    def test_manual_sync_also_gets_a_run_token(self):
        user = self._make_user()
        cur = _FakeCursor([
            (None, None, 'Name'),  # no Scholar_ID/Orcid_ID needed for source='manual'
            (None, 0),
            (778,),
        ])
        with patch.object(views, 'connection', _FakeConnection(cur)), \
             patch.object(views, 'threading') as mock_threading, \
             patch.object(views.uuid, 'uuid4', return_value='fixed-token-2'):
            resp = views.trigger_sync(self._req({'user_id': 6, 'source': 'manual'}, user))

        self.assertEqual(resp.status_code, 201)
        kwargs = mock_threading.Thread.call_args.kwargs
        _, source, args, run_token = kwargs['args']
        self.assertEqual(source, 'manual')
        self.assertEqual(run_token, 'fixed-token-2')
        self.assertIn('--run-token', args)


if __name__ == '__main__':
    unittest.main(verbosity=2)
