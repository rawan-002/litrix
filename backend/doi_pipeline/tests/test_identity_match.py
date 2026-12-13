"""Unit tests for doi_pipeline/identity_match.py -- pure functions, no I/O.

Covers the shared DOI-identity matching rule (2026-12-07) used by
affiliation_verifier.py::resolve_doi_by_title(), paper_submission_service.
detect_doi_identity_conflict(), and audit_doi_identity_network.py.

Run directly:
    python backend/doi_pipeline/tests/test_identity_match.py
Or via pytest (if installed):
    python -m pytest backend/doi_pipeline/tests -q
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # doi_pipeline/

from identity_match import (  # noqa: E402
    author_lists_overlap,
    author_name_lists_overlap,
    doi_identity_match,
    name_in_list,
    parse_name,
    parse_name_candidates,
    split_author_list,
)

SHAHRAKI_ET_AL = ["Reza Shahraki", "Amin Abbasi", "Alex Taherkordi", "Caroline Jurcut"]

# The real PaperID 5973 shape -- one unsplit, numbered Scholar author
# string (quoted verbatim in the production bug report).
PAPERID_5973_AUTHORS_RAW = (
    "DAS 1Dr. D. Haripriya, 2Mahmoud Abou Ghaly, 3A. Deepak, 4Kamal Sharma"
)


class SplitAuthorListTests(unittest.TestCase):
    def test_strips_leading_numbering_fused_and_spaced(self):
        self.assertEqual(
            split_author_list("1Dr. D. Haripriya, 2Mahmoud Abou Ghaly"),
            ["Dr. D. Haripriya", "Mahmoud Abou Ghaly"],
        )

    def test_drops_bare_truncation_marker_piece(self):
        self.assertEqual(
            split_author_list("John Smith, Jane Doe, ..."),
            ["John Smith", "Jane Doe"],
        )

    def test_strips_trailing_ellipsis_fused_onto_last_piece(self):
        self.assertEqual(
            split_author_list("John Smith, Jane Doe..."),
            ["John Smith", "Jane Doe"],
        )

    def test_empty_or_none_is_empty_list(self):
        self.assertEqual(split_author_list(None), [])
        self.assertEqual(split_author_list(''), [])

    def test_merges_surname_comma_initials_order(self):
        # 2026-12-08 hotfix: "Krichen, M." must not become two bogus
        # authors ("Krichen" with no initial, and a bare "M.").
        self.assertEqual(
            split_author_list("Krichen, M., Alghamdi, A."),
            ["M. Krichen", "A. Alghamdi"],
        )

    def test_does_not_merge_two_ordinary_names(self):
        # Neither side of the comma looks like an initials blob -- no
        # merge should happen.
        self.assertEqual(
            split_author_list("John Smith, Jane Doe"),
            ["John Smith", "Jane Doe"],
        )


class ParseNameTests(unittest.TestCase):
    def test_given_and_family(self):
        self.assertEqual(parse_name("John Smith"), ('j', 'smith'))

    def test_honorific_dropped_not_mistaken_for_initial(self):
        # "Dr. D. Haripriya": "dr" is stripped as a honorific, leaving
        # "d" as the given-name initial and "haripriya" as the surname.
        self.assertEqual(parse_name("Dr. D. Haripriya"), ('d', 'haripriya'))

    def test_single_letter_initial_is_kept(self):
        # 2026-12-08 hotfix: a single-letter given-name initial ("A.")
        # must survive -- it is real given-name evidence, not noise.
        self.assertEqual(parse_name("A. Deepak"), ('a', 'deepak'))

    def test_bare_initials_style_name_keeps_initial(self):
        self.assertEqual(parse_name("M Krichen"), ('m', 'krichen'))

    def test_multi_letter_initials_blob_uses_only_first_letter(self):
        # "AB Hassanat" -- "AB" is a compressed "A. B." -- only the first
        # letter is ever used as the comparison initial.
        self.assertEqual(parse_name("AB Hassanat"), ('a', 'hassanat'))
        self.assertEqual(parse_name("MI Krichen"), ('m', 'krichen'))

    def test_bare_surname_no_initial(self):
        self.assertEqual(parse_name("Ghaly"), ('', 'ghaly'))

    def test_unparseable_is_empty(self):
        self.assertEqual(parse_name("123"), ('', ''))


class AuthorListsOverlapTests(unittest.TestCase):
    def test_paperid_5973_shares_zero_authors_with_unrelated_paper(self):
        # The exact production case: must fail, 0 of 4.
        self.assertFalse(author_lists_overlap(PAPERID_5973_AUTHORS_RAW, SHAHRAKI_ET_AL))

    def test_true_match_with_scholar_list_truncated_by_ellipsis(self):
        # Scholar only shows 2 of the paper's 4 real authors, truncated --
        # both shown names DO appear among the DOI's real authorships.
        our_raw = "John Smith, Jane Doe, ..."
        candidate = ["John Smith", "Jane Doe", "Extra Author", "Another One"]
        self.assertTrue(author_lists_overlap(our_raw, candidate))

    def test_same_title_different_paper_sharing_only_one_coincidental_name(self):
        # 3-author lists on both sides, only the first author coincides
        # (same name, same initial) -- 1 match is below the >=2 floor.
        our_raw = "Ahmed Alghamdi, Mohammed Saad, Khalid Nasser"
        candidate = ["Ahmed Alghamdi", "Faisal Omar", "Nora Qasim"]
        self.assertFalse(author_lists_overlap(our_raw, candidate))

    def test_single_author_matching_surname_and_initial(self):
        self.assertTrue(author_lists_overlap("Ahmed Alghamdi", ["Ahmed Alghamdi"]))

    def test_single_author_same_surname_different_initial_does_not_match(self):
        # Surname alone is never enough, even in the single-author case.
        self.assertFalse(author_lists_overlap("Ahmed Alghamdi", ["Yousef Alghamdi"]))

    def test_missing_evidence_on_either_side_is_no_match(self):
        self.assertFalse(author_lists_overlap(None, SHAHRAKI_ET_AL))
        self.assertFalse(author_lists_overlap("Ahmed Alghamdi", []))
        self.assertFalse(author_lists_overlap("", []))

    def test_two_name_lists_require_full_overlap_not_just_fifty_percent(self):
        # shorter_len == 2: the ">=2 matches" floor dominates over the
        # 50% threshold (which alone would only require 1).
        our_raw = "John Smith, Jane Doe"
        candidate_one_match = ["John Smith", "Someone Else"]
        candidate_both_match = ["John Smith", "Jane Doe"]
        self.assertFalse(author_lists_overlap(our_raw, candidate_one_match))
        self.assertTrue(author_lists_overlap(our_raw, candidate_both_match))

    def test_dedup_prevents_duplicate_evidence_from_inflating_required_overlap(self):
        # 2026-12-08 hotfix: the SAME real author appearing twice in
        # our_raw (e.g. once via AuthorNameRaw text, once via a
        # separately-concatenated linked-user name) must not inflate
        # len(ours) to 2 and wrongly demand >=2 matches -- deduplicated,
        # this is a genuine single-author list (>=1 match required).
        our_raw = "John Smith, John Smith"
        candidate = ["John Smith", "Other Person", "Another Person"]
        self.assertTrue(author_lists_overlap(our_raw, candidate))

    def test_scholar_initials_style_list_matches_full_openalex_names(self):
        # 2026-12-08 production hotfix case: Scholar's compressed
        # "INITIALS SURNAME" list (truncated with "...") against
        # OpenAlex's real full names.
        our_raw = "AB Hassanat, AA Alkasasbeh, E Alkafaween, O Lasassmeh, ..."
        candidate = [
            "Ahmad B. Hassanat", "Ahmad A. Alkasasbeh", "Esra Alkafaween",
            "Omar Lasassmeh", "Khalid Al-Shamaileh",
        ]
        self.assertTrue(author_lists_overlap(our_raw, candidate))

    def test_single_initial_matches_full_given_name(self):
        self.assertTrue(author_lists_overlap("M Krichen", ["Moez Krichen"]))

    def test_same_surname_different_initial_is_a_different_person(self):
        self.assertFalse(author_lists_overlap("A Alghamdi", ["K Alghamdi"]))


class ParseNameCandidatesTests(unittest.TestCase):
    def test_plain_name_one_candidate(self):
        self.assertEqual(parse_name_candidates("John Smith"), {('j', 'smith')})

    def test_comma_shaped_name_gets_swapped_candidate_too(self):
        # "Budiarto, A." -- parse_name() alone would wrongly take "A" as
        # the surname; the comma-swapped parse recovers ('a', 'budiarto').
        self.assertIn(('a', 'budiarto'), parse_name_candidates("Budiarto, A."))

    def test_no_comma_has_no_swapped_candidate(self):
        self.assertEqual(len(parse_name_candidates("John Smith")), 1)

    def test_unparseable_name_has_no_candidates(self):
        self.assertEqual(parse_name_candidates("123"), set())

    def test_empty_and_none(self):
        self.assertEqual(parse_name_candidates(""), set())


class NameInListTests(unittest.TestCase):
    def test_budiarto_3995_shape_matches_in_either_order(self):
        self.assertTrue(name_in_list("Budiarto, A.", ["A. Budiarto", "John Doe"]))
        self.assertTrue(name_in_list("A. Budiarto", ["Budiarto, A.", "John Doe"]))

    def test_no_match_in_list(self):
        self.assertFalse(name_in_list("Budiarto, A.", ["John Doe"]))

    def test_empty_researcher_name_is_false(self):
        self.assertFalse(name_in_list("", ["John Doe"]))

    def test_empty_candidate_list_is_false(self):
        self.assertFalse(name_in_list("John Doe", []))
        self.assertFalse(name_in_list("John Doe", None))


class AuthorNameListsOverlapTests(unittest.TestCase):
    def test_overlapping_lists_true(self):
        a = ["John Smith", "Jane Doe", "A. Budiarto"]
        b = ["J. Smith", "Jane Doe"]
        self.assertTrue(author_name_lists_overlap(a, b))

    def test_comma_shaped_entry_on_either_side_still_matches(self):
        self.assertTrue(author_name_lists_overlap(["Budiarto, A."], ["A. Budiarto"]))

    def test_disjoint_lists_false(self):
        self.assertFalse(author_name_lists_overlap(["John Smith"], ["Unrelated Person"]))

    def test_single_name_each_side_requires_that_one_match(self):
        self.assertTrue(author_name_lists_overlap(["Ahmed Alghamdi"], ["Ahmed Alghamdi"]))
        self.assertFalse(author_name_lists_overlap(["Ahmed Alghamdi"], ["Yousef Alghamdi"]))

    def test_missing_evidence_either_side_is_no_match(self):
        self.assertFalse(author_name_lists_overlap([], ["Jane Doe"]))
        self.assertFalse(author_name_lists_overlap(["Jane Doe"], []))
        self.assertFalse(author_name_lists_overlap(None, ["Jane Doe"]))


class DoiIdentityMatchTests(unittest.TestCase):
    SHARED_TITLE = 'A Deep Learning Approach For Network Traffic Classification'

    def test_missing_year_on_our_side_is_no_match(self):
        self.assertFalse(doi_identity_match(
            self.SHARED_TITLE, None, "Ahmed Alghamdi",
            self.SHARED_TITLE, 2022, ["Ahmed Alghamdi"],
        ))

    def test_missing_year_on_candidate_side_is_no_match(self):
        self.assertFalse(doi_identity_match(
            self.SHARED_TITLE, 2022, "Ahmed Alghamdi",
            self.SHARED_TITLE, None, ["Ahmed Alghamdi"],
        ))

    def test_year_gap_too_large_is_no_match_even_with_perfect_author_overlap(self):
        self.assertFalse(doi_identity_match(
            self.SHARED_TITLE, 2024, "Ahmed Alghamdi",
            self.SHARED_TITLE, 2022, ["Ahmed Alghamdi"],
        ))

    def test_low_title_similarity_is_no_match_even_with_year_and_author_evidence(self):
        self.assertFalse(doi_identity_match(
            "A completely unrelated paper about plant biology", 2022, "Ahmed Alghamdi",
            self.SHARED_TITLE, 2022, ["Ahmed Alghamdi"],
        ))

    def test_genuine_match_passes_all_three_legs(self):
        self.assertTrue(doi_identity_match(
            self.SHARED_TITLE, 2022, "Ahmed Alghamdi, Mohammed Saad",
            self.SHARED_TITLE, 2022, ["Ahmed Alghamdi", "Mohammed Saad"],
        ))

    def test_paperid_5973_fails_despite_matching_title_and_year(self):
        # Isolates leg 3: title and year are made to agree on purpose, so
        # only the zero-author-overlap leg can be the reason this fails.
        self.assertFalse(doi_identity_match(
            self.SHARED_TITLE, 2022, PAPERID_5973_AUTHORS_RAW,
            self.SHARED_TITLE, 2022, SHAHRAKI_ET_AL,
        ))


if __name__ == '__main__':
    unittest.main(verbosity=2)
