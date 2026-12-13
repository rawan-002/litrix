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
    conference_variant_match,
    find_target_journal,
    is_junk_name,
    is_preprint_platform_name,
    load_cached_resolution,
    load_db_snapshot,
    normalize_issn,
    paper_key,
    quartile_of,
    resolution_cache_path,
    resolve_all_dois,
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


class BuildQuartileIndexTests(unittest.TestCase):
    def test_picks_latest_ranking_year(self):
        rankings = [
            {'JournalID': 1, 'RankingYear': 2022, 'Source': 'Scopus', 'Quartile': 'Q3'},
            {'JournalID': 1, 'RankingYear': 2024, 'Source': 'Scopus', 'Quartile': 'Q1'},
        ]
        idx = build_quartile_index(rankings)
        self.assertEqual(idx[1], 'Q1')

    def test_null_ranking_year_sorts_last(self):
        rankings = [
            {'JournalID': 1, 'RankingYear': None, 'Source': 'Scopus', 'Quartile': 'Q4'},
            {'JournalID': 1, 'RankingYear': 2020, 'Source': 'Scopus', 'Quartile': 'Q2'},
        ]
        idx = build_quartile_index(rankings)
        self.assertEqual(idx[1], 'Q2')

    def test_source_tiebreak_ascending(self):
        rankings = [
            {'JournalID': 1, 'RankingYear': 2024, 'Source': 'Scopus', 'Quartile': 'Q1'},
            {'JournalID': 1, 'RankingYear': 2024, 'Source': 'JCR', 'Quartile': 'Q2'},
        ]
        idx = build_quartile_index(rankings)
        self.assertEqual(idx[1], 'Q2')  # 'JCR' < 'Scopus' alphabetically

    def test_quartile_of_unranked_journal_id_is_unranked(self):
        self.assertEqual(quartile_of({1: 'Q1'}, 2), 'unranked')

    def test_quartile_of_none_journal_id_is_unranked(self):
        self.assertEqual(quartile_of({1: 'Q1'}, None), 'unranked')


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
                mock_resolve.return_value = ('Journal X', None, ['11111111'], None, 'openalex')
                with patch('audit_paper_venue_links.time.sleep'):
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 1)
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 1)  # second run: cache hit, no new call

    def test_refresh_bypasses_cache(self):
        papers = [{'PaperID': 1, 'DOI': '10.0000/two'}]
        with tempfile.TemporaryDirectory() as tmp:
            with patch('audit_paper_venue_links.resolve_venue') as mock_resolve:
                mock_resolve.return_value = ('Journal X', None, ['11111111'], None, 'openalex')
                with patch('audit_paper_venue_links.time.sleep'):
                    resolve_all_dois(papers, refresh=False, cache_dir=tmp)
                    resolve_all_dois(papers, refresh=True, cache_dir=tmp)
                    self.assertEqual(mock_resolve.call_count, 2)

    def test_cached_unresolved_result_is_still_reused(self):
        papers = [{'PaperID': 1, 'DOI': '10.0000/three'}]
        with tempfile.TemporaryDirectory() as tmp:
            with patch('audit_paper_venue_links.resolve_venue') as mock_resolve:
                mock_resolve.return_value = (None, None, [], None, 'unresolved')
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
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile", "Issn") '
            'VALUES (%s, %s, %s, %s, %s)',
            (cls.journal_id, 2024, 'Scopus', 'Q1', '1111-2222'))
        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "AffiliationVerified") '
            'VALUES (%s, %s, %s, %s) RETURNING "PaperID"',
            ('Test Paper (audit_paper_venue_links test)', '10.9999/audit-paper-venue-links-test', cls.journal_id, True))
        cls.paper_id = cur.fetchone()[0]
        setup_conn.commit()
        setup_conn.close()

    @classmethod
    def tearDownClass(cls):
        cleanup_conn = raw_conn()
        cur = cleanup_conn.cursor()
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = %s', (cls.paper_id,))
        cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = %s', (cls.journal_id,))
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = %s', (cls.journal_id,))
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
        self.assertEqual(snapshot['quartile_index'][self.journal_id], 'Q1')

        def stub_resolve_venue(doi):
            if doi == '10.9999/audit-paper-venue-links-test':
                return 'Test Clean Journal (audit_paper_venue_links test)', None, ['11112222'], None, 'openalex'
            return None, None, [], None, 'unresolved'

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


if __name__ == '__main__':
    unittest.main()
