"""
Tests for the Phase 2 DOI-metadata extensions to lookups/core.py
(_crossref_authors, _openalex_authors, _reconstruct_openalex_abstract,
the extended _paper_from_crossref/_paper_from_openalex, and
paper_metadata_by_doi()'s CrossRef-primary/OpenAlex-enrichment merge).

NO Django import anywhere in this file. core._request_json is monkey-
patched in every test -- no external network request is ever made here.

Run: cd backend && python analytics/lookups/test_doi_metadata.py
"""
import os
import sys
import unittest
from unittest.mock import patch

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from analytics.lookups import core  # noqa: E402


CROSSREF_FULL = {
    "message": {
        "title": ["A Study of Things"],
        "container-title": ["Journal of Examples"],
        "ISSN": ["1234-5678"],
        "publisher": "Example Press",
        "published-print": {"date-parts": [[2024, 3, 1]]},
        "DOI": "10.1000/xyz123",
        "type": "journal-article",
        "abstract": "<jats:p>This is the <jats:italic>abstract</jats:italic> text.</jats:p>",
        "author": [
            {"given": "Jane", "family": "Doe", "ORCID": "https://orcid.org/0000-0001-2345-6789",
             "affiliation": [{"name": "Al-Baha University"}]},
            {"given": "John", "family": "Smith", "affiliation": []},
        ],
    }
}

CROSSREF_NO_ABSTRACT_NO_AUTHORS = {
    "message": {
        "title": ["Bare Paper"],
        "container-title": ["Some Journal"],
        "ISSN": ["9999-0000"],
        "publisher": "Pub Co",
        "issued": {"date-parts": [[2023]]},
        "DOI": "10.1000/bare1",
        "type": "journal-article",
    }
}

OPENALEX_FULL = {
    "primary_location": {"source": {"display_name": "OA Journal", "issn": ["1111-2222"],
                                     "issn_l": "1111-2222", "host_organization_name": "OA Press",
                                     "type": "journal"}},
    "title": "A Study of Things",
    "publication_year": 2024,
    "doi": "https://doi.org/10.1000/xyz123",
    "type": "article",
    "authorships": [
        {"author": {"display_name": "Jane Doe"}, "raw_orcid": "https://orcid.org/0000-0001-2345-6789",
         "institutions": [{"display_name": "Al-Baha University"}]},
        {"author": {"display_name": "John Smith"}, "institutions": []},
    ],
    "abstract_inverted_index": {"This": [0], "is": [1], "an": [2], "abstract": [3]},
}


def _fake_request_json(responses):
    """responses: dict url-substring -> json dict. Returns a function
    suitable for patching core._request_json. Accepts (and ignores) the
    Phase 3.3 `timeout`/`raise_on_transient` kwargs --
    _paper_from_crossref()/_paper_from_openalex() now always pass both
    explicitly, even when the caller (and therefore these tests) never
    overrides either default."""
    def _fn(url, params=None, timeout=None, raise_on_transient=None):
        for key, value in responses.items():
            if key in url:
                return value
        return None
    return _fn


class CrossrefParsingTests(unittest.TestCase):
    def test_extracts_ordered_authors_with_orcid_and_affiliation(self):
        with patch.object(core, "_request_json", _fake_request_json(
                {"api.crossref.org": CROSSREF_FULL})):
            paper = core._paper_from_crossref("10.1000/xyz123")
        self.assertEqual(len(paper["authors"]), 2)
        self.assertEqual(paper["authors"][0]["name"], "Jane Doe")
        self.assertEqual(paper["authors"][0]["orcid"], "0000-0001-2345-6789")
        self.assertEqual(paper["authors"][0]["affiliation"], "Al-Baha University")
        self.assertEqual(paper["authors"][1]["name"], "John Smith")
        self.assertIsNone(paper["authors"][1]["orcid"])
        self.assertIsNone(paper["authors"][1]["affiliation"])

    def test_extracts_and_strips_jats_abstract(self):
        with patch.object(core, "_request_json", _fake_request_json(
                {"api.crossref.org": CROSSREF_FULL})):
            paper = core._paper_from_crossref("10.1000/xyz123")
        self.assertEqual(paper["abstract"], "This is the abstract text.")

    def test_missing_abstract_is_none_not_a_failed_lookup(self):
        with patch.object(core, "_request_json", _fake_request_json(
                {"api.crossref.org": CROSSREF_NO_ABSTRACT_NO_AUTHORS})):
            paper = core._paper_from_crossref("10.1000/bare1")
        self.assertIsNotNone(paper)
        self.assertIsNone(paper["abstract"])
        self.assertEqual(paper["authors"], [])

    def test_malformed_author_entry_is_skipped_not_fatal(self):
        data = {"message": dict(CROSSREF_FULL["message"], author=[
            {"given": "Jane", "family": "Doe"}, "not-a-dict", {"family": ""},
        ])}
        with patch.object(core, "_request_json", _fake_request_json({"api.crossref.org": data})):
            paper = core._paper_from_crossref("10.1000/xyz123")
        self.assertEqual(len(paper["authors"]), 1)
        self.assertEqual(paper["authors"][0]["name"], "Jane Doe")


class OpenAlexParsingTests(unittest.TestCase):
    def test_extracts_ordered_authorships_with_orcid_and_institution(self):
        with patch.object(core, "_request_json", _fake_request_json(
                {"api.openalex.org": OPENALEX_FULL})):
            paper = core._paper_from_openalex("10.1000/xyz123")
        self.assertEqual(len(paper["authors"]), 2)
        self.assertEqual(paper["authors"][0]["name"], "Jane Doe")
        self.assertEqual(paper["authors"][0]["orcid"], "0000-0001-2345-6789")
        self.assertEqual(paper["authors"][0]["affiliation"], "Al-Baha University")

    def test_profile_orcid_is_not_shown_as_a_printed_one(self):
        data = dict(OPENALEX_FULL, authorships=[
            {"author": {"display_name": "Jane Doe", "orcid": "https://orcid.org/0000-0001-2345-6789"}}])
        with patch.object(core, "_request_json", _fake_request_json({"api.openalex.org": data})):
            paper = core._paper_from_openalex("10.1000/xyz123")
        self.assertIsNone(paper["authors"][0]["orcid"])

    def test_falls_back_to_raw_affiliation_strings_when_no_institutions(self):
        data = dict(OPENALEX_FULL, authorships=[
            {"author": {"display_name": "Solo Author"}, "institutions": [],
             "raw_affiliation_strings": ["Some Dept, Some Uni"]},
        ])
        with patch.object(core, "_request_json", _fake_request_json({"api.openalex.org": data})):
            paper = core._paper_from_openalex("10.1000/xyz123")
        self.assertEqual(paper["authors"][0]["affiliation"], "Some Dept, Some Uni")

    def test_reconstructs_abstract_from_inverted_index(self):
        with patch.object(core, "_request_json", _fake_request_json(
                {"api.openalex.org": OPENALEX_FULL})):
            paper = core._paper_from_openalex("10.1000/xyz123")
        self.assertEqual(paper["abstract"], "This is an abstract")

    def test_missing_inverted_index_gives_none(self):
        data = dict(OPENALEX_FULL)
        data.pop("abstract_inverted_index")
        with patch.object(core, "_request_json", _fake_request_json({"api.openalex.org": data})):
            paper = core._paper_from_openalex("10.1000/xyz123")
        self.assertIsNone(paper["abstract"])

    def test_malformed_inverted_index_gives_none_not_garbage(self):
        for bad_index in ({"word": "not-a-list"}, {"word": [-1]}, {"word": ["x"]}, "not-a-dict", {}):
            self.assertIsNone(core._reconstruct_openalex_abstract(bad_index))

    def test_inverted_index_handles_repeated_words(self):
        idx = {"the": [0, 3], "cat": [1], "sat": [2]}
        self.assertEqual(core._reconstruct_openalex_abstract(idx), "the cat sat the")


class FallbackAndEnrichmentTests(unittest.TestCase):
    def test_crossref_primary_used_when_complete(self):
        with patch.object(core, "_request_json", _fake_request_json({
                "api.crossref.org": CROSSREF_FULL, "api.openalex.org": OPENALEX_FULL})):
            paper = core.paper_metadata_by_doi("10.1000/xyz123")
        self.assertEqual(paper["source"], "CrossRef")
        # CrossRef already had an abstract -- OpenAlex must never be
        # queried at all when nothing is missing.
        with patch.object(core, "_paper_from_openalex") as mock_openalex:
            with patch.object(core, "_request_json", _fake_request_json(
                    {"api.crossref.org": CROSSREF_FULL})):
                core.paper_metadata_by_doi("10.1000/xyz123")
            mock_openalex.assert_not_called()

    def test_openalex_enriches_missing_abstract_without_overwriting_present_fields(self):
        with patch.object(core, "_request_json", _fake_request_json({
                "api.crossref.org": CROSSREF_NO_ABSTRACT_NO_AUTHORS,
                "api.openalex.org": OPENALEX_FULL})):
            paper = core.paper_metadata_by_doi("10.1000/bare1")
        # journal/publisher/doi came from CrossRef (primary) and must be
        # untouched even though OpenAlex was also queried for enrichment.
        self.assertEqual(paper["journal"], "Some Journal")
        self.assertEqual(paper["publisher"], "Pub Co")
        self.assertEqual(paper["field_sources"]["journal"], "CrossRef")
        # abstract/authors were missing from CrossRef -- filled from OpenAlex.
        self.assertEqual(paper["abstract"], "This is an abstract")
        self.assertEqual(paper["field_sources"]["abstract"], "OpenAlex")
        self.assertEqual(len(paper["authors"]), 2)
        self.assertEqual(paper["field_sources"]["authors"], "OpenAlex")

    def test_full_openalex_fallback_when_crossref_has_no_hit(self):
        with patch.object(core, "_request_json", _fake_request_json(
                {"api.openalex.org": OPENALEX_FULL})):
            paper = core.paper_metadata_by_doi("10.1000/xyz123")
        self.assertEqual(paper["source"], "OpenAlex")
        self.assertEqual(paper["field_sources"]["journal"], "OpenAlex")

    def test_returns_none_when_neither_provider_hits(self):
        with patch.object(core, "_request_json", _fake_request_json({})):
            paper = core.paper_metadata_by_doi("10.1000/nonexistent")
        self.assertIsNone(paper)

    def test_empty_authors_list_is_treated_as_missing_for_enrichment(self):
        """A paper whose CrossRef authors list is genuinely empty ([])
        must still be eligible for OpenAlex author enrichment -- an empty
        list must never be mistaken for 'CrossRef already provided this'."""
        self.assertFalse(core._has_value([]))
        self.assertFalse(core._has_value(None))
        self.assertFalse(core._has_value(""))
        self.assertTrue(core._has_value("x"))
        self.assertTrue(core._has_value(["x"]))
        self.assertTrue(core._has_value(0))  # a real year of 0 (edge case) must count as present


class DoiNormalizationEdgeCaseTests(unittest.TestCase):
    """doi_value()/is_doi() -- lookups/core.py's own light-weight helpers,
    distinct from doi_pipeline.normalize.normalize_doi() but exercised
    here because paper_metadata_by_doi()'s callers build the request URL
    from doi_value()'s output."""

    def test_doi_value_strips_doi_org_prefix(self):
        self.assertEqual(core.doi_value("https://doi.org/10.1000/xyz123"), "10.1000/xyz123")

    def test_doi_value_strips_trailing_punctuation(self):
        self.assertEqual(core.doi_value("10.1000/xyz123)."), "10.1000/xyz123")

    def test_doi_value_handles_empty_and_none(self):
        self.assertEqual(core.doi_value(""), "")
        self.assertEqual(core.doi_value(None), "")

    def test_is_doi_recognizes_bare_and_prefixed_forms(self):
        self.assertTrue(core.is_doi("10.1000/xyz123"))
        self.assertTrue(core.is_doi("https://doi.org/10.1000/xyz123"))
        self.assertFalse(core.is_doi("not a doi"))
        self.assertFalse(core.is_doi(""))


class _FakeResponse:
    """Minimal stand-in for requests.Response -- just status_code,
    headers, and .json()."""
    def __init__(self, status_code, json_data=None, headers=None):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}

    def json(self):
        if self._json_data is None:
            raise ValueError("no body")
        return self._json_data


class _ScriptedSession:
    """Stand-in for requests.Session -- .get(url, ...) returns, or
    raises, a scripted outcome keyed by a substring of the URL (so
    "api.crossref.org" vs "api.openalex.org" picks the right one,
    mirroring _fake_request_json()'s own dispatch convention above).
    An outcome that is an Exception INSTANCE is raised; anything else is
    returned as the response."""
    def __init__(self, outcomes):
        self._outcomes = outcomes

    def get(self, url, params=None, timeout=None):
        for key, outcome in self._outcomes.items():
            if key in url:
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
        raise AssertionError(f"_ScriptedSession: no scripted outcome for {url}")


class ProviderFallbackTests(unittest.TestCase):
    """Phase 3.3 follow-up correction: paper_metadata_by_doi() must call
    CrossRef and OpenAlex INDEPENDENTLY, mocking the actual HTTP session
    (not _request_json() directly) so _request_json()'s own real
    429/5xx/timeout -> ProviderTransientError translation is exercised
    end-to-end, exactly as a real network failure would trigger it. No
    network call is ever made -- core._get_session() is replaced with a
    _ScriptedSession, and core._rate_limit() is patched to a no-op
    (irrelevant to what's under test here, and would otherwise add up to
    1s of real sleep across these tests)."""

    def _run(self, outcomes, doi="10.1000/xyz123"):
        with patch.object(core, "_rate_limit", lambda: None), \
             patch.object(core, "_get_session", return_value=_ScriptedSession(outcomes)):
            return core.paper_metadata_by_doi(doi)

    def test_crossref_timeout_openalex_ok_returns_openalex_data(self):
        result = self._run({
            "api.crossref.org": requests.Timeout("timed out"),
            "api.openalex.org": _FakeResponse(200, OPENALEX_FULL),
        })
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "OpenAlex")

    def test_crossref_ok_openalex_gapfill_timeout_returns_crossref_data_no_raise(self):
        # CROSSREF_NO_ABSTRACT_NO_AUTHORS has no abstract/authors, so the
        # gap-fill OpenAlex call actually happens (and then fails).
        result = self._run({
            "api.crossref.org": _FakeResponse(200, CROSSREF_NO_ABSTRACT_NO_AUTHORS),
            "api.openalex.org": requests.Timeout("timed out"),
        }, doi="10.1000/bare1")
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "CrossRef")
        self.assertEqual(result["paper_title"], "Bare Paper")

    def test_both_429_raises_transient_with_larger_retry_after(self):
        with self.assertRaises(core.ProviderTransientError) as ctx:
            self._run({
                "api.crossref.org": _FakeResponse(429, headers={"Retry-After": "5"}),
                "api.openalex.org": _FakeResponse(429, headers={"Retry-After": "12"}),
            })
        self.assertEqual(ctx.exception.retry_after, 12)

    def test_crossref_5xx_openalex_404_raises_transient(self):
        with self.assertRaises(core.ProviderTransientError):
            self._run({
                "api.crossref.org": _FakeResponse(503),
                "api.openalex.org": _FakeResponse(404),
            })

    def test_both_404_returns_none_not_found_no_raise(self):
        result = self._run({
            "api.crossref.org": _FakeResponse(404),
            "api.openalex.org": _FakeResponse(404),
        })
        self.assertIsNone(result)

    def test_retry_after_missing_or_unparseable_falls_back_to_none(self):
        with self.assertRaises(core.ProviderTransientError) as ctx:
            self._run({
                "api.crossref.org": _FakeResponse(429, headers={"Retry-After": "not-a-number"}),
                "api.openalex.org": _FakeResponse(503),  # no Retry-After at all
            })
        self.assertIsNone(ctx.exception.retry_after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
