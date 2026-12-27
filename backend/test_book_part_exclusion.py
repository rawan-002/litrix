"""No DB, no network -- pure/logic-only tests for book_part_exclusion.py's
functions that don't need a cursor or a live Crossref call.

find_counted_book()/researcher_is_book_author()/fetch_researcher_display_
name() (DB-cursor-based) and fetch_crossref_work() (network) are exercised
indirectly by book_split_audit.py's own real-DB validation run instead --
same convention as test_preprint_filter.py covering only the pure half of
that module's write-path dependency.

Run: cd backend && python -m unittest test_book_part_exclusion -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from book_part_exclusion import (  # noqa: E402
    book_stem_candidates,
    book_stem_candidates_with_kind,
    book_authored_by_researcher,
    crossref_names,
    find_counted_book,
    should_auto_exclude_book_part,
)


class FakeCursor:
    """Minimal stand-in for a psycopg2 cursor: records the executed SQL so
    a test can assert find_counted_book() never filters on "VenueType",
    and returns a canned row."""

    def __init__(self, result_row):
        self.result_row = result_row
        self.last_sql = None

    def execute(self, sql, params=None):
        self.last_sql = sql

    def fetchone(self):
        return self.result_row


class FindCountedBookTests(unittest.TestCase):
    def test_no_venuetype_filter_in_query(self):
        # 2026-12-11 regression: the SCADA Security book (PaperID 5593)
        # carries no "VenueType" = 'Book' at all -- the query must not
        # filter on it, or this exact real-world book would never be
        # found.
        cur = FakeCursor(('10.1002/9781119606383', 5593))
        book_doi, book_paper_id = find_counted_book(cur, '10.1002/9781119606383.ch3', 1)
        self.assertNotIn('VenueType', cur.last_sql)
        self.assertEqual((book_doi, book_paper_id), ('10.1002/9781119606383', 5593))

    def test_no_stem_shape_skips_query_entirely(self):
        cur = FakeCursor(None)
        book_doi, book_paper_id = find_counted_book(cur, '10.1109/ACCESS.2023.1234567', 1)
        self.assertIsNone(cur.last_sql)
        self.assertEqual((book_doi, book_paper_id), (None, None))

    def test_no_row_found(self):
        cur = FakeCursor(None)
        book_doi, book_paper_id = find_counted_book(cur, '10.1002/9781119606383.ch3', 1)
        self.assertEqual((book_doi, book_paper_id), (None, None))


class BookStemCandidatesTests(unittest.TestCase):

    def test_wiley_chapter_suffix(self):
        self.assertIn('10.1002/9781119606383',
                       book_stem_candidates('10.1002/9781119606383.ch3'))

    def test_wiley_refs_suffix(self):
        self.assertIn('10.1002/9781119606383',
                       book_stem_candidates('10.1002/9781119606383.refs'))

    def test_generic_underscore_suffix(self):
        self.assertIn('10.1007/978-3-030-12345-6',
                       book_stem_candidates('10.1007/978-3-030-12345-6_5'))

    def test_generic_hyphen_suffix(self):
        self.assertIn('10.1234/book-isbn',
                       book_stem_candidates('10.1234/book-isbn-5'))

    def test_normalizes_resolver_url_wrapper(self):
        self.assertIn('10.1002/9781119606383',
                       book_stem_candidates('https://doi.org/10.1002/9781119606383.ch3'))

    def test_no_suffix_shape_returns_empty(self):
        self.assertEqual(book_stem_candidates('10.1109/ACCESS.2023.1234567'), [])

    def test_empty_and_none(self):
        self.assertEqual(book_stem_candidates(''), [])
        self.assertEqual(book_stem_candidates(None), [])

    def test_no_duplicate_candidates(self):
        # "...ch3" only matches the .chN pattern once, not also the
        # generic digit-suffix patterns (no trailing "_N"/"-N" present).
        candidates = book_stem_candidates('10.1002/9781119606383.ch3')
        self.assertEqual(len(candidates), len(set(candidates)))

    def test_fmatter_suffix(self):
        self.assertIn('10.1002/9781119606383',
                       book_stem_candidates('10.1002/9781119606383.fmatter'))

    def test_bmatter_suffix(self):
        self.assertIn('10.1002/9781119606383',
                       book_stem_candidates('10.1002/9781119606383.bmatter'))


class BookStemCandidatesWithKindTests(unittest.TestCase):

    def test_chapter_kind(self):
        self.assertIn(('10.1002/9781119606383', 'chapter'),
                       book_stem_candidates_with_kind('10.1002/9781119606383.ch3'))

    def test_references_kind(self):
        self.assertIn(('10.1002/9781119606383', 'references'),
                       book_stem_candidates_with_kind('10.1002/9781119606383.refs'))

    def test_front_matter_kind(self):
        self.assertIn(('10.1002/9781119606383', 'front_matter'),
                       book_stem_candidates_with_kind('10.1002/9781119606383.fmatter'))

    def test_back_matter_kind(self):
        self.assertIn(('10.1002/9781119606383', 'back_matter'),
                       book_stem_candidates_with_kind('10.1002/9781119606383.bmatter'))

    def test_generic_kind(self):
        self.assertIn(('10.1007/978-3-030-12345-6', 'generic'),
                       book_stem_candidates_with_kind('10.1007/978-3-030-12345-6_5'))

    def test_empty_for_no_match(self):
        self.assertEqual(book_stem_candidates_with_kind('10.1109/ACCESS.2023.1234567'), [])

    def test_book_stem_candidates_is_bare_stem_projection(self):
        with_kind = book_stem_candidates_with_kind('10.1002/9781119606383.ch3')
        self.assertEqual(book_stem_candidates('10.1002/9781119606383.ch3'),
                          [stem for stem, _ in with_kind])


class CrossrefNamesTests(unittest.TestCase):

    def test_author_field(self):
        item = {'author': [{'given': 'Najib', 'family': 'Ben Aoun'}, {'given': 'A', 'family': 'Ouaissa'}]}
        self.assertEqual(crossref_names(item, 'author'), ['Najib Ben Aoun', 'A Ouaissa'])

    def test_editor_field(self):
        item = {'editor': [{'given': 'Mariya', 'family': 'Ouaissa'}]}
        self.assertEqual(crossref_names(item, 'editor'), ['Mariya Ouaissa'])

    def test_missing_field_returns_empty(self):
        self.assertEqual(crossref_names({'author': []}, 'editor'), [])

    def test_none_item_returns_empty(self):
        self.assertEqual(crossref_names(None, 'author'), [])

    def test_skips_entries_with_no_usable_name(self):
        item = {'author': [{'given': '', 'family': ''}, {'given': 'Jane', 'family': 'Doe'}]}
        self.assertEqual(crossref_names(item, 'author'), ['Jane Doe'])


class BookAuthoredByResearcherTests(unittest.TestCase):

    def test_researcher_in_author_list(self):
        item = {'author': [{'given': 'Najib', 'family': 'Ben Aoun'}]}
        self.assertTrue(book_authored_by_researcher(item, 'Najib Ben Aoun'))

    def test_researcher_only_in_editor_list_not_authored(self):
        # The 5518 shape: this researcher is a book EDITOR, not an author
        # -- editor credit must never count as authorship evidence.
        item = {'editor': [{'given': 'Najib', 'family': 'Ben Aoun'}]}
        self.assertFalse(book_authored_by_researcher(item, 'Najib Ben Aoun'))

    def test_comma_shaped_researcher_name_still_matches(self):
        item = {'author': [{'given': 'A', 'family': 'Budiarto'}]}
        self.assertTrue(book_authored_by_researcher(item, 'Budiarto, A.'))

    def test_no_item_is_false(self):
        self.assertFalse(book_authored_by_researcher(None, 'Jane Doe'))

    def test_no_researcher_name_is_false(self):
        item = {'author': [{'given': 'Jane', 'family': 'Doe'}]}
        self.assertFalse(book_authored_by_researcher(item, None))
        self.assertFalse(book_authored_by_researcher(item, ''))


class ShouldAutoExcludeBookPartTests(unittest.TestCase):

    def test_matching_stem_true(self):
        self.assertTrue(should_auto_exclude_book_part(
            '10.1002/9781119606383.ch3', '10.1002/9781119606383'))

    def test_unrelated_book_doi_false(self):
        self.assertFalse(should_auto_exclude_book_part(
            '10.1002/9781119606383.ch3', '10.9999/some-other-book'))

    def test_non_part_shaped_doi_false(self):
        self.assertFalse(should_auto_exclude_book_part(
            '10.1109/ACCESS.2023.1234567', '10.1002/9781119606383'))

    def test_missing_inputs_false(self):
        self.assertFalse(should_auto_exclude_book_part('10.1002/9781119606383.ch3', None))
        self.assertFalse(should_auto_exclude_book_part(None, '10.1002/9781119606383'))

    def test_resolver_url_book_doi_still_matches(self):
        self.assertTrue(should_auto_exclude_book_part(
            '10.1002/9781119606383.ch3', 'https://doi.org/10.1002/9781119606383'))


if __name__ == '__main__':
    unittest.main()
