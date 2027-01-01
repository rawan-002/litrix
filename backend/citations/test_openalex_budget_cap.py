"""
Mocked-network tests for commit aabf788 ("fix: cap paid OpenAlex calls in
citation refresh") -- citations/openalex_client.py's OpenAlexClient.
search_by_title() budget cap, and citations/refresh_hybrid.py's own
additional pre-check around it (the exact call path a real refresh_hybrid.py
run takes via openalex_fetch_one()).

No real network call is ever made in any test here: OpenAlexClient._get()
(the ONLY method that ever touches httpx) is replaced with either a
counting stub or, in the "no real network call" tests, httpx.Client.get
itself is patched -- proving the cap stops execution before it ever
reaches the transport layer, not just before some higher-level wrapper.

Run: cd backend && python citations/test_openalex_budget_cap.py

Does not connect to any database -- pure unit tests, no litrix_mt_test
dependency (listed in the Slice-4-era report only because it was run
alongside the DB-backed suites for one combined report).
"""
import os
import sys
import time
import threading
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor, as_completed

import dotenv
dotenv.load_dotenv = lambda *a, **k: False      # refresh_hybrid loads .env on import

THIS_DIR = os.path.dirname(os.path.abspath(__file__))          # backend/citations/
BACKEND = os.path.dirname(THIS_DIR)                             # backend/
sys.path.insert(0, BACKEND)
sys.path.insert(0, THIS_DIR)

from openalex_client import OpenAlexClient  # noqa: E402
import refresh_hybrid  # noqa: E402


def _paper_row(pid, title):
    """(PaperID, DOI, Title, authors_str, PubYear) -- no DOI, so every
    paper falls straight through to the paid title-search path."""
    return (pid, None, title, "A. Researcher", 2024)


class OpenAlexClientBudgetCapTests(unittest.TestCase):
    """Direct tests of OpenAlexClient.search_by_title()'s own cap."""

    def test_cap_enforced_calls_stop_at_limit(self):
        client = OpenAlexClient(contact_email="test@example.com", search_budget=3)
        with patch.object(OpenAlexClient, "_get", return_value={"results": []}) as mock_get:
            for _ in range(10):
                client.search_by_title("some title")
        self.assertEqual(mock_get.call_count, 3)
        self.assertEqual(client.searches_used, 3)
        self.assertTrue(client.budget_exhausted)

    def test_cap_of_zero_never_calls(self):
        client = OpenAlexClient(contact_email="test@example.com", search_budget=0)
        with patch.object(OpenAlexClient, "_get") as mock_get:
            result = client.search_by_title("x")
        self.assertIsNone(result)
        mock_get.assert_not_called()
        self.assertTrue(client.budget_exhausted)

    def test_unlimited_budget_when_none(self):
        client = OpenAlexClient(contact_email="test@example.com", search_budget=None)
        with patch.object(OpenAlexClient, "_get", return_value={"results": []}) as mock_get:
            for _ in range(20):
                client.search_by_title("x")
        self.assertEqual(mock_get.call_count, 20)
        self.assertFalse(client.budget_exhausted)

    def test_no_real_network_call_once_budget_spent(self):
        """Patches httpx.Client.get directly (the actual transport call,
        not _get) -- proves calls beyond the budget never reach httpx at
        all, not just that some higher wrapper declines to call it."""
        client = OpenAlexClient(contact_email="test@example.com", search_budget=1)
        with patch("httpx.Client.get") as mock_http_get:
            mock_http_get.return_value.status_code = 200
            mock_http_get.return_value.json.return_value = {"results": []}
            client.search_by_title("first")    # within budget -- mocked transport call happens once
            client.search_by_title("second")   # over budget -- must NOT reach httpx at all
            client.search_by_title("third")    # over budget -- must NOT reach httpx at all
        self.assertEqual(mock_http_get.call_count, 1)

    def test_atomicity_under_real_concurrency_pressure(self):
        """Proves the check-then-increment in search_by_title() is genuinely
        atomic (reserves the slot under the lock BEFORE the network call,
        never after) -- not just correct when calls happen to be mocked as
        instantaneous. 20 real OS threads all call search_by_title()
        simultaneously; the mocked transport call sleeps 50ms (time.sleep
        releases the GIL, so these 20 sleeps genuinely overlap), opening a
        real race window during which an unguarded implementation could let
        more than `search_budget` calls through. budget=5 -- if the
        reservation were NOT atomic (e.g. incremented AFTER the network
        call, or checked/incremented without the lock), several of the 20
        threads could each see a stale `searches_used` during that 50ms
        window and all slip through, overshooting 5."""
        def slow_get(url, params=None, retries=5):
            time.sleep(0.05)
            return {"results": []}

        client = OpenAlexClient(contact_email="test@example.com", search_budget=5)
        with patch.object(OpenAlexClient, "_get", side_effect=slow_get) as mock_get:
            threads = [threading.Thread(target=client.search_by_title, args=(f"title {i}",))
                       for i in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(mock_get.call_count, 5)


class RefreshHybridMultiResearcherBudgetTests(unittest.TestCase):
    """refresh_hybrid.openalex_fetch_one() has its OWN pre-check
    (oa_client.searches_used >= oa_client.search_budget) in addition to
    OpenAlexClient.search_by_title()'s internal one -- the exact call path
    a real refresh_hybrid.py run takes, shared across every paper/
    researcher in scope via ONE OpenAlexClient instance."""

    def test_cap_respected_across_multiple_papers_simulating_multiple_researchers(self):
        # 5 distinct papers standing in for papers belonging to several
        # different researchers in one refresh run -- the real script
        # shares ONE OpenAlexClient across its whole pass, regardless of
        # which researcher a paper belongs to.
        client = OpenAlexClient(contact_email="test@example.com", search_budget=2)
        papers = [_paper_row(i, f"A sufficiently long paper title number {i}") for i in range(5)]
        with patch.object(OpenAlexClient, "_get", return_value={"results": []}) as mock_get:
            results = [refresh_hybrid.openalex_fetch_one(p, client) for p in papers]
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(client.searches_used, 2)
        methods = [r[2] for r in results]
        # The first 2 reached the (mocked) real search and found nothing;
        # the remaining 3 never even tried -- blocked by refresh_hybrid's
        # own pre-check before calling search_by_title at all.
        self.assertEqual(methods.count('no_match'), 2)
        self.assertEqual(methods.count('openalex_budget_exhausted'), 3)

    def test_concurrent_multi_worker_refresh_shares_one_budget(self):
        # Exercises the SAME ThreadPoolExecutor pattern main() itself uses
        # (--workers), proving the shared client's lock keeps the cap
        # correct under real concurrency, not just sequential calls.
        client = OpenAlexClient(contact_email="test@example.com", search_budget=10)
        papers = [_paper_row(i, f"A sufficiently long concurrent paper title {i}") for i in range(40)]
        with patch.object(OpenAlexClient, "_get", return_value={"results": []}) as mock_get:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(refresh_hybrid.openalex_fetch_one, p, client) for p in papers]
                [f.result() for f in as_completed(futures)]
        self.assertEqual(mock_get.call_count, 10)
        self.assertEqual(client.searches_used, 10)
        # budget_exhausted is only set when search_by_title() itself
        # rejects an over-budget attempt -- under this fast, mocked,
        # GIL-serialized concurrency, openalex_fetch_one's own pre-check
        # can (and did, observed empirically) filter out every one of the
        # 30 excess calls before any reaches search_by_title at all, so
        # the flag can legitimately stay False even though the cap itself
        # (asserted above: exactly 10 real calls) was fully respected.
        # Not asserted here -- it is not what this test is proving.

    def test_a_budget_of_zero_is_off_not_exhausted(self):
        client = OpenAlexClient(contact_email="test@example.com", search_budget=0)
        with patch.object(OpenAlexClient, "_get") as mock_get:
            result = refresh_hybrid.openalex_fetch_one(_paper_row(1, "A sufficiently long paper title"), client)
        mock_get.assert_not_called()
        self.assertEqual(result[2], 'title_search_off')
        self.assertFalse(client.budget_exhausted)

    def test_no_real_network_call_in_refresh_hybrid_path(self):
        client = OpenAlexClient(contact_email="test@example.com", search_budget=1)
        papers = [_paper_row(i, f"Another sufficiently long title here {i}") for i in range(4)]
        with patch("httpx.Client.get") as mock_http_get:
            mock_http_get.return_value.status_code = 200
            mock_http_get.return_value.json.return_value = {"results": []}
            for p in papers:
                refresh_hybrid.openalex_fetch_one(p, client)
        self.assertEqual(mock_http_get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
