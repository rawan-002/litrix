"""Phase 3.4 Slice 2 -- mocked tests for affiliation_institution_crosscheck.py:
DOI/title+year matching, Al-Baha authorship evidence classification, the
read-only DB session guard, OpenAlex cursor paging, and cache reuse.

No network, no DB. DATABASE_URL is set to a dummy DSN BEFORE importing the
module under test -- it transitively imports affiliation_verifier, which
needs this set to take its DATABASE_URL branch and never call
django.setup() (same hard requirement as the rest of this phase).

Run: cd backend && python -m unittest test_affiliation_institution_crosscheck -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault('DATABASE_URL', 'postgresql://test@[::1]:5433/litrix_mt_test')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import affiliation_institution_crosscheck as aic  # noqa: E402


class DoiNormalizationTests(unittest.TestCase):
    def test_strips_https_prefix_and_lowercases(self):
        self.assertEqual(aic.normalize_doi('https://doi.org/10.1/ABC'), '10.1/abc')

    def test_strips_bare_doi_prefix(self):
        self.assertEqual(aic.normalize_doi('doi:10.1/ABC'), '10.1/abc')

    def test_none_and_empty(self):
        self.assertIsNone(aic.normalize_doi(None))
        self.assertIsNone(aic.normalize_doi(''))


class DoiMatchTests(unittest.TestCase):
    def test_doi_match_in_index(self):
        papers = [{'PaperID': 1, 'DOI': 'https://doi.org/10.1/X', 'Title': 'T', 'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': 'https://doi.org/10.1/X', 'title': 'Something else', 'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertEqual(match_type, 'doi')
        self.assertEqual(rows[0]['PaperID'], 1)

    def test_no_doi_match_when_doi_differs(self):
        papers = [{'PaperID': 1, 'DOI': '10.1/X', 'Title': 'T', 'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': '10.1/Y', 'title': 'T', 'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertIsNone(match_type)


class TitleYearMatchTests(unittest.TestCase):
    def test_title_match_within_year_tolerance(self):
        papers = [{'PaperID': 2, 'DOI': None, 'Title': 'Deep Learning Methods for X Problems',
                  'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'Deep Learning Methods for X Problems',
               'publication_year': 2025}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertEqual(match_type, 'title')
        self.assertEqual(rows[0]['PaperID'], 2)

    def test_title_match_rejected_outside_year_tolerance(self):
        papers = [{'PaperID': 3, 'DOI': None, 'Title': 'Deep Learning Methods for X Problems',
                  'PubYear': 2020}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'Deep Learning Methods for X Problems',
               'publication_year': 2025}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertIsNone(match_type)
        self.assertEqual(rows, [])

    def test_title_mismatch_never_matches(self):
        papers = [{'PaperID': 5, 'DOI': None, 'Title': 'Deep Learning Methods for X Problems',
                  'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'A Totally Different Subject Matter Entirely',
               'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertIsNone(match_type)

    def test_doi_present_never_falls_back_to_title(self):
        # A ResearchPaper row that HAS a DOI is indexed by DOI only (never
        # placed in the title index) -- a work with no doi can never match
        # it via title, even with an identical title.
        papers = [{'PaperID': 4, 'DOI': '10.1/has-doi', 'Title': 'Shared Title', 'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'Shared Title', 'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertIsNone(match_type)

    def test_short_title_never_title_matched_on_paper_side(self):
        # "Editorial" normalizes to a single token -- below
        # MIN_TITLE_TOKENS, so it's never placed in the title index at all.
        papers = [{'PaperID': 6, 'DOI': None, 'Title': 'Editorial', 'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'Editorial', 'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertIsNone(match_type)
        self.assertEqual(title_index, {})

    def test_short_title_never_title_matched_on_work_side(self):
        # A long, otherwise-matching paper title shouldn't be reachable by
        # a short OpenAlex work title (same token-count floor on both
        # sides), even though equal-length token sets couldn't actually
        # collide here -- this documents the explicit guard on the work
        # side too.
        papers = [{'PaperID': 7, 'DOI': None,
                  'Title': 'A Comprehensive Study of Something Important', 'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'Preface', 'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertIsNone(match_type)

    def test_long_title_still_matches(self):
        papers = [{'PaperID': 8, 'DOI': None,
                  'Title': 'A Comprehensive Study of Deep Learning Methods', 'PubYear': 2024}]
        doi_index, title_index = aic.build_indexes(papers)
        work = {'doi': None, 'title': 'A Comprehensive Study of Deep Learning Methods',
               'publication_year': 2024}
        match_type, rows = aic.match_work_to_papers(work, doi_index, title_index)
        self.assertEqual(match_type, 'title')
        self.assertEqual(rows[0]['PaperID'], 8)


class NoDoiEmptyTitleTokensTests(unittest.TestCase):
    """count_no_doi_empty_title_tokens(): papers with no DOI whose
    normalized title has ZERO tokens (e.g. Arabic-only titles --
    title_tokens keeps only Latin/digit tokens) -- outside title matching's
    reach regardless of MIN_TITLE_TOKENS."""

    def test_counts_no_doi_arabic_only_title(self):
        papers = [{'PaperID': 1, 'DOI': None, 'Title': 'دراسة في التعليم العالي'}]
        self.assertEqual(aic.count_no_doi_empty_title_tokens(papers), 1)

    def test_does_not_count_rows_with_a_doi(self):
        # Even with an empty-token title, a DOI means it's never routed
        # through title matching at all -- not counted as "unreachable".
        papers = [{'PaperID': 2, 'DOI': '10.1/x', 'Title': 'دراسة في التعليم العالي'}]
        self.assertEqual(aic.count_no_doi_empty_title_tokens(papers), 0)

    def test_does_not_count_short_but_nonempty_english_title(self):
        # "Editorial" has a non-empty (if short) token set -- it's
        # unreachable for a DIFFERENT reason (MIN_TITLE_TOKENS), not counted
        # here.
        papers = [{'PaperID': 3, 'DOI': None, 'Title': 'Editorial'}]
        self.assertEqual(aic.count_no_doi_empty_title_tokens(papers), 0)

    def test_counts_missing_title_too(self):
        # No title at all also normalizes to an empty token set -- same
        # "unreachable for title matching" bucket as an Arabic-only title.
        papers = [{'PaperID': 4, 'DOI': None, 'Title': None}]
        self.assertEqual(aic.count_no_doi_empty_title_tokens(papers), 1)

    def test_mixed_set_counts_only_matching_rows(self):
        papers = [
            {'PaperID': 1, 'DOI': None, 'Title': 'دراسة في التعليم العالي'},
            {'PaperID': 2, 'DOI': '10.1/x', 'Title': 'دراسة أخرى'},
            {'PaperID': 3, 'DOI': None, 'Title': 'A Normal English Title Here'},
        ]
        self.assertEqual(aic.count_no_doi_empty_title_tokens(papers), 1)


class AlbahaAuthorshipEvidenceTests(unittest.TestCase):
    def test_raw_string_evidence(self):
        work = {'authorships': [{
            'author': {'display_name': 'Jane Doe'},
            'institutions': [{'id': 'https://openalex.org/I52207611',
                              'ror': 'https://ror.org/0403jak37'}],
            'raw_affiliation_strings': ['Al-Baha University, Saudi Arabia'],
        }]}
        evidence = aic.extract_albaha_authorship_evidence(work)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['evidence'], 'raw-string')
        self.assertEqual(evidence[0]['author'], 'Jane Doe')

    def test_institution_only_evidence(self):
        work = {'authorships': [{
            'author': {'display_name': 'Jane Doe'},
            'institutions': [{'id': 'https://openalex.org/I52207611'}],
            'raw_affiliation_strings': ['Some unrelated text with no Al-Baha mention'],
        }]}
        evidence = aic.extract_albaha_authorship_evidence(work)
        self.assertEqual(evidence[0]['evidence'], 'institution-only')
        self.assertIsNone(evidence[0]['matched_raw_affiliation'])

    def test_ror_only_match_also_counts(self):
        work = {'authorships': [{
            'author': {'display_name': 'Jane Doe'},
            'institutions': [{'id': 'https://openalex.org/I999999',
                              'ror': 'https://ror.org/0403jak37'}],
            'raw_affiliation_strings': [],
        }]}
        evidence = aic.extract_albaha_authorship_evidence(work)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['evidence'], 'institution-only')

    def test_non_albaha_author_excluded(self):
        work = {'authorships': [{
            'author': {'display_name': 'John Smith'},
            'institutions': [{'id': 'https://openalex.org/I999999'}],
            'raw_affiliation_strings': [],
        }]}
        evidence = aic.extract_albaha_authorship_evidence(work)
        self.assertEqual(evidence, [])


class VerificationStatusCategoryTests(unittest.TestCase):
    def test_true(self):
        self.assertEqual(aic.verification_status_category({'AffiliationVerified': True}), 'TRUE')

    def test_false(self):
        self.assertEqual(aic.verification_status_category({'AffiliationVerified': False}), 'FALSE')

    def test_null_pending(self):
        row = {'AffiliationVerified': None, 'VerificationSource': 'pending-review'}
        self.assertEqual(aic.verification_status_category(row), 'NULL-pending')

    def test_null_never(self):
        row = {'AffiliationVerified': None, 'VerificationSource': None}
        self.assertEqual(aic.verification_status_category(row), 'NULL-never')


class ReadOnlySessionTests(unittest.TestCase):
    def test_sets_transaction_read_only_before_select_and_never_commits(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        aic.fetch_research_papers(mock_conn)
        first_call_sql = mock_cur.execute.call_args_list[0][0][0]
        self.assertEqual(first_call_sql, 'SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY')
        mock_conn.rollback.assert_called_once()
        mock_conn.commit.assert_not_called()


def _page(status_code=200, json_data=None, text=''):
    m = MagicMock()
    m.status_code = status_code
    m.json.return_value = json_data or {}
    m.text = text
    if status_code < 400:
        m.raise_for_status.side_effect = None
    return m


class CursorPagingModeTests(unittest.TestCase):
    """fetch_openalex_works_by_institution() with an api_key -- cursor mode."""

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_paging_stops_at_null_next_cursor(self, mock_get):
        page1 = _page(json_data={'results': [{'id': 'W1'}], 'meta': {'next_cursor': 'abc'}})
        page2 = _page(json_data={'results': [{'id': 'W2'}], 'meta': {'next_cursor': None}})
        mock_get.side_effect = [page1, page2]
        works = aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='k')
        self.assertEqual([w['id'] for w in works], ['W1', 'W2'])
        self.assertEqual(mock_get.call_count, 2)

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_paging_stops_on_empty_results(self, mock_get):
        page1 = _page(json_data={'results': [], 'meta': {'next_cursor': 'abc'}})
        mock_get.side_effect = [page1]
        works = aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='k')
        self.assertEqual(works, [])
        self.assertEqual(mock_get.call_count, 1)

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_filter_param_targets_albaha_institution(self, mock_get):
        page1 = _page(json_data={'results': [], 'meta': {'next_cursor': None}})
        mock_get.side_effect = [page1]
        aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='k')
        _, kwargs = mock_get.call_args
        self.assertEqual(kwargs['params']['filter'], 'institutions.id:I52207611')

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_api_key_sent_as_query_param(self, mock_get):
        page1 = _page(json_data={'results': [], 'meta': {'next_cursor': None}})
        mock_get.side_effect = [page1]
        aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='SECRET123')
        _, kwargs = mock_get.call_args
        self.assertEqual(kwargs['params']['api_key'], 'SECRET123')

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_env_var_used_when_no_explicit_key(self, mock_get):
        page1 = _page(json_data={'results': [], 'meta': {'next_cursor': None}})
        mock_get.side_effect = [page1]
        with patch.object(aic, 'OPENALEX_API_KEY', 'FROM_ENV'):
            aic.fetch_openalex_works_by_institution('I52207611', delay=0)
        _, kwargs = mock_get.call_args
        self.assertEqual(kwargs['params']['api_key'], 'FROM_ENV')


class BasicPagingModeTests(unittest.TestCase):
    """fetch_openalex_works_by_institution() with NO api_key -- basic
    page=1..N fallback (works without a key, capped at 10,000 results)."""

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_no_api_key_param_sent(self, mock_get):
        page1 = _page(json_data={'results': [], 'meta': {'count': 0}})
        mock_get.side_effect = [page1]
        aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key=None)
        _, kwargs = mock_get.call_args
        self.assertNotIn('api_key', kwargs['params'])

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_stops_at_last_page_once_count_reached(self, mock_get):
        page1 = _page(json_data={'results': [{'id': 'W1'}, {'id': 'W2'}], 'meta': {'count': 3}})
        page2 = _page(json_data={'results': [{'id': 'W3'}], 'meta': {'count': 3}})
        mock_get.side_effect = [page1, page2]
        works = aic.fetch_openalex_works_by_institution(
            'I52207611', per_page=2, delay=0, api_key=None)
        self.assertEqual([w['id'] for w in works], ['W1', 'W2', 'W3'])
        self.assertEqual(mock_get.call_count, 2)

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_stops_on_empty_page(self, mock_get):
        page1 = _page(json_data={'results': [{'id': 'W1'}], 'meta': {'count': 10}})
        page2 = _page(json_data={'results': [], 'meta': {'count': 10}})
        mock_get.side_effect = [page1, page2]
        works = aic.fetch_openalex_works_by_institution(
            'I52207611', per_page=1, delay=0, api_key=None)
        self.assertEqual([w['id'] for w in works], ['W1'])

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_aborts_when_count_exceeds_basic_paging_cap(self, mock_get):
        page1 = _page(json_data={'results': [], 'meta': {'count': 10_001}})
        mock_get.side_effect = [page1]
        with self.assertRaises(aic.OpenAlexPagingLimitError) as ctx:
            aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key=None)
        self.assertIn('OPENALEX_API_KEY', str(ctx.exception))
        # Only the first (count-checking) page was ever requested.
        self.assertEqual(mock_get.call_count, 1)

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_exactly_at_cap_does_not_abort(self, mock_get):
        page1 = _page(json_data={'results': [{'id': 'W1'}], 'meta': {'count': 10_000}})
        mock_get.side_effect = [page1]
        # Should not raise -- exactly at the cap is fine.
        works = aic.fetch_openalex_works_by_institution(
            'I52207611', per_page=10_000, delay=0, api_key=None)
        self.assertEqual([w['id'] for w in works], ['W1'])


class OpenAlexAuthErrorTests(unittest.TestCase):
    """401/429 handling: no retry loop, OPENALEX_API_KEY named in the
    message, and the key itself never appears in that message."""

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_401_raises_immediately_naming_the_env_var(self, mock_get):
        mock_get.side_effect = [_page(status_code=401, text='unauthorized')]
        with self.assertRaises(aic.OpenAlexAuthError) as ctx:
            aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='SECRET123')
        self.assertIn('OPENALEX_API_KEY', str(ctx.exception))
        self.assertEqual(mock_get.call_count, 1)  # no retry

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_429_raises_immediately(self, mock_get):
        mock_get.side_effect = [_page(status_code=429, text='rate limited')]
        with self.assertRaises(aic.OpenAlexAuthError):
            aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='SECRET123')
        self.assertEqual(mock_get.call_count, 1)  # no retry

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_key_redacted_from_error_response_body(self, mock_get):
        mock_get.side_effect = [_page(status_code=401, text='bad key SECRET123 rejected')]
        with self.assertRaises(aic.OpenAlexAuthError) as ctx:
            aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='SECRET123')
        self.assertNotIn('SECRET123', str(ctx.exception))
        self.assertIn('REDACTED', str(ctx.exception))

    @patch('affiliation_institution_crosscheck.requests.get')
    def test_key_redacted_from_network_exception_text(self, mock_get):
        import requests as _requests
        mock_get.side_effect = _requests.exceptions.ConnectionError(
            'failed for url ...?api_key=SECRET123&foo=bar')
        with self.assertRaises(aic.OpenAlexFetchError) as ctx:
            aic.fetch_openalex_works_by_institution('I52207611', delay=0, api_key='SECRET123')
        self.assertNotIn('SECRET123', str(ctx.exception))

    def test_redact_helper_noop_without_key(self):
        self.assertEqual(aic._redact('hello SECRET123', api_key=None), 'hello SECRET123')

    def test_redact_helper_replaces_key(self):
        self.assertNotIn('SECRET123', aic._redact('hello SECRET123', api_key='SECRET123'))


class NoCacheOnFailureTests(unittest.TestCase):
    """get_openalex_albaha_works() must never write a cache file for a
    failed/partial fetch."""

    @patch('affiliation_institution_crosscheck.fetch_openalex_works_by_institution')
    def test_no_cache_file_written_on_auth_error(self, mock_fetch):
        mock_fetch.side_effect = aic.OpenAlexAuthError('401 -- set OPENALEX_API_KEY')
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            with patch.object(aic, 'REPORTS_DIR', cache_dir):
                with self.assertRaises(aic.OpenAlexAuthError):
                    aic.get_openalex_albaha_works(refresh=False, for_date='2026-11-30')
            self.assertEqual(list(cache_dir.iterdir()), [])


class CacheReuseTests(unittest.TestCase):
    @patch('affiliation_institution_crosscheck.fetch_openalex_works_by_institution')
    def test_cache_hit_skips_fetch(self, mock_fetch):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            (cache_dir / 'openalex_albaha_works_2026-11-30.json').write_text(
                json.dumps([{'id': 'Wcached'}]), encoding='utf-8')
            with patch.object(aic, 'REPORTS_DIR', cache_dir):
                works = aic.get_openalex_albaha_works(refresh=False, for_date='2026-11-30')
        self.assertEqual(works, [{'id': 'Wcached'}])
        mock_fetch.assert_not_called()

    @patch('affiliation_institution_crosscheck.fetch_openalex_works_by_institution')
    def test_refresh_bypasses_cache(self, mock_fetch):
        mock_fetch.return_value = [{'id': 'Wfresh'}]
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            (cache_dir / 'openalex_albaha_works_2026-11-30.json').write_text(
                json.dumps([{'id': 'Wcached'}]), encoding='utf-8')
            with patch.object(aic, 'REPORTS_DIR', cache_dir):
                works = aic.get_openalex_albaha_works(refresh=True, for_date='2026-11-30')
        self.assertEqual(works, [{'id': 'Wfresh'}])
        mock_fetch.assert_called_once()

    @patch('affiliation_institution_crosscheck.fetch_openalex_works_by_institution')
    def test_no_cache_file_triggers_fetch(self, mock_fetch):
        mock_fetch.return_value = [{'id': 'Wfresh'}]
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            with patch.object(aic, 'REPORTS_DIR', cache_dir):
                works = aic.get_openalex_albaha_works(refresh=False, for_date='2026-11-30')
            self.assertEqual(works, [{'id': 'Wfresh'}])
            mock_fetch.assert_called_once()
            # The fetch result was cached to disk for next time.
            self.assertTrue((cache_dir / 'openalex_albaha_works_2026-11-30.json').exists())


class RunCrosscheckSummaryIntegrationTests(unittest.TestCase):
    """End-to-end (mocked DB + mocked OpenAlex fetch): the
    no_doi_empty_title_tokens_count flows from run_crosscheck() through to
    write_outputs()'s JSON summary."""

    @patch('affiliation_institution_crosscheck.get_openalex_albaha_works')
    def test_count_present_in_result_and_json_summary(self, mock_get_works):
        mock_get_works.return_value = []  # no OpenAlex works -> no matches, irrelevant here
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = [
            {'PaperID': 1, 'DOI': None, 'Title': 'دراسة في التعليم العالي',
             'PubYear': 2024, 'AffiliationVerified': None, 'VerificationSource': None},
            {'PaperID': 2, 'DOI': '10.1/x', 'Title': 'A Normal Title Here',
             'PubYear': 2024, 'AffiliationVerified': True, 'VerificationSource': 'publisher_html'},
        ]

        result = aic.run_crosscheck(mock_conn, refresh=False)
        self.assertEqual(result['no_doi_empty_title_tokens_count'], 1)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            _, json_path = aic.write_outputs(result, out_dir=out_dir, tag='test')
            summary = json.loads(json_path.read_text(encoding='utf-8'))
        self.assertEqual(summary['no_doi_empty_title_tokens_count'], 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
