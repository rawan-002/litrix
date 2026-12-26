"""No DB, no network -- pure logic tests for preprint_filter.py.

Run: cd backend && python -m unittest test_preprint_filter -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from preprint_filter import (  # noqa: E402
    is_preprint_doi,
    is_review_only_preprint_doi,
    should_auto_exclude_preprint,
    preprint_doi_needs_review,
)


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

    def test_researchgate(self):
        self.assertTrue(is_preprint_doi('10.13140/RG.2.2.12345.67890'))

    def test_peerj_preprints_but_not_the_journal(self):
        self.assertTrue(is_preprint_doi('10.7287/peerj.preprints.3344v1'))
        self.assertFalse(is_preprint_doi('10.7717/peerj.3344'))

    def test_zenodo_is_review_only_not_auto_stampable(self):
        self.assertFalse(is_preprint_doi('10.5281/zenodo.1234567'))
        self.assertTrue(is_review_only_preprint_doi('10.5281/zenodo.1234567'))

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


class ShouldAutoExcludePreprintTests(unittest.TestCase):

    def test_preprint_doi_empty_venue_auto_excludes(self):
        self.assertTrue(should_auto_exclude_preprint('10.21203/rs.3.rs-123456/v1', ''))
        self.assertTrue(should_auto_exclude_preprint('10.21203/rs.3.rs-123456/v1', None))

    def test_preprint_doi_preprint_venue_name_auto_excludes(self):
        self.assertTrue(should_auto_exclude_preprint('10.48550/arXiv.2101.00001', 'arXiv'))
        self.assertTrue(should_auto_exclude_preprint('10.13140/RG.2.2.1', 'ResearchGate'))

    def test_peerj_preprints_auto_excludes_with_any_spelling_of_its_name(self):
        for venue in (None, '', 'PeerJ Preprints', 'PeerJ PrePrints'):
            self.assertTrue(should_auto_exclude_preprint('10.7287/peerj.preprints.3344v1', venue), venue)
        self.assertFalse(should_auto_exclude_preprint('10.7287/peerj.preprints.3344v1', 'PeerJ'))

    def test_paper_4742_shape_preprint_doi_real_journal_venue_not_excluded(self):
        # Real-world shape: PaperID 4742 -- a 10.48550 (arXiv) DOI on a
        # paper actually published in CMC (Computers, Materials &
        # Continua). Must NOT be auto-excluded.
        self.assertFalse(should_auto_exclude_preprint(
            '10.48550/arXiv.2001.00001', 'Computers, Materials & Continua'))

    def test_zenodo_never_auto_excludes_even_with_empty_venue(self):
        self.assertFalse(should_auto_exclude_preprint('10.5281/zenodo.1234567', ''))
        self.assertFalse(should_auto_exclude_preprint('10.5281/zenodo.1234567', None))

    def test_non_preprint_doi_never_auto_excludes(self):
        self.assertFalse(should_auto_exclude_preprint('10.1109/ACCESS.2023.1234567', ''))
        self.assertFalse(should_auto_exclude_preprint('10.1109/ACCESS.2023.1234567', 'IEEE Access'))


class PreprintDoiNeedsReviewTests(unittest.TestCase):

    def test_4742_shape_flagged_for_review(self):
        self.assertTrue(preprint_doi_needs_review(
            '10.48550/arXiv.2001.00001', 'Computers, Materials & Continua'))

    def test_zenodo_always_flagged_for_review(self):
        self.assertTrue(preprint_doi_needs_review('10.5281/zenodo.1234567', ''))
        self.assertTrue(preprint_doi_needs_review('10.5281/zenodo.1234567', 'Some Journal'))

    def test_auto_excluded_case_not_also_flagged_for_review(self):
        self.assertFalse(preprint_doi_needs_review('10.21203/rs.3.rs-123456/v1', ''))

    def test_non_preprint_doi_never_flagged(self):
        self.assertFalse(preprint_doi_needs_review('10.1109/ACCESS.2023.1234567', 'IEEE Access'))


if __name__ == '__main__':
    unittest.main()
