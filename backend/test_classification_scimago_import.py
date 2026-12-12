"""Unit tests for classification/scimago_import.py's shared ISSN
extraction -- normalize_issn(), split_issn_field(), extract_journal_issns().

Real shapes below are confirmed production Journals."ISSN_Print"/
"ISSN_Online" values (via validate_journal_rankings.py's own
JournalOwnIssn/RankingIssn output, 2026-12-12): several Journals rows
store the literal "ISSN-" label baked into the value, which the old
normalize_issn() (strip non-alnum, require exactly 8 chars) silently
failed on -- "ISSN-22414487" normalized to "ISSN22414487" (12 chars),
not the 60 papers' worth of quartiles that gap cost under the new policy.

How to run this file:
    cd backend
    python -m unittest test_classification_scimago_import -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from classification.scimago_import import (  # noqa: E402
    extract_journal_issns,
    normalize_issn,
    split_issn_field,
)


class NormalizeIssnTests(unittest.TestCase):
    def test_plain_8_digit_unaffected(self):
        self.assertEqual(normalize_issn('16589912'), '16589912')

    def test_hyphenated_unaffected(self):
        self.assertEqual(normalize_issn('1658-9912'), '16589912')

    def test_strips_issn_dash_prefix(self):
        # Journal of Disability Research / ETASR's own stored RankingIssn.
        self.assertEqual(normalize_issn('ISSN-22414487'), '22414487')

    def test_strips_issn_dash_prefix_lowercase(self):
        self.assertEqual(normalize_issn('issn-10162364'), '10162364')

    def test_strips_issn_space_prefix(self):
        self.assertEqual(normalize_issn('ISSN 1016-2364'), '10162364')

    def test_strips_issn_colon_prefix(self):
        self.assertEqual(normalize_issn('ISSN: 1016-2364'), '10162364')

    def test_strips_issn_prefix_no_separator(self):
        self.assertEqual(normalize_issn('ISSN2185310X'), '2185310X')

    def test_preserves_check_digit_x_uppercased(self):
        self.assertEqual(normalize_issn('2185-310x'), '2185310X')

    def test_wrong_length_after_strip_is_none(self):
        self.assertIsNone(normalize_issn('ISSN-123'))

    def test_empty_and_none(self):
        self.assertIsNone(normalize_issn(''))
        self.assertIsNone(normalize_issn(None))


class SplitIssnFieldTests(unittest.TestCase):
    def test_single_value(self):
        self.assertEqual(split_issn_field('ISSN-22414487'), ['22414487'])

    def test_comma_separated(self):
        self.assertEqual(split_issn_field('1658-9912,1658-9913'), ['16589912', '16589913'])

    def test_semicolon_separated(self):
        self.assertEqual(split_issn_field('1658-9912;1658-9913'), ['16589912', '16589913'])

    def test_whitespace_separated(self):
        self.assertEqual(split_issn_field('1658-9912 1658-9913'), ['16589912', '16589913'])

    def test_dedupes_preserving_first_seen_order(self):
        self.assertEqual(split_issn_field('1658-9912, 1658-9912'), ['16589912'])

    def test_garbage_pieces_are_dropped_not_fatal(self):
        self.assertEqual(split_issn_field('1658-9912, not-an-issn'), ['16589912'])

    def test_empty_and_none(self):
        self.assertEqual(split_issn_field(''), [])
        self.assertEqual(split_issn_field(None), [])


class ExtractJournalIssnsTests(unittest.TestCase):
    def test_reads_all_three_columns_deduped(self):
        row = {'ISSN_Print': '1658-9912', 'ISSN_Online': '1658-9913', 'IssnL': '1658-9912'}
        self.assertEqual(extract_journal_issns(row), ['16589912', '16589913'])

    def test_missing_issnl_key_treated_as_null(self):
        # Simulates querying before the IssnL column/migration exists --
        # the key is simply absent from the row dict, not present-as-None.
        row = {'ISSN_Print': '0975-8887', 'ISSN_Online': None}
        self.assertEqual(extract_journal_issns(row), ['09758887'])

    def test_real_etasr_shape(self):
        row = {'ISSN_Print': 'ISSN-22414487', 'ISSN_Online': None, 'IssnL': None}
        self.assertEqual(extract_journal_issns(row), ['22414487'])

    def test_real_jise_shape(self):
        row = {'ISSN_Print': 'ISSN-10162364', 'ISSN_Online': None}
        self.assertEqual(extract_journal_issns(row), ['10162364'])

    def test_all_columns_empty(self):
        row = {'ISSN_Print': None, 'ISSN_Online': '', 'IssnL': None}
        self.assertEqual(extract_journal_issns(row), [])

    def test_field_holding_two_issns(self):
        row = {'ISSN_Print': '1658-9912, 1658-9913', 'ISSN_Online': None}
        self.assertEqual(extract_journal_issns(row), ['16589912', '16589913'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
