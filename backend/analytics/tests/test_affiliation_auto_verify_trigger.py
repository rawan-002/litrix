# Phase 3.6, Slice 2 -- affiliation_auto_verify.py's own trigger logic:
# the thread/subprocess shape, the connection.close() bracketing, and
# that nothing it does can ever raise back into a caller (it is always
# invoked from inside transaction.on_commit(), where an escaping
# exception must never propagate -- see the module's own docstring).
#
# Pure unit tests (mocked subprocess/threading/connection -- no real DB,
# no real subprocess spawned). The integration with the two real call
# sites (manual_paper_views.create_paper, paper_submission_views.
# approve_submission) is covered separately against the real test DB in
# test_affiliation_auto_verify_integration.py.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_affiliation_auto_verify_trigger.py
#
# Not discovered by Django's own test runner (every table touched
# elsewhere in this app is managed=False, same convention as every
# sibling file here) -- run directly with `python`, not `manage.py test`
# or `pytest`.
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from analytics import affiliation_auto_verify as av  # noqa: E402


class TriggerStartsDaemonThreadTests(unittest.TestCase):
    def test_starts_daemon_thread_targeting_run_verify_for_paper(self):
        with patch.object(av, 'threading') as mock_threading:
            mock_thread = MagicMock()
            mock_threading.Thread.return_value = mock_thread

            av.trigger_verify_for_paper(42)

            mock_threading.Thread.assert_called_once_with(
                target=av._run_verify_for_paper, args=(42,), daemon=True,
            )
            mock_thread.start.assert_called_once()

    def test_a_failure_to_start_the_thread_never_raises(self):
        with patch.object(av, 'threading') as mock_threading:
            mock_threading.Thread.side_effect = RuntimeError("can't start new thread")
            # Must not raise -- this is called from inside
            # transaction.on_commit(), where an escaping exception must
            # never propagate.
            av.trigger_verify_for_paper(42)


class RunVerifyForPaperSubprocessShapeTests(unittest.TestCase):
    def test_invokes_the_verifier_script_with_apply_and_paper_id(self):
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
            av._run_verify_for_paper(99)

            cmd, kwargs = mock_run.call_args[0][0], mock_run.call_args[1]
            self.assertEqual(
                cmd,
                ['python', str(av.VERIFIER_SCRIPT), '--apply', '--paper-id', '99'],
            )
            self.assertEqual(kwargs['timeout'], av.VERIFY_TIMEOUT_SECONDS)
            self.assertEqual(kwargs['cwd'], str(av.PROJECT_ROOT))
            self.assertEqual(kwargs['env'].get('PYTHONIOENCODING'), 'utf-8')

    def test_closes_connection_before_and_after_the_subprocess_call(self):
        with patch.object(av, 'connection') as mock_connection, \
             patch.object(av.subprocess, 'run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
            av._run_verify_for_paper(1)
            self.assertEqual(mock_connection.close.call_count, 2)

    def test_timeout_is_logged_and_swallowed_not_raised(self):
        with patch.object(av, 'connection') as mock_connection, \
             patch.object(av.subprocess, 'run') as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(cmd='x', timeout=180)
            av._run_verify_for_paper(1)  # must not raise
            # The finally-block close still runs even on the timeout path.
            self.assertEqual(mock_connection.close.call_count, 2)

    def test_a_generic_subprocess_failure_is_swallowed_not_raised(self):
        with patch.object(av, 'connection') as mock_connection, \
             patch.object(av.subprocess, 'run') as mock_run:
            mock_run.side_effect = RuntimeError("boom")
            av._run_verify_for_paper(1)  # must not raise
            self.assertEqual(mock_connection.close.call_count, 2)


class NonZeroReturncodeLoggingTests(unittest.TestCase):
    """A completed-but-failed verifier run (returncode != 0) logs a
    warning with the PaperID, the returncode, and the last ~20 lines of
    both streams -- never the env dict, never raised."""

    def test_nonzero_returncode_logs_warning_with_paperid_returncode_and_tails(self):
        stderr_lines = [f"line {i}" for i in range(1, 31)]  # 30 lines, only tail 20 expected
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run, \
             patch.object(av, 'logger') as mock_logger:
            mock_run.return_value = MagicMock(
                returncode=1, stdout='some stdout output',
                stderr='\n'.join(stderr_lines),
            )
            av._run_verify_for_paper(7)  # must not raise

            mock_logger.warning.assert_called_once()
            args = mock_logger.warning.call_args[0]
            # First positional arg is the format string, rest are the %-args.
            formatted = args[0] % args[1:]
            self.assertIn('7', formatted)          # PaperID
            self.assertIn('1', formatted)           # returncode
            self.assertIn('line 30', formatted)     # last line kept
            self.assertNotIn('line 5', formatted)   # line 5 of 30 is outside the tail(20)
            self.assertIn('some stdout output', formatted)
            mock_logger.info.assert_not_called()

    def test_nonzero_returncode_never_logs_the_env_dict(self):
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run, \
             patch.object(av, 'logger') as mock_logger, \
             patch.dict(os.environ, {'OPENALEX_API_KEY': 'super-secret-key-value'}):
            mock_run.return_value = MagicMock(returncode=1, stdout='', stderr='boom')
            av._run_verify_for_paper(7)

            args = mock_logger.warning.call_args[0]
            formatted = args[0] % args[1:]
            self.assertNotIn('super-secret-key-value', formatted)


class ZeroReturncodeVerdictExtractionTests(unittest.TestCase):
    """A completed, successful run (returncode == 0) logs an info line
    with the PaperID and, when present, the single verdict line
    affiliation_verifier.py itself logs per paper -- else "completed"."""

    def test_verified_albaha_verdict_line_is_extracted_and_logged(self):
        stderr = "12:00:01 [INFO]   ✓ VERIFIED Al-Baha via OpenAlex"
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run, \
             patch.object(av, 'logger') as mock_logger:
            mock_run.return_value = MagicMock(returncode=0, stdout='', stderr=stderr)
            av._run_verify_for_paper(5)

            mock_logger.info.assert_called_once()
            args = mock_logger.info.call_args[0]
            formatted = args[0] % args[1:]
            self.assertIn('VERIFIED Al-Baha via OpenAlex', formatted)
            mock_logger.warning.assert_not_called()

    def test_not_albaha_verdict_line_is_extracted(self):
        stderr = "12:00:01 [INFO]   ✗ NOT Al-Baha via Crossref"
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run, \
             patch.object(av, 'logger') as mock_logger:
            mock_run.return_value = MagicMock(returncode=0, stdout='', stderr=stderr)
            av._run_verify_for_paper(5)

            formatted = mock_logger.info.call_args[0][0] % mock_logger.info.call_args[0][1:]
            self.assertIn('NOT Al-Baha via Crossref', formatted)

    def test_pending_verdict_line_is_extracted(self):
        stderr = "12:00:01 [WARNING]   ? PENDING (no authoritative tier)"
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run, \
             patch.object(av, 'logger') as mock_logger:
            mock_run.return_value = MagicMock(returncode=0, stdout='', stderr=stderr)
            av._run_verify_for_paper(5)

            formatted = mock_logger.info.call_args[0][0] % mock_logger.info.call_args[0][1:]
            self.assertIn('PENDING (no authoritative tier)', formatted)

    def test_no_verdict_line_found_falls_back_to_completed(self):
        with patch.object(av, 'connection'), \
             patch.object(av.subprocess, 'run') as mock_run, \
             patch.object(av, 'logger') as mock_logger:
            mock_run.return_value = MagicMock(
                returncode=0, stdout='Nothing to do. Run with --report to see current state.', stderr='',
            )
            av._run_verify_for_paper(5)

            formatted = mock_logger.info.call_args[0][0] % mock_logger.info.call_args[0][1:]
            self.assertIn('completed', formatted)


class ExtractVerdictLineHelperTests(unittest.TestCase):
    def test_checks_stdout_before_stderr(self):
        line = av._extract_verdict_line('  ✓ VERIFIED Al-Baha via Scholar', '  ✗ NOT Al-Baha via Crossref')
        self.assertIn('VERIFIED Al-Baha via Scholar', line)

    def test_returns_none_when_neither_stream_has_a_marker(self):
        self.assertIsNone(av._extract_verdict_line('nothing here', 'nor here'))

    def test_tolerates_none_inputs(self):
        self.assertIsNone(av._extract_verdict_line(None, None))


if __name__ == '__main__':
    unittest.main(verbosity=2)
