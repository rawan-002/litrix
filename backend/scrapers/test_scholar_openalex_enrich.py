"""
Mocked-network tests for commit 980b4ea ("Route scholar.py OpenAlex calls
through shared OpenAlexClient") -- scrapers/scholar.py's openalex_enrich().

Writes the exact test coverage that commit's own message describes but
never persisted anywhere in the repo (confirmed this phase, by exhaustive
search, that no such file existed before now): match success, the
last-name guard rejection case, the short-title short-circuit, and budget
enforcement.

No real network call is made in any test: OpenAlexClient._get() (the
ONLY method that ever touches httpx) is patched at the class level, so it
intercepts scholar.py's own module-level _oa_client singleton too.

Run: cd backend && python scrapers/test_scholar_openalex_enrich.py

Does not connect to any database. Importing scholar.py itself reads
SERP_API_KEY from .env (its own long-standing, pre-existing behavior,
confirmed already safe/working in this environment by the existing
analytics/tests/test_import_provenance_scholar*.py files) -- this test
file does not read .env itself and makes no network/DB connection of its
own.
"""
import os
import sys
import unittest
from unittest.mock import patch

THIS_DIR = os.path.dirname(os.path.abspath(__file__))          # backend/scrapers/
BACKEND = os.path.dirname(THIS_DIR)                              # backend/
sys.path.insert(0, BACKEND)
sys.path.insert(0, THIS_DIR)

import scholar  # noqa: E402 -- backend/scrapers/scholar.py
from openalex_client import OpenAlexClient  # noqa: E402 -- same class scholar._oa_client is an instance of


def fake_oa_result(title, author_display_names, doi="10.1234/example",
                    journal_name="Some Journal", issn="1234-5678"):
    """One OpenAlex `works` search-result candidate, shaped exactly as
    openalex_enrich() reads it."""
    return {
        "title": title,
        "doi": f"https://doi.org/{doi}",
        "authorships": [{"author": {"display_name": n}} for n in author_display_names],
        "primary_location": {"source": {"display_name": journal_name, "issn_l": issn}},
    }


class OpenalexEnrichTests(unittest.TestCase):

    def test_match_success_returns_doi_journal_issn(self):
        title = "A sufficiently long and distinctive paper title for testing"
        scholar_authors = "J Smith, A Researcher"  # lastnames extracted: smith, researcher
        candidate = fake_oa_result(title, ["J. Smith", "A. Researcher"])
        with patch.object(OpenAlexClient, "_get", return_value={"results": [candidate]}) as mock_get:
            result = scholar.openalex_enrich(title, scholar_authors)
        self.assertEqual(result, ("10.1234/example", "Some Journal", "1234-5678"))
        mock_get.assert_called_once()

    def test_lastname_guard_rejects_title_match_with_wrong_authors(self):
        # Title matches exactly, but NONE of the OpenAlex candidate's
        # authors share a lastname with the Scholar-side authors -- the
        # anti-misattribution guard must reject it rather than accept a
        # same-titled paper by different people.
        title = "A sufficiently long and distinctive paper title for testing"
        scholar_authors = "J Smith, A Researcher"  # lastnames: smith, researcher
        candidate = fake_oa_result(title, ["K. Johnson", "L. Williams"])  # no overlap
        with patch.object(OpenAlexClient, "_get", return_value={"results": [candidate]}):
            result = scholar.openalex_enrich(title, scholar_authors)
        self.assertEqual(result, (None, None, None))

    def test_short_title_short_circuits_with_no_network_call(self):
        with patch.object(OpenAlexClient, "_get") as mock_get:
            result = scholar.openalex_enrich("Too short", "J Smith")
        self.assertEqual(result, (None, None, None))
        mock_get.assert_not_called()

    def test_budget_enforcement_stops_calls_at_limit(self):
        # scholar.py's own module-level singleton has a hardcoded
        # search_budget=300 -- swapped out here for a small one for the
        # duration of this test only, then restored, so it can never leak
        # into any other test run in this same process.
        original_client = scholar._oa_client
        scholar._oa_client = OpenAlexClient(contact_email="test@example.com", search_budget=2)
        try:
            titles = [f"A sufficiently long distinctive title number {i} for budget test"
                      for i in range(5)]
            with patch.object(OpenAlexClient, "_get", return_value={"results": []}) as mock_get:
                for t in titles:
                    scholar.openalex_enrich(t, "J Smith")
            self.assertEqual(mock_get.call_count, 2)
            self.assertEqual(scholar._oa_client.searches_used, 2)
            self.assertTrue(scholar._oa_client.budget_exhausted)
        finally:
            scholar._oa_client = original_client


if __name__ == "__main__":
    unittest.main()
