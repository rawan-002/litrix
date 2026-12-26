"""No DB, no network -- pure regex/logic tests for non_paper_filter.py.

Run: cd backend && python -m unittest test_non_paper_filter -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from non_paper_filter import (  # noqa: E402
    classify_non_paper_title, matches_ieee_footer, matches_title_pattern,
    is_known_venue_title, is_dataset_doi, non_paper_type,
)


class TitlePatternRegressionTests(unittest.TestCase):
    """2026-12-09 production review -- real papers that must NOT match
    the tightened 'index' sub-pattern."""

    def test_h_index_does_not_match(self):
        self.assertFalse(matches_title_pattern('H-Index'))

    def test_gini_index_does_not_match(self):
        self.assertFalse(matches_title_pattern('GINI Index'))

    def test_water_quality_index_does_not_match(self):
        self.assertFalse(matches_title_pattern('A Study on Water Quality Index'))

    def test_goodness_of_fit_index_does_not_match(self):
        self.assertFalse(matches_title_pattern('A Goodness-of-Fit Index for Model Selection'))

    def test_compound_hyphenated_index_does_not_match(self):
        self.assertFalse(matches_title_pattern('Citation Impact H-Index Review'))

    def test_whole_title_index_matches(self):
        self.assertTrue(matches_title_pattern('Index'))

    def test_whole_title_index_uppercase_matches(self):
        self.assertTrue(matches_title_pattern('INDEX'))

    def test_trailing_dash_space_index_subtitle_matches(self):
        self.assertTrue(matches_title_pattern('Proceedings Volume 5 - Index'))

    def test_trailing_em_dash_index_subtitle_matches(self):
        self.assertTrue(matches_title_pattern('Journal of X 2019 — Index'))

    def test_empty_and_none(self):
        self.assertFalse(matches_title_pattern(''))
        self.assertFalse(matches_title_pattern(None))


class TitlePatternOtherSignalsTests(unittest.TestCase):

    def test_committee(self):
        self.assertTrue(matches_title_pattern('Cyber-Security Track Committee'))

    def test_chairs(self):
        self.assertTrue(matches_title_pattern('Workshop Chairs'))

    def test_editorial_board(self):
        self.assertTrue(matches_title_pattern('Editorial Board-IJSTR'))

    def test_call_for_papers(self):
        self.assertTrue(matches_title_pattern('Open Call for Papers'))

    def test_acknowledgement_to_reviewers(self):
        self.assertTrue(matches_title_pattern('Acknowledgement to Reviewers of Mathematics in 2019'))

    def test_acknowledgment_american_spelling(self):
        self.assertTrue(matches_title_pattern('Acknowledgment to Reviewers'))

    def test_proceedings_of(self):
        self.assertTrue(matches_title_pattern('Proceedings of the 2019 International Conference'))

    def test_erratum(self):
        self.assertTrue(matches_title_pattern('Erratum to: A Novel Approach'))

    def test_corrigendum(self):
        self.assertTrue(matches_title_pattern('Corrigendum to a prior study'))

    def test_real_paper_does_not_match(self):
        self.assertFalse(matches_title_pattern(
            'A Novel Deep Learning Approach for Intrusion Detection in IoT Networks'))

    def test_correction_to_matches(self):
        # 2026-12-09 -- PaperID 5365, missed by the original signal.
        self.assertTrue(matches_title_pattern(
            'Correction to: Blockchain-assisted secure data sharing'))

    def test_correction_colon_matches(self):
        self.assertTrue(matches_title_pattern('Correction: A prior study revisited'))

    def test_publisher_correction_matches(self):
        self.assertTrue(matches_title_pattern('Publisher Correction: A prior study revisited'))

    def test_author_correction_matches(self):
        self.assertTrue(matches_title_pattern('Author Correction: A prior study revisited'))

    def test_erratum_to_matches(self):
        self.assertTrue(matches_title_pattern('Erratum to: A Novel Approach'))

    def test_error_correction_codes_does_not_match(self):
        # Must NOT match -- "correction" merely appears mid-title as a
        # real topic, the title does not START WITH it.
        self.assertFalse(matches_title_pattern(
            'Error correction codes for noisy quantum channels'))

    def test_retraction_does_not_match_correction_signal(self):
        # Retractions are a formally distinct record type, deliberately
        # NOT folded into this signal.
        self.assertFalse(matches_title_pattern('Retraction of: A prior study'))

    def test_journal_name_as_title_does_not_match_pattern(self):
        # Caught by is_known_venue_title() instead, not the phrase pattern.
        self.assertFalse(matches_title_pattern('International Journal of Engineering & Advanced Technology'))
        self.assertFalse(matches_title_pattern('Human Computer Interaction'))


class IeeeFooterTests(unittest.TestCase):

    def test_typical_footer_matches(self):
        self.assertTrue(matches_ieee_footer(
            '979-8-3503-1234-5/$31.00 ©2023 IEEE | DOI: 10.1109/EXAMPLE.2023.1234567'))

    def test_real_paper_does_not_match(self):
        self.assertFalse(matches_ieee_footer(
            'A Novel Deep Learning Approach for Intrusion Detection in IoT Networks'))

    def test_empty_and_none(self):
        self.assertFalse(matches_ieee_footer(''))
        self.assertFalse(matches_ieee_footer(None))


class KnownVenueTitleTests(unittest.TestCase):

    def test_matches_case_insensitive_trimmed(self):
        venues = {'international journal of engineering & advanced technology'}
        self.assertTrue(is_known_venue_title(
            '  International Journal of Engineering & Advanced Technology  ', venues))

    def test_no_match(self):
        venues = {'international journal of engineering & advanced technology'}
        self.assertFalse(is_known_venue_title('A Real Paper Title', venues))

    def test_empty_venue_set(self):
        self.assertFalse(is_known_venue_title('Human Computer Interaction', set()))
        self.assertFalse(is_known_venue_title('Human Computer Interaction', None))


class IsDatasetDoiTests(unittest.TestCase):

    def test_mendeley_data_prefix(self):
        self.assertTrue(is_dataset_doi('10.17632/abc123xyz.1'))

    def test_zenodo_prefix(self):
        self.assertTrue(is_dataset_doi('10.5281/zenodo.1234567'))

    def test_case_and_whitespace_insensitive(self):
        self.assertTrue(is_dataset_doi('  10.17632/ABC123.1  '))

    def test_real_paper_doi_not_flagged(self):
        self.assertFalse(is_dataset_doi('10.1109/access.2020.3009169'))

    def test_none_and_empty_safe(self):
        self.assertFalse(is_dataset_doi(None))
        self.assertFalse(is_dataset_doi(''))


class ClassifyNonPaperTitleTests(unittest.TestCase):

    def test_title_pattern_wins_first(self):
        self.assertEqual(classify_non_paper_title('Workshop Chairs'), 'title_pattern')

    def test_ieee_footer(self):
        self.assertEqual(
            classify_non_paper_title('979-8-3503-1234-5/$31.00 ©2023 IEEE | DOI: 10.1109/X'),
            'ieee_footer')

    def test_venue_name_match(self):
        venues = {'human computer interaction'}
        self.assertEqual(classify_non_paper_title('Human Computer Interaction', venues), 'venue_name_match')

    def test_real_paper_returns_none(self):
        self.assertIsNone(classify_non_paper_title(
            'A Novel Deep Learning Approach for Intrusion Detection in IoT Networks',
            {'some other venue'}))

    def test_h_index_returns_none(self):
        self.assertIsNone(classify_non_paper_title('H-Index', set()))


class OpenAlexTypeTests(unittest.TestCase):
    def test_each_non_paper_type(self):
        for kind in ('software', 'dataset', 'paratext', 'supplementary-materials', 'peer-review', 'erratum',
                     'retraction', 'study-registration'):
            self.assertEqual(non_paper_type({'type': kind}), kind)
        self.assertEqual(non_paper_type({'type': ' Software '}), 'software')

    def test_papers_unknown_and_missing_types_are_let_through(self):
        for kind in ('article', 'preprint', 'review', 'book-chapter', 'other', 'something-new', '', None):
            self.assertIsNone(non_paper_type({'type': kind}))
        self.assertIsNone(non_paper_type({}))

    def test_doi_prefix_alone_never_counts(self):
        self.assertIsNone(non_paper_type({'type': 'article', 'doi': 'https://doi.org/10.5281/zenodo.1'}))
        self.assertIsNone(non_paper_type({'doi': 'https://doi.org/10.5281/zenodo.1'}))


if __name__ == '__main__':
    unittest.main()
