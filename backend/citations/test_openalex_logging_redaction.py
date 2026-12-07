"""
Security fix (2026-12-07) -- citations/openalex_client.py's OpenAlexClient
puts `api_key`/`mailto` into every request's query string. httpx logs the
full request URL at INFO by default, so anything in the same process that
turns root logging up to INFO (e.g. a stray `logging.basicConfig(level=
INFO)` elsewhere in the process -- affiliation_verifier.py used to do
exactly this at import time, fixed alongside this test) would otherwise
leak both the OpenAlex key and the contact email into whatever captures
that process's stdout/stderr (Render's live log stream for the web
process; a SyncJob.Metadata stdout/stderr tail for a pipeline subprocess).

Proves two things: (1) importing openalex_client pins the "httpx" and
"httpcore" loggers to WARNING, independent of whatever the root logger is
later set to: and (2) with root logging explicitly forced to INFO and a
mocked transport, a real client call never emits the key or email in any
captured log line -- not even an "HTTP Request: ..." line at all, since
it's suppressed at the source, not merely filtered after the fact.

No real network call is ever made: httpx.Client.get is patched.

Run: cd backend && python citations/test_openalex_logging_redaction.py
Does not connect to any database -- pure unit tests, no litrix_mt_test
dependency.
"""
import io
import logging
import os
import sys
import unittest
from unittest.mock import patch

THIS_DIR = os.path.dirname(os.path.abspath(__file__))          # backend/citations/
BACKEND = os.path.dirname(THIS_DIR)                             # backend/
sys.path.insert(0, BACKEND)
sys.path.insert(0, THIS_DIR)

from openalex_client import OpenAlexClient  # noqa: E402

SECRET_API_KEY = "sk-test-super-secret-openalex-key"
SECRET_CONTACT_EMAIL = "secret-contact@example.invalid"


class HttpxLoggingPinnedToWarningTests(unittest.TestCase):
    """Importing the module itself must silence httpx/httpcore, regardless
    of whether anything ever explicitly raises root logging to INFO."""

    def test_httpx_logger_pinned_to_warning(self):
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)

    def test_httpcore_logger_pinned_to_warning(self):
        self.assertEqual(logging.getLogger("httpcore").level, logging.WARNING)


class NoSecretLeakUnderRootInfoLoggingTests(unittest.TestCase):
    """Simulates the exact failure mode this fixes: something else in the
    process (e.g. the old affiliation_verifier.py import-time basicConfig)
    has already turned the root logger up to INFO with a handler attached
    -- httpx/httpcore must still never emit at that level."""

    def _run_with_root_info_capture(self, fn):
        root = logging.getLogger()
        old_level = root.level
        old_handlers = list(root.handlers)
        for h in old_handlers:
            root.removeHandler(h)

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        try:
            fn()
        finally:
            root.removeHandler(handler)
            for h in old_handlers:
                root.addHandler(h)
            root.setLevel(old_level)
        return stream.getvalue()

    def test_lookup_by_doi_never_logs_key_or_email(self):
        client = OpenAlexClient(
            contact_email=SECRET_CONTACT_EMAIL, api_key=SECRET_API_KEY,
        )

        def call():
            with patch("httpx.Client.get") as mock_get:
                mock_get.return_value.status_code = 200
                mock_get.return_value.json.return_value = {"id": "W123"}
                client.lookup_by_doi("10.1234/example")

        output = self._run_with_root_info_capture(call)
        self.assertNotIn(SECRET_API_KEY, output)
        self.assertNotIn(SECRET_CONTACT_EMAIL, output)
        # Not just redacted -- httpx's own request-logging line never
        # appears at all, because its logger is pinned above INFO.
        self.assertNotIn("HTTP Request", output)

    def test_search_by_title_never_logs_key_or_email(self):
        client = OpenAlexClient(
            contact_email=SECRET_CONTACT_EMAIL, api_key=SECRET_API_KEY,
        )

        def call():
            with patch("httpx.Client.get") as mock_get:
                mock_get.return_value.status_code = 200
                mock_get.return_value.json.return_value = {"results": []}
                client.search_by_title("some title")

        output = self._run_with_root_info_capture(call)
        self.assertNotIn(SECRET_API_KEY, output)
        self.assertNotIn(SECRET_CONTACT_EMAIL, output)
        self.assertNotIn("HTTP Request", output)


if __name__ == "__main__":
    unittest.main()
