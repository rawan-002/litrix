"""Unit + integration tests for audit_paper_venue_links.py.

Pure-function tests need no DB/network. The integration test at the
bottom (AuditPhasingIntegrationTests) is the real regression proof for
the 2026-12-11 production crash: it runs against litrix_mt_test only --
connects ONLY via a hardcoded DSN (host="::1", port=5433,
dbname="litrix_mt_test"), same convention as test_apply_preprint_doi_
replacement.py/test_apply_wrong_doi_fix.py -- NEVER DATABASE_URL/.env
(see the 2026-12-12 incident note in litrix_db.py's _load_dotenv_once()
docstring for why: merely importing a module that imports litrix_db used
to silently populate DATABASE_URL from .env). Set RUN_LOCAL_DB_TESTS=1 to
opt in; it closes the real DB connection right after load_db_snapshot()
the same way main() does, then runs the network phase (stubbed, no real
HTTP calls) and the classification phase with that connection already
dead -- proving neither phase ever needs it.
"""
import csv
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import psycopg2


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_paper_venue_links import (  # noqa: E402
    build_issn_index,
    build_quartile_index,
    classify_and_write,
    classify_paper,
    classify_ranking_suspect,
    clamp_ranking_year,
    conference_variant_match,
    find_target_journal,
    is_aggregator_source,
    is_junk_name,
    is_preprint_platform_name,
    load_cached_resolution,
    load_db_snapshot,
    normalize_issn,
    paper_key,
    quartile_of,
    resolution_cache_path,
    resolve_all_dois,
    resolve_venue,
    row_consistency,
    save_cached_resolution,
)


class IsJunkNameTests(unittest.TestCase):
    def test_arxiv_is_junk(self):
        self.assertTrue(is_junk_name('arXiv (Cornell University)'))

    def test_trailing_year_is_junk(self):
        self.assertTrue(is_junk_name('Some Conference Proceedings, 2019'))

    def test_clean_name_is_not_junk(self):
        self.assertFalse(is_junk_name('IEEE Transactions on Knowledge and Data Engineering'))

    def test_none_is_not_junk(self):
        self.assertFalse(is_junk_name(None))


class IsPreprintPlatformNameTests(unittest.TestCase):
    def test_arxiv(self):
        self.assertTrue(is_preprint_platform_name('arXiv'))

    def test_research_square(self):
        self.assertTrue(is_preprint_platform_name('Research Square'))

    def test_clean_journal_name_false(self):
        self.assertFalse(is_preprint_platform_name('Journal of Big Data'))


class NormalizeIssnTests(unittest.TestCase):
    def test_strips_hyphen_and_prefix(self):
        self.assertEqual(normalize_issn('ISSN 1234-5678'), '12345678')

    def test_wrong_length_is_none(self):
        self.assertIsNone(normalize_issn('123'))

    def test_none_is_none(self):
        self.assertIsNone(normalize_issn(None))


class IsAggregatorSourceTests(unittest.TestCase):
    def test_repository_type_flagged(self):
        self.assertTrue(is_aggregator_source('Zenodo', 'repository'))

    def test_ebook_platform_type_flagged(self):
        self.assertTrue(is_aggregator_source('Springer eBooks', 'ebook platform'))

    def test_name_backstop_without_type(self):
        for name in ('Zenodo', 'DOAJ (DOAJ)', 'arXiv (Cornell University)', 'ResearchGate',
                     'SSRN Electronic Journal', 'figshare', 'Semantic Scholar', 'Some eBooks'):
            self.assertTrue(is_aggregator_source(name, None), name)

    def test_real_journal_not_flagged(self):
        self.assertFalse(is_aggregator_source('IEEE Transactions on Knowledge and Data Engineering', 'journal'))


class ResolveVenueZenodoRegressionTests(unittest.TestCase):
    """Regression (2026-12-13): a Zenodo DOI must never surface Zenodo
    itself as the resolved venue -- fall back to Crossref; if Crossref
    also has nothing, 'skipped-repository' (never silently 'openalex'
    with Zenodo as the venue)."""

    def test_falls_back_to_crossref_when_available(self):
        with patch('audit_paper_venue_links.fetch_openalex_source') as mock_oa, \
                patch('audit_paper_venue_links.fetch_crossref_venue') as mock_cr:
            mock_oa.return_value = {'display_name': 'Zenodo', 'issn_l': None, 'issn': [], 'type': 'repository'}
            mock_cr.return_value = ('Real Conference Proceedings', ['11112222'])
            display_name, issn_l, issns, source_type, method, crossref_issns = resolve_venue(
                '10.5281/zenodo.1234567')
            self.assertEqual(display_name, 'Real Conference Proceedings')
            self.assertEqual(method, 'crossref-fallback')
            self.assertEqual(crossref_issns, [])

    def test_skipped_repository_when_crossref_also_empty(self):
        with patch('audit_paper_venue_links.fetch_openalex_source') as mock_oa, \
                patch('audit_paper_venue_links.fetch_crossref_venue') as mock_cr:
            mock_oa.return_value = {'display_name': 'Zenodo', 'issn_l': None, 'issn': [], 'type': 'repository'}
            mock_cr.return_value = (None, [])
            result = resolve_venue('10.5281/zenodo.7654321')
            self.assertEqual(result[4], 'skipped-repository')
            self.assertEqual(result[0], None)

    def test_real_journal_source_untouched(self):
        with patch('audit_paper_venue_links.fetch_openalex_source') as mock_oa:
            mock_oa.return_value = {'display_name': 'Journal of Big Data', 'issn_l': '12345678',
                                     'issn': ['12345678'], 'type': 'journal'}
            display_name, issn_l, issns, source_type, method, crossref_issns = resolve_venue('10.0/real')
            self.assertEqual(display_name, 'Journal of Big Data')
            self.assertEqual(method, 'openalex')
            self.assertEqual(crossref_issns, [])  # no '/' in the name -> no extra Crossref fetch

    def test_merged_source_name_triggers_crossref_tiebreak_fetch(self):
        with patch('audit_paper_venue_links.fetch_openalex_source') as mock_oa, \
                patch('audit_paper_venue_links.fetch_crossref_venue') as mock_cr:
            mock_oa.return_value = {
                'display_name': 'International Journal of Power Electronics and Drive Systems/'
                                 'International Journal of Electrical and Computer Engineering',
                'issn_l': '2722256X', 'issn': ['2722256X'], 'type': 'journal'}
            mock_cr.return_value = ('IJECE', ['20888708'])
            result = resolve_venue('10.11591/ijece.v10i1.pp1-10')
            self.assertEqual(result[4], 'openalex')
            self.assertEqual(result[5], ['20888708'])
            mock_cr.assert_called_once()


class ConferenceVariantMatchTests(unittest.TestCase):
    def test_same_series_different_edition_matches(self):
        self.assertTrue(conference_variant_match(
            '2016 IEEE 32nd International Conference on Data Engineering (ICDE)',
            'Proceedings of the 2016 IEEE International Conference on Data Engineering',
            'conference-paper'))

    def test_unrelated_names_do_not_match(self):
        self.assertFalse(conference_variant_match(
            'Journal of Big Data', 'IEEE Transactions on Knowledge and Data Engineering', None))

    def test_journal_name_never_matches_as_conference(self):
        self.assertFalse(conference_variant_match('Journal of Big Data', 'Journal of Big Data Two', None))


class ClassifyPaperTests(unittest.TestCase):
    def test_unresolved(self):
        self.assertEqual(classify_paper(1, 'X', set(), set(), None, None, 'unresolved', False, True), 'UNRESOLVED')

    def test_skipped_repository_is_unresolved(self):
        self.assertEqual(
            classify_paper(1, 'X', set(), set(), None, None, 'skipped-repository', False, True),
            'UNRESOLVED')

    def test_crossref_tie_break_overrides_merged_openalex_issn(self):
        # Regression (2026-12-13), PaperID 3920 shape: OpenAlex merged two
        # real journals (IJPEDS/IJECE) into one source under ISSN
        # 2722-256X, which doesn't match the paper's CURRENT journal
        # (IJECE, ISSN 2088-8708) -- without the Crossref tie-break this
        # is a false TRUE_MISLINK on a paper that's correctly linked today.
        self.assertEqual(
            classify_paper(
                current_journal_id=1, current_name='International Journal of Electrical and '
                'Computer Engineering (IJECE)', current_issns={'20888708'},
                resolved_issns={'2722256X'},
                resolved_name='International Journal of Power Electronics and Drive Systems/'
                'International Journal of Electrical and Computer Engineering',
                resolved_type=None, method='openalex', row_is_junk=False, row_is_consistent=True,
                crossref_issns={'20888708'},
            ),
            'OK')

    def test_crossref_tie_break_does_not_fire_without_match(self):
        self.assertEqual(
            classify_paper(1, 'Journal A', {'11111111'}, {'22222222'}, 'Merged A/B', None,
                            'openalex', False, True, crossref_issns={'33333333'}),
            'TRUE_MISLINK')

    def test_no_link(self):
        self.assertEqual(classify_paper(None, None, set(), {'12345678'}, 'Y', None, 'openalex', False, True), 'NO_LINK')

    def test_junk_row_consistent_is_rename_in_place(self):
        self.assertEqual(
            classify_paper(1, 'arXiv', set(), {'12345678'}, 'Y', None, 'openalex', True, True),
            'RENAME_IN_PLACE')

    def test_junk_row_inconsistent_is_mixed_row(self):
        self.assertEqual(
            classify_paper(1, 'arXiv', set(), {'12345678'}, 'Y', None, 'openalex', True, False),
            'MIXED_ROW')

    def test_matching_issn_is_ok(self):
        self.assertEqual(
            classify_paper(1, 'Clean Journal', {'12345678'}, {'12345678'}, 'Clean Journal', None, 'openalex', False, True),
            'OK')

    def test_matching_name_no_issn_either_side_is_ok(self):
        self.assertEqual(
            classify_paper(1, 'Clean Journal', set(), set(), 'Clean Journal', None, 'openalex', False, True),
            'OK')

    def test_conference_variant(self):
        self.assertEqual(
            classify_paper(
                1, '2016 IEEE 32nd International Conference on Data Engineering (ICDE)',
                set(), set(), 'Proceedings of the 2016 IEEE International Conference on Data Engineering',
                'conference-paper', 'openalex', False, True),
            'CONFERENCE_VARIANT')

    def test_true_mislink(self):
        self.assertEqual(
            classify_paper(1, 'Journal A', {'11111111'}, {'22222222'}, 'Journal B', None, 'openalex', False, True),
            'TRUE_MISLINK')


class RowConsistencyTests(unittest.TestCase):
    def test_empty_list_is_consistent_with_no_dominant(self):
        self.assertEqual(row_consistency([]), (True, None))

    def test_all_same_key_is_consistent(self):
        self.assertEqual(row_consistency(['A', 'A', 'A']), (True, 'A'))

    def test_mixed_keys_is_inconsistent_with_majority_dominant(self):
        is_consistent, dominant = row_consistency(['A', 'A', 'B'])
        self.assertFalse(is_consistent)
        self.assertEqual(dominant, 'A')


class ClassifyRankingSuspectTests(unittest.TestCase):
    def test_preprint_platform_name_flagged(self):
        reasons = classify_ranking_suspect('arXiv (Cornell University)', None, None, None, None, None)
        self.assertIn('preprint_server_name', reasons)

    def test_issn_mismatch_flagged(self):
        reasons = classify_ranking_suspect('Some Journal', '11111111', None, None, '22222222', None)
        self.assertIn('issn_mismatch', reasons)

    def test_name_mismatch_flagged_when_no_issn_anywhere(self):
        reasons = classify_ranking_suspect('Some Journal', None, 'some journal', None, None, 'other journal')
        self.assertIn('name_mismatch', reasons)

    def test_clean_consistent_ranking_not_flagged(self):
        reasons = classify_ranking_suspect('Some Journal', '11111111', None, None, '11111111', None)
        self.assertEqual(reasons, [])


class BuildIssnIndexAndFindTargetTests(unittest.TestCase):
    def test_find_target_prefers_ranked_journal(self):
        journals = {
            1: {'JournalName': 'Clean A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None},
            2: {'JournalName': 'Junk, 2019', 'ISSN_Print': '1111-1111', 'ISSN_Online': None},
        }
        idx = build_issn_index(journals)
        target = find_target_journal({'11111111'}, idx, ranked_journal_ids={2})
        self.assertEqual(target['JournalID'], 2)

    def test_find_target_none_when_no_candidates(self):
        idx = build_issn_index({1: {'JournalName': 'X', 'ISSN_Print': None, 'ISSN_Online': None}})
        self.assertIsNone(find_target_journal({'99999999'}, idx, ranked_journal_ids=set()))


class PaperKeyTests(unittest.TestCase):
    def test_unresolved_is_none(self):
        self.assertIsNone(paper_key({'method': 'unresolved', 'issn_l': None, 'issns': [], 'display_name': None}))

    def test_issn_l_preferred(self):
        self.assertEqual(
            paper_key({'method': 'openalex', 'issn_l': '1111-1111', 'issns': [], 'display_name': 'X'}),
            '11111111')

    def test_falls_back_to_name_when_no_issn(self):
        key = paper_key({'method': 'openalex', 'issn_l': None, 'issns': [], 'display_name': 'Clean Journal'})
        self.assertTrue(key)


class ClampRankingYearTests(unittest.TestCase):
    def test_above_range_clamps_to_2025(self):
        self.assertEqual(clamp_ranking_year(2030), 2025)

    def test_below_range_clamps_to_2006(self):
        self.assertEqual(clamp_ranking_year(1990), 2006)

    def test_in_range_unchanged(self):
        self.assertEqual(clamp_ranking_year(2015), 2015)

    def test_none_is_none(self):
        self.assertIsNone(clamp_ranking_year(None))


class BuildQuartileIndexTests(unittest.TestCase):
    """2026-12-13: these now mirror paper_quartile() exactly -- keyed on
    (JournalID, the PAPER'S OWN clamped PubYear), Source='SCImago' rows
    ONLY. The old "latest RankingYear, any Source" rule predates a
    journal ever holding more than one ranking row and is exactly what
    made a real production run report 279 Q1 papers instead of the real
    265."""

    def test_reads_the_papers_own_pub_year_not_the_latest_row(self):
        rankings = [
            {'JournalID': 1, 'RankingYear': 2022, 'Source': 'SCImago', 'Quartile': 'Q3'},
            {'JournalID': 1, 'RankingYear': 2024, 'Source': 'SCImago', 'Quartile': 'Q1'},
        ]
        idx = build_quartile_index(rankings)
        self.assertEqual(quartile_of(idx, 1, 2022), 'Q3')
        self.assertEqual(quartile_of(idx, 1, 2024), 'Q1')

    def test_clamps_pub_year_outside_2006_2025(self):
        rankings = [{'JournalID': 1, 'RankingYear': 2025, 'Source': 'SCImago', 'Quartile': 'Q2'}]
        idx = build_quartile_index(rankings)
        self.assertEqual(quartile_of(idx, 1, 2099), 'Q2')  # clamped to 2025

    def test_non_scimago_source_never_read(self):
        # Regression: paper_quartile() filters Source='SCImago' -- a
        # 'Scopus'-sourced row for the exact same (JournalID, RankingYear)
        # must never surface a quartile.
        rankings = [{'JournalID': 1, 'RankingYear': 2024, 'Source': 'Scopus', 'Quartile': 'Q1'}]
        idx = build_quartile_index(rankings)
        self.assertEqual(quartile_of(idx, 1, 2024), 'unranked')

    def test_year_with_no_scimago_row_is_unranked_even_if_other_years_exist(self):
        rankings = [{'JournalID': 1, 'RankingYear': 2024, 'Source': 'SCImago', 'Quartile': 'Q1'}]
        idx = build_quartile_index(rankings)
        self.assertEqual(quartile_of(idx, 1, 2010), 'unranked')

    def test_quartile_of_unranked_journal_id_is_unranked(self):
        self.assertEqual(quartile_of({(1, 2024): 'Q1'}, 2, 2024), 'unranked')

    def test_quartile_of_none_journal_id_is_unranked(self):
        self.assertEqual(quartile_of({(1, 2024): 'Q1'}, None, 2024), 'unranked')

    def test_quartile_of_none_pub_year_is_unranked(self):
        self.assertEqual(quartile_of({(1, 2024): 'Q1'}, 1, None), 'unranked')


class ResolutionCacheTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            doi = '10.1002/9781119606383.ch3'
            resolved = {'display_name': 'X', 'issn_l': None, 'issns': [], 'type': None, 'method': 'openalex'}
            save_cached_resolution(doi, resolved, cache_dir=tmp)
            self.assertEqual(load_cached_resolution(doi, cache_dir=tmp), resolved)

    def test_missing_entry_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(load_cached_resolution('10.0000/nope', cache_dir=tmp))

    def test_path_is_filesystem_safe_for_slash_heavy_doi(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = resolution_cache_path('10.1109/ACCESS.2023.1234567', cache_dir=tmp)
            self.assertNotIn('/', os.path.basename(path))

    def test_corrupt_cache_file_is_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            doi = '10.0000/corrupt'
            path = resolution_cache_path(doi, cache_dir=tmp)
            with open(path, 'w', encoding='utf-8') as f:
                f.write('{not valid json')
            self.assertIsNone(load_cached_resolution(doi, cache_dir=tmp))


class ResolveAllDoisCacheBehaviorTests(unittest.TestCase):
    def test_cache_hit_skips_network_call(self):
        papers = [{'PaperID': 1, 'DOI': '10.0000/one'}]
        with tempfile.TemporaryDirectory() as tmp:
            with patch('audit_paper_venue_links.resolve_venue') as mock_resolve:
                mock_resolve.return_value = ('Journal X', None, ['11111111'], None, 'openalex', [])
                with patch('audit_paper_venue_links.time.sleep'):
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 1)
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 1)  # second run: cache hit, no new call

    def test_refresh_bypasses_cache(self):
        papers = [{'PaperID': 1, 'DOI': '10.0000/two'}]
        with tempfile.TemporaryDirectory() as tmp:
            with patch('audit_paper_venue_links.resolve_venue') as mock_resolve:
                mock_resolve.return_value = ('Journal X', None, ['11111111'], None, 'openalex', [])
                with patch('audit_paper_venue_links.time.sleep'):
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    resolve_all_dois(papers, refresh=True, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 2)

    def test_cached_unresolved_result_is_still_reused(self):
        papers = [{'PaperID': 1, 'DOI': '10.0000/three'}]
        with tempfile.TemporaryDirectory() as tmp:
            with patch('audit_paper_venue_links.resolve_venue') as mock_resolve:
                mock_resolve.return_value = (None, None, [], None, 'unresolved', [])
                with patch('audit_paper_venue_links.time.sleep'):
                    first = resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    self.assertEqual(first[1]['method'], 'unresolved')
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 1)


@unittest.skipUnless(os.environ.get('RUN_LOCAL_DB_TESTS') == '1',
                      'set RUN_LOCAL_DB_TESTS=1 to run against local litrix_mt_test')
class AuditPhasingIntegrationTests(unittest.TestCase):
    """The real regression proof: load_db_snapshot() reads from a live
    connection, the connection is then CLOSED (simulating the dropped
    Neon connection), and the rest of the pipeline (resolve_all_dois with
    network stubbed out, then classify_and_write) runs to completion
    using only in-memory data -- never touching the dead connection."""

    @classmethod
    def setUpClass(cls):
        setup_conn = raw_conn()
        cur = setup_conn.cursor()
        cur.execute(
            'INSERT INTO "Journals" ("JournalName", "ISSN_Print") VALUES (%s, %s) RETURNING "JournalID"',
            ('Test Clean Journal (audit_paper_venue_links test)', '1111-2222'))
        cls.journal_id = cur.fetchone()[0]
        # Source='SCImago', and the paper's PubYear (below) matches this
        # RankingYear exactly -- paper_quartile() semantics (2026-12-13):
        # a non-SCImago row, or a PubYear that doesn't match any
        # RankingYear, must never surface a quartile (see
        # BuildQuartileIndexTests above for the pure-function proof).
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile", "Issn") '
            'VALUES (%s, %s, %s, %s, %s)',
            (cls.journal_id, 2024, 'SCImago', 'Q1', '1111-2222'))
        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "PubYear", "AffiliationVerified") '
            'VALUES (%s, %s, %s, %s, %s) RETURNING "PaperID"',
            ('Test Paper (audit_paper_venue_links test)', '10.9999/audit-paper-venue-links-test',
             cls.journal_id, 2024, True))
        cls.paper_id = cur.fetchone()[0]

        # A second journal, OWN ISSN mismatched against the majority
        # resolved venue of its 3 linked papers, holding 3 YEARS of
        # SCImago rankings (post-quartile-policy shape) -- regression for
        # "rankings_suspect logic predates multi-year SCImago rows": must
        # be flagged exactly ONCE in rankings_suspect.csv, not once per
        # ranking row (3).
        cur.execute(
            'INSERT INTO "Journals" ("JournalName", "ISSN_Print") VALUES (%s, %s) RETURNING "JournalID"',
            ('Test Suspect Journal (audit_paper_venue_links test)', '5555-6666'))
        cls.suspect_journal_id = cur.fetchone()[0]
        for year in (2022, 2023, 2024):
            cur.execute(
                'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile") '
                'VALUES (%s, %s, %s, %s)', (cls.suspect_journal_id, year, 'SCImago', 'Q2'))
        cls.suspect_paper_ids = []
        for i in range(3):
            cur.execute(
                'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "AffiliationVerified") '
                'VALUES (%s, %s, %s, %s) RETURNING "PaperID"',
                (f'Suspect Paper {i} (audit_paper_venue_links test)',
                 f'10.9999/audit-paper-venue-links-suspect-{i}', cls.suspect_journal_id, True))
            cls.suspect_paper_ids.append(cur.fetchone()[0])

        setup_conn.commit()
        setup_conn.close()

    @classmethod
    def tearDownClass(cls):
        cleanup_conn = raw_conn()
        cur = cleanup_conn.cursor()
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)',
                    ([cls.paper_id] + cls.suspect_paper_ids,))
        cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = ANY(%s)',
                    ([cls.journal_id, cls.suspect_journal_id],))
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)',
                    ([cls.journal_id, cls.suspect_journal_id],))
        cleanup_conn.commit()
        cleanup_conn.close()

    def test_pipeline_survives_connection_closed_after_snapshot(self):
        conn = raw_conn()
        conn.set_session(readonly=True)
        snapshot = load_db_snapshot(conn)
        conn.close()
        self.assertTrue(conn.closed)

        fixture_paper = next(p for p in snapshot['papers'] if p['PaperID'] == self.paper_id)
        self.assertEqual(fixture_paper['JournalID'], self.journal_id)
        self.assertEqual(quartile_of(snapshot['quartile_index'], self.journal_id, 2024), 'Q1')

        suspect_doi_prefix = '10.9999/audit-paper-venue-links-suspect-'

        def stub_resolve_venue(doi):
            if doi == '10.9999/audit-paper-venue-links-test':
                return ('Test Clean Journal (audit_paper_venue_links test)', None, ['11112222'],
                        None, 'openalex', [])
            if doi.startswith(suspect_doi_prefix):
                # All 3 consistently resolve to a DIFFERENT venue than the
                # suspect journal's own ISSN_Print (5555-6666).
                return 'Some Other Real Journal', None, ['77778888'], None, 'openalex', []
            return None, None, [], None, 'unresolved', []

        with tempfile.TemporaryDirectory() as cache_dir, tempfile.TemporaryDirectory() as output_dir:
            with patch('audit_paper_venue_links.resolve_venue', side_effect=stub_resolve_venue):
                with patch('audit_paper_venue_links.time.sleep'):
                    resolved = resolve_all_dois(snapshot['papers'], refresh=True, cache_dir=cache_dir)

            self.assertTrue(conn.closed)  # still dead -- resolve_all_dois never touched it

            summary = classify_and_write(snapshot, resolved, output_dir=output_dir)
            self.assertTrue(conn.closed)  # still dead -- classify_and_write never touched it

            self.assertGreaterEqual(summary['verdict_counts'].get('OK', 0), 1)

            with open(os.path.join(output_dir, 'per_paper.csv'), newline='', encoding='utf-8') as f:
                rows = {int(r['PaperID']): r for r in csv.DictReader(f)}
            self.assertIn(self.paper_id, rows)
            self.assertEqual(rows[self.paper_id]['Verdict'], 'OK')
            self.assertEqual(rows[self.paper_id]['CurrentQuartile'], 'Q1')

            with open(os.path.join(output_dir, 'rankings_suspect.csv'), newline='', encoding='utf-8') as f:
                suspect_rows = [r for r in csv.DictReader(f) if int(r['JournalID'] or 0) == self.suspect_journal_id]
            self.assertEqual(len(suspect_rows), 1)  # ONE row for 3 ranking years, not 3
            self.assertEqual(set(suspect_rows[0]['RankingYears'].split(';')), {'2022', '2023', '2024'})
            self.assertIn('issn_mismatch', suspect_rows[0]['Reason'])


if __name__ == '__main__':
    unittest.main()
