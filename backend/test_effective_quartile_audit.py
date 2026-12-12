"""Unit tests for effective_quartile_audit.py's pure (no DB) functions:
bucket_quartile(), load_resolved_issns(), sjr_2025_for_paper().

DB-touching functions (fetch_official_set(), fetch_departments_by_paper(),
fetch_department_names()) replicate analytics/stats.py's own LATERAL/
department_for_paper() SQL exactly and are validated only by reading
that SQL, same convention as validate_journal_rankings.py's own
fetch_all_rankings().
"""
import csv
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from effective_quartile_audit import (  # noqa: E402
    bucket_quartile,
    load_resolved_issns,
    sjr_2025_for_paper,
)


class BucketQuartileTests(unittest.TestCase):
    def test_q1_through_q4_uppercased(self):
        for q in ('Q1', 'Q2', 'Q3', 'Q4', 'q1', 'q4'):
            self.assertEqual(bucket_quartile(q), q.upper())

    def test_none_and_blank_are_unranked(self):
        self.assertEqual(bucket_quartile(None), 'unranked')
        self.assertEqual(bucket_quartile(''), 'unranked')
        self.assertEqual(bucket_quartile('   '), 'unranked')

    def test_scimago_dash_is_unranked_not_other(self):
        # '-' is SCImago's own literal "no quartile" marker (e.g.
        # "Journal of Physics: Conference Series", ISSN 17426588) --
        # production run 2026-12-12 found 82 papers bucketed as a
        # meaningless 'other' before this fix.
        self.assertEqual(bucket_quartile('-'), 'unranked')

    def test_genuinely_unexpected_value_is_other(self):
        self.assertEqual(bucket_quartile('Q5'), 'other')


class LoadResolvedIssnsTests(unittest.TestCase):
    def _write(self, rows, fieldnames):
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                         encoding='utf-8', newline='')
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
        f.close()
        self.addCleanup(os.remove, f.name)
        return f.name

    def test_combines_issnl_and_issns_without_duplicates(self):
        path = self._write(
            [{'PaperID': '42', 'ResolvedIssnL': '1757-8981', 'ResolvedIssns': '17578981, 20991111'}],
            ['PaperID', 'ResolvedIssnL', 'ResolvedIssns'],
        )
        out = load_resolved_issns(path)
        self.assertEqual(out[42], ['17578981', '20991111'])

    def test_blank_row_is_skipped(self):
        path = self._write(
            [{'PaperID': '1', 'ResolvedIssnL': '', 'ResolvedIssns': ''}],
            ['PaperID', 'ResolvedIssnL', 'ResolvedIssns'],
        )
        self.assertEqual(load_resolved_issns(path), {})

    def test_missing_file_returns_empty_dict(self):
        self.assertEqual(load_resolved_issns('/no/such/file.csv'), {})


class Sjr2025ForPaperTests(unittest.TestCase):
    def setUp(self):
        self.idx = {2025: {
            '21914281': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Arabian J. Sci. Eng.'},
        }}

    def test_own_issn_match_wins_without_needing_resolved(self):
        q, issn, field = sjr_2025_for_paper(['21914281', None], [], self.idx)
        self.assertEqual((q, issn, field), ('Q1', '21914281', 'OwnIssn'))

    def test_falls_back_to_resolved_issn_when_own_issn_not_in_sjr(self):
        q, issn, field = sjr_2025_for_paper(['00000000', None], ['21914281'], self.idx)
        self.assertEqual((q, issn, field), ('Q1', '21914281', 'ResolvedIssn'))

    def test_nothing_resolves_returns_none(self):
        q, issn, field = sjr_2025_for_paper(['00000000'], ['00000001'], self.idx)
        self.assertEqual((q, issn, field), (None, None, ''))

    def test_own_issn_checked_before_resolved_even_if_resolved_also_matches(self):
        idx = {2025: {
            '11111111': {'quartile': 'Q2', 'sjr': 0.5, 'title': 'Own'},
            '22222222': {'quartile': 'Q4', 'sjr': 0.1, 'title': 'Resolved'},
        }}
        q, issn, field = sjr_2025_for_paper(['11111111'], ['22222222'], idx)
        self.assertEqual((q, issn, field), ('Q2', '11111111', 'OwnIssn'))


if __name__ == '__main__':
    unittest.main()
