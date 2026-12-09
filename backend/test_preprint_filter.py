"""No DB, no network -- pure logic tests for preprint_filter.py.

Run: cd backend && python -m unittest test_preprint_filter -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from preprint_filter import is_preprint_doi  # noqa: E402


class IsPreprintDoiTests(unittest.TestCase):

    def test_research_square(self):
        self.assertTrue(is_preprint_doi('10.21203/rs.3.rs-123456/v1'))

    def test_preprints_org(self):
        self.assertTrue(is_preprint_doi('10.20944/preprints202001.0001.v1'))

    def test_arxiv(self):
        self.assertTrue(is_preprint_doi('10.48550/arXiv.2101.00001'))

    def test_biorxiv(self):
        self.assertTrue(is_preprint_doi('10.1101/2020.01.01.900001'))

    def test_ssrn(self):
        self.assertTrue(is_preprint_doi('10.2139/ssrn.1234567'))

    def test_osf_family(self):
        self.assertTrue(is_preprint_doi('10.31219/osf.io/abc12'))
        self.assertTrue(is_preprint_doi('10.31234/osf.io/abc12'))
        self.assertTrue(is_preprint_doi('10.31235/osf.io/abc12'))
        self.assertTrue(is_preprint_doi('10.31222/osf.io/abc12'))

    def test_techrxiv(self):
        self.assertTrue(is_preprint_doi('10.36227/techrxiv.12345678.v1'))

    def test_authorea(self):
        self.assertTrue(is_preprint_doi('10.22541/au.123456789.v1'))

    def test_normalizes_https_wrapper_and_case(self):
        self.assertTrue(is_preprint_doi('https://doi.org/10.21203/RS.3.RS-123456/V1'))

    def test_real_journal_doi_does_not_match(self):
        self.assertFalse(is_preprint_doi('10.1109/ACCESS.2023.1234567'))

    def test_prefix_must_be_the_registrant_not_a_substring(self):
        # 10.212031 is NOT 10.21203 -- must not false-positive on a longer
        # prefix that merely starts with the same digits.
        self.assertFalse(is_preprint_doi('10.212031/something'))

    def test_empty_and_none(self):
        self.assertFalse(is_preprint_doi(''))
        self.assertFalse(is_preprint_doi(None))

    def test_malformed_doi_does_not_match(self):
        self.assertFalse(is_preprint_doi('not-a-doi'))


if __name__ == '__main__':
    unittest.main()
