"""Unit tests for validate_journal_rankings.py's pure (no DB/network)
functions: discover_sjr_files(), load_sjr_index(), sjr_lookup(), and
build_validation_row()'s verdict logic.

DB-touching functions (fetch_all_rankings()) are validated only via a
real run against the target DB, same convention as audit_paper_venue_
links.py/book_split_audit.py's own test files.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from validate_journal_rankings import (  # noqa: E402
    build_validation_row,
    discover_sjr_files,
    load_sjr_index,
    sjr_lookup,
)

SAMPLE_SJR_CSV = (
    'Rank;Sourceid;Title;Type;Issn;Publisher;Open Access;Open Access Diamond;SJR;'
    'SJR Best Quartile;H index\n'
    '1;111;"Arabian Journal for Science and Engineering";journal;"21914281, 2193567X";'
    '"";No;No;0,545;Q1;89\n'
    '2;222;"Some Unranked Thing";journal;"99998888";"";No;No;;-;5\n'
)


class LoadSjrIndexTests(unittest.TestCase):
    def setUp(self):
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False, encoding='utf-8')
        f.write(SAMPLE_SJR_CSV)
        f.close()
        self.addCleanup(os.remove, f.name)
        self.index = load_sjr_index(f.name)

    def test_both_issns_in_a_comma_list_are_indexed(self):
        self.assertEqual(self.index['21914281']['quartile'], 'Q1')
        self.assertEqual(self.index['2193567X']['quartile'], 'Q1')

    def test_unranked_dash_quartile_is_kept_as_is(self):
        self.assertEqual(self.index['99998888']['quartile'], '-')

    def test_unknown_issn_is_absent(self):
        self.assertNotIn('00000000', self.index)


class DiscoverSjrFilesTests(unittest.TestCase):
    def test_real_repo_has_at_least_the_2025_file(self):
        files = discover_sjr_files()
        self.assertIn(2025, files)
        self.assertTrue(os.path.basename(files[2025]).lower() == 'scimagojr2025.csv')


class SjrLookupTests(unittest.TestCase):
    def setUp(self):
        self.indexes = {
            2024: {'11111111': {'quartile': 'Q2', 'sjr': 1.0, 'title': 'Old'}},
            2025: {'11111111': {'quartile': 'Q1', 'sjr': 2.0, 'title': 'New'}},
        }

    def test_preferred_year_wins_when_present(self):
        year, entry = sjr_lookup(self.indexes, '11111111', 2024)
        self.assertEqual((year, entry['quartile']), (2024, 'Q2'))

    def test_falls_back_to_most_recent_available_year(self):
        year, entry = sjr_lookup(self.indexes, '11111111', 2026)
        self.assertEqual((year, entry['quartile']), (2025, 'Q1'))

    def test_missing_issn_is_none(self):
        self.assertEqual(sjr_lookup(self.indexes, '00000000', 2025), (None, None))

    def test_blank_issn_is_none(self):
        self.assertEqual(sjr_lookup(self.indexes, None, 2025), (None, None))


class BuildValidationRowTests(unittest.TestCase):
    """2026-12-12 rule: check ALL candidate ISSNs independently; MATCH
    if ANY agrees with our_quartile, not just whichever ISSN would have
    been picked by priority. This is the exact fix for the user-reported
    false NOT_IN_SJR on rows like Arabian J. Sci. Eng. where RankingIssn
    was stale but JournalOwnIssn matched SJR fine."""

    def setUp(self):
        self.idx = {2025: {
            '11111111': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Journal A'},
            '22222222': {'quartile': 'Q3', 'sjr': 0.3, 'title': 'Journal B'},
        }}

    def test_match_via_journal_own_issn_when_ranking_issn_is_stale(self):
        r = build_validation_row('99999999', ['11111111'], None, self.idx, 'Q1', 2025)
        self.assertEqual(r['Verdict'], 'MATCH')
        self.assertEqual(r['MatchedOnField'], 'JournalOwnIssn')

    def test_journal_own_issn_tries_every_value_in_the_list(self):
        # A journal can have a different print vs. online ISSN -- only
        # the second one happens to be the one SJR has on file.
        r = build_validation_row('99999999', ['00000001', '11111111'], None, self.idx, 'Q1', 2025)
        self.assertEqual(r['Verdict'], 'MATCH')
        self.assertEqual(r['MatchedOnField'], 'JournalOwnIssn')
        self.assertEqual(r['MatchedIssn'], '11111111')

    def test_match_via_ranking_issn_directly(self):
        r = build_validation_row('11111111', None, None, self.idx, 'Q1', 2025)
        self.assertEqual(r['Verdict'], 'MATCH')
        self.assertEqual(r['MatchedOnField'], 'RankingIssn')

    def test_mismatch_when_all_resolved_candidates_disagree(self):
        r = build_validation_row('11111111', None, None, self.idx, 'Q3', 2025)
        self.assertEqual(r['Verdict'], 'MISMATCH')

    def test_not_in_sjr_when_no_candidate_resolves(self):
        r = build_validation_row('00000000', ['00000001'], None, self.idx, 'Q1', 2025)
        self.assertEqual(r['Verdict'], 'NOT_IN_SJR')

    def test_no_issn_when_nothing_at_all(self):
        r = build_validation_row('', '', None, self.idx, 'Q1', 2025)
        self.assertEqual(r['Verdict'], 'NO_ISSN')

    def test_majority_resolved_issn_can_also_produce_a_match(self):
        r = build_validation_row('99999999', ['99999998'], '22222222', self.idx, 'Q3', 2025)
        self.assertEqual(r['Verdict'], 'MATCH')
        self.assertEqual(r['MatchedOnField'], 'MajorityResolvedIssn')

    def test_journal_own_issn_already_normalized_by_extract_journal_issns(self):
        # main() now builds journal_own_issns via classification.scimago_import.
        # extract_journal_issns(), so by the time it reaches here a real
        # "ISSN-22414487"-shaped raw DB value has already become '22414487'
        # -- confirms build_validation_row still matches on the clean form.
        r = build_validation_row('99999999', ['22222222'], None, self.idx, 'Q3', 2025)
        self.assertEqual(r['Verdict'], 'MATCH')
        self.assertEqual(r['MatchedOnField'], 'JournalOwnIssn')


if __name__ == '__main__':
    unittest.main()
