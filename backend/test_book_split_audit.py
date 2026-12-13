"""Unit tests for book_split_audit.py's pure (no DB/network) functions.

DB/network-touching functions (fetch_doid_researchpaper_rows(),
fetch_authors_with_names(), the main() grouping pipeline) are validated
only via a real run against litrix_mt_test, same convention as
test_book_part_exclusion.py.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from book_split_audit import (  # noqa: E402
    chapter_author_sets_diverge,
    classify_book_authorship,
    first_isbn,
    parent_doi_or_isbn,
    propose_book_verification_from_chapters,
)


class ChapterAuthorSetsDivergeTests(unittest.TestCase):

    def test_fewer_than_two_nonempty_lists_never_diverge(self):
        self.assertFalse(chapter_author_sets_diverge([]))
        self.assertFalse(chapter_author_sets_diverge([['Jane Doe']]))
        self.assertFalse(chapter_author_sets_diverge([['Jane Doe'], []]))

    def test_identical_author_sets_do_not_diverge(self):
        self.assertFalse(chapter_author_sets_diverge([['Jane Doe', 'John Roe'], ['Jane Doe', 'John Roe']]))

    def test_disjoint_author_sets_diverge(self):
        # PaperID 3936's exact shape: chapter 3995's authors share only
        # the common editor (Budiarto) with chapter 4296's -- clearly two
        # different author teams.
        self.assertTrue(chapter_author_sets_diverge([
            ['Deris Budiarto', 'Mohammed Alahmadi', 'Nabeel Alwajeeh', 'Priya Mohanan'],
            ['Deris Budiarto', 'Khalid Alharthi', 'Ali Alzahrani', 'Omar Aldmour'],
        ]))

    def test_three_lists_two_disjoint_still_diverge(self):
        self.assertTrue(chapter_author_sets_diverge([
            ['Jane Doe'], ['Jane Doe'], ['Someone Else Entirely'],
        ]))


class ClassifyBookAuthorshipTests(unittest.TestCase):

    def test_editor_field_non_empty_is_edited_even_with_monograph_type(self):
        # the exact bug: an 'author' field being non-empty must never win
        # over a non-empty 'editor' field, regardless of 'type'.
        item = {'type': 'monograph', 'editor': [{'given': 'D', 'family': 'Budiarto'}],
                'author': [{'given': 'D', 'family': 'Budiarto'}]}
        self.assertEqual(classify_book_authorship(item, []), 'EDITED')

    def test_regression_3936_igi_global_is_edited(self):
        # PaperID 3936 (IGI Global, 10.4018/978-1-5225-2799-2): Budiarto
        # is Crossref's editor, not author; chapters 3995/4296 have
        # different author sets. Must be EDITED.
        item = {
            'type': 'book',
            'editor': [{'given': 'Deris', 'family': 'Budiarto'}],
            'author': [{'given': 'Deris', 'family': 'Budiarto'}],
        }
        chapter_author_lists = [
            ['Mohammed Alahmadi', 'Nabeel Alwajeeh', 'Priya Mohanan', 'Deris Budiarto'],
            ['Khalid Alharthi', 'Ali Alzahrani', 'Omar Aldmour', 'Dani Stiawan', 'Imam Pasha', 'Deris Budiarto'],
        ]
        self.assertEqual(classify_book_authorship(item, chapter_author_lists), 'EDITED')

    def test_regression_scada_monograph_is_authored(self):
        # SCADA Security (Wiley, 10.1002/9781119606383): true monograph,
        # no editor field, chapters share the book's own authors.
        item = {'type': 'monograph', 'author': [{'given': 'Rashed', 'family': 'Karim'}]}
        chapter_author_lists = [['Rashed Karim'], ['Rashed Karim']]
        self.assertEqual(classify_book_authorship(item, chapter_author_lists), 'AUTHORED')

    def test_regression_5595_iet_standalone_author_match_is_authored(self):
        # PaperID 5595 (IET, 10.1049/pbpc032e): no editor field, Adil
        # Fahad is in the book's own Crossref author list, no separately
        # tracked chapters to contradict it (standalone-book shape).
        item = {'type': 'book', 'author': [{'given': 'Adil', 'family': 'Fahad'}]}
        self.assertEqual(classify_book_authorship(item, []), 'AUTHORED')

    def test_edited_book_type_alone_with_no_editor_field_is_unknown(self):
        # 2026-12-12 rule change: 'type' only grants AUTHORED (via
        # 'monograph'); it never grants EDITED on its own anymore --
        # EDITED now always requires either a real editor field or
        # diverging chapters ("whatever the work type says" per the
        # user's own fix instruction). A work genuinely typed
        # 'edited-book' with no editor field and no chapters at all is an
        # unrealistic edge case Crossref would never actually produce;
        # UNKNOWN (never guessed) is correct here.
        self.assertEqual(classify_book_authorship({'type': 'edited-book'}, []), 'UNKNOWN')

    def test_edited_book_type_with_editor_field_is_edited(self):
        item = {'type': 'edited-book', 'editor': [{'given': 'J', 'family': 'Doe'}]}
        self.assertEqual(classify_book_authorship(item, []), 'EDITED')

    def test_diverging_chapters_is_edited_even_without_editor_field(self):
        item = {'type': 'book', 'author': [{'given': 'J', 'family': 'Doe'}]}
        chapter_author_lists = [['Jane Doe'], ['Someone Else Entirely']]
        self.assertEqual(classify_book_authorship(item, chapter_author_lists), 'EDITED')

    def test_book_type_author_field_present_chapters_agree_is_authored(self):
        item = {'type': 'book', 'author': [{'given': 'J', 'family': 'Doe'}]}
        self.assertEqual(classify_book_authorship(item, [['Jane Doe']]), 'AUTHORED')

    def test_book_type_no_author_no_editor_no_chapters_is_unknown(self):
        item = {'type': 'book'}
        self.assertEqual(classify_book_authorship(item, []), 'UNKNOWN')

    def test_unresolved_book_with_no_chapter_evidence_is_unknown(self):
        self.assertEqual(classify_book_authorship(None, []), 'UNKNOWN')

    def test_unresolved_book_with_diverging_chapters_is_edited(self):
        self.assertEqual(
            classify_book_authorship(None, [['Jane Doe'], ['Someone Else Entirely']]), 'EDITED')

    def test_unresolved_book_with_agreeing_chapters_is_unknown(self):
        # no book-level author field to compare against at all -> never
        # guessed into AUTHORED just because the chapters agree with
        # each other.
        self.assertEqual(classify_book_authorship(None, [['Jane Doe'], ['Jane Doe']]), 'UNKNOWN')

    def test_nothing_at_all_is_unknown(self):
        self.assertEqual(classify_book_authorship(None, []), 'UNKNOWN')

    def test_resolved_book_no_author_no_editor_no_chapters_is_unknown(self):
        self.assertEqual(classify_book_authorship({'type': 'book'}, []), 'UNKNOWN')


class ProposeBookVerificationFromChaptersTests(unittest.TestCase):

    def test_identical_nonempty_sets_proposes_true(self):
        self.assertTrue(propose_book_verification_from_chapters(
            'AUTHORED', None, [frozenset({1, 2}), frozenset({1, 2})]))

    def test_already_verified_is_false(self):
        self.assertFalse(propose_book_verification_from_chapters(
            'AUTHORED', True, [frozenset({1, 2})]))

    def test_edited_book_is_false(self):
        self.assertFalse(propose_book_verification_from_chapters(
            'EDITED', None, [frozenset({1, 2})]))

    def test_disagreeing_author_sets_is_false(self):
        self.assertFalse(propose_book_verification_from_chapters(
            'AUTHORED', None, [frozenset({1, 2}), frozenset({3})]))

    def test_no_chapter_evidence_is_false(self):
        self.assertFalse(propose_book_verification_from_chapters('AUTHORED', None, []))

    def test_only_empty_sets_is_false(self):
        self.assertFalse(propose_book_verification_from_chapters(
            'AUTHORED', False, [frozenset(), frozenset()]))

    def test_single_verified_chapter_with_authors_proposes_true(self):
        self.assertTrue(propose_book_verification_from_chapters(
            'AUTHORED', None, [frozenset({5})]))

    def test_pending_none_affiliation_still_eligible(self):
        # AffiliationVerified NULL/pending (the 5593 shape) is eligible --
        # only an actual True blocks the proposal.
        self.assertTrue(propose_book_verification_from_chapters(
            'AUTHORED', None, [frozenset({1})]))


class FirstIsbnTests(unittest.TestCase):

    def test_normalizes_and_strips_punctuation(self):
        self.assertEqual(first_isbn({'ISBN': ['978-1-119-60638-3']}), '9781119606383')

    def test_none_item_returns_none(self):
        self.assertIsNone(first_isbn(None))

    def test_no_isbn_field_returns_none(self):
        self.assertIsNone(first_isbn({}))

    def test_skips_blank_entries(self):
        self.assertEqual(first_isbn({'ISBN': ['', '978-0-13-468599-1']}), '9780134685991')


class ParentDoiOrIsbnTests(unittest.TestCase):

    def test_relation_is_part_of_resolver_url_normalized(self):
        item = {'relation': {'is-part-of': [
            {'id-type': 'doi', 'id': 'https://doi.org/10.1002/9781119606383'},
        ]}}
        parent_doi, parent_isbn = parent_doi_or_isbn(item)
        self.assertEqual(parent_doi, '10.1002/9781119606383')

    def test_falls_back_to_isbn_when_no_relation(self):
        item = {'ISBN': ['978-1-119-60638-3']}
        parent_doi, parent_isbn = parent_doi_or_isbn(item)
        self.assertIsNone(parent_doi)
        self.assertEqual(parent_isbn, '9781119606383')

    def test_none_item_returns_none_none(self):
        self.assertEqual(parent_doi_or_isbn(None), (None, None))


if __name__ == '__main__':
    unittest.main()
