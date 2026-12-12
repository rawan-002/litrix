"""Unit tests for quartile_policy_impact_report.py's pure (no DB)
functions: clamp_year() and new_policy_quartile() -- the exact
paper_quartile() simulation (own ISSN only, EXACT clamped year, no
cross-year fallback).
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from quartile_policy_impact_report import clamp_year, new_policy_quartile  # noqa: E402


class ClampYearTests(unittest.TestCase):
    def test_none_stays_none(self):
        self.assertIsNone(clamp_year(None))

    def test_below_2006_clamps_up(self):
        self.assertEqual(clamp_year(1998), 2006)

    def test_above_2025_clamps_down(self):
        self.assertEqual(clamp_year(2030), 2025)

    def test_within_range_unchanged(self):
        self.assertEqual(clamp_year(2015), 2015)


class NewPolicyQuartileTests(unittest.TestCase):
    def setUp(self):
        self.idx = {
            2015: {'11111111': {'quartile': 'Q2', 'sjr': 0.5, 'title': 'J'}},
            2025: {'11111111': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'J'}},
        }

    def test_exact_year_match(self):
        q, issn, year = new_policy_quartile(['11111111'], 2015, self.idx)
        self.assertEqual((q, issn, year), ('Q2', '11111111', 2015))

    def test_clamps_future_year_to_2025(self):
        q, issn, year = new_policy_quartile(['11111111'], 2030, self.idx)
        self.assertEqual((q, issn, year), ('Q1', '11111111', 2025))

    def test_no_cross_year_fallback_when_exact_year_absent(self):
        # the ISSN exists in 2015 and 2025 but NOT 2020 -- paper_quartile()
        # must return None for 2020, never borrowing the 2015 or 2025 row.
        q, issn, year = new_policy_quartile(['11111111'], 2020, self.idx)
        self.assertEqual((q, issn, year), (None, None, 2020))

    def test_none_pub_year_is_none(self):
        self.assertEqual(new_policy_quartile(['11111111'], None, self.idx), (None, None, None))

    def test_tries_each_own_issn_in_order(self):
        q, issn, year = new_policy_quartile([None, '', '11111111'], 2025, self.idx)
        self.assertEqual((q, issn, year), ('Q1', '11111111', 2025))


if __name__ == '__main__':
    unittest.main()
