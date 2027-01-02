"""openalex_new_papers.py: a list of works that was cut or could not be read is
never taken for a member's complete list (openalex_works_with_status() and
process_researcher()'s Gate 1). The reading itself: test_openalex_works.py.

Run: cd backend && python test_openalex_new_papers.py

No DB, no network: openalex_get is mocked and .env is off.
"""
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import dotenv
dotenv.load_dotenv = lambda *a, **k: False

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scrapers'))

from openalex_new_papers import (  # noqa: E402
    FETCH_FAILED, PAGINATION_COMPLETE, PAGINATION_INCOMPLETE,
    openalex_works_with_status, process_researcher,
)
import orcid  # noqa: E402
import openalex_works  # noqa: E402
from test_openalex_works import FakeOpenAlex, works as dated_works  # noqa: E402


def _page(results, count=None):
    return {'results': results, 'meta': {'count': len(results) if count is None else count}}


def _work(i):
    return {'id': f'https://openalex.org/W{i}', 'title': f'Work {i}', 'doi': None}


class WorksListTests(unittest.TestCase):
    """The two functions that read an author's works."""

    def setUp(self):
        p = patch.object(openalex_works.time, 'sleep')
        p.start()
        self.addCleanup(p.stop)

    def read(self, works, fail=()):
        """(number of works, status) of this script; what orcid.py returns and prints."""
        api, out = FakeOpenAlex(works, fail), io.StringIO()
        with patch('openalex_new_papers.openalex_get', api):
            found, status = openalex_works_with_status('A1')
        other = FakeOpenAlex(works, fail)
        with patch.object(orcid, 'openalex_get', other), redirect_stdout(out):
            self.assertEqual(orcid.openalex_works_by_author_id('A1'), found)
        self.assertEqual(api.filters, other.filters)
        self.assertTrue(all(f.startswith('author.id:A1') for f in api.filters))
        return len(found), status, out.getvalue()

    def test_a_complete_list(self):
        for number in (0, 200, 201, 700):
            with self.subTest(number):
                self.assertEqual(self.read(dated_works(number)), (number, PAGINATION_COMPLETE, ''))

    def test_a_list_that_is_not_complete_says_so(self):
        one_day = dated_works(201, days=0)
        number, status, out = self.read(one_day)
        self.assertEqual((number, status), (200, PAGINATION_INCOMPLETE))
        self.assertIn('WARNING: the works list of A1 is not complete (pagination_incomplete): only 200', out)
        number, status, out = self.read(dated_works(700), fail=(1,))
        self.assertEqual((number, status), (0, FETCH_FAILED))
        self.assertIn('(fetch_failed): only 0', out)


class ProcessResearcherGateTests(unittest.TestCase):
    """process_researcher()'s integration of the new Gate 1 -- proves an
    incomplete/failed fetch never reaches 'applied'/'dry_run' and never
    updates LastSyncedAt, exactly like the existing suspected_fetch_failure
    contract for Gate 2 (the expected_count comparison)."""

    class _FakeCursor:
        """Minimal cursor that records every SQL statement executed, so a
        test can assert LastSyncedAt was (or wasn't) ever touched, without
        a real DB connection."""
        connection = None

        def __init__(self):
            self.executed = []

        def execute(self, sql, params=None):
            self.executed.append(sql)

        def fetchone(self):
            return None

    def _lastsynced_was_updated(self, cur):
        return any('LastSyncedAt' in sql for sql in cur.executed)

    @patch('openalex_new_papers.openalex_get')
    def test_6_pagination_incomplete_yields_suspected_fetch_failure_no_lastsynced_update(self, mock_get):
        # authors/{id} answers; the works list has fewer works than it counts.
        mock_get.side_effect = [{'works_count': 5}, _page([_work(1), _work(2)], count=5)]
        cur = self._FakeCursor()
        record = process_researcher(cur, user_id=1, name='X', openalex_id='A1', apply_mode=True)
        self.assertEqual(record['status'], 'suspected_fetch_failure')
        self.assertEqual(record['pagination_status'], PAGINATION_INCOMPLETE)
        self.assertFalse(self._lastsynced_was_updated(cur))

    @patch('openalex_new_papers.openalex_get')
    def test_7_fetch_failed_yields_suspected_fetch_failure_no_lastsynced_update(self, mock_get):
        # Both authors/{id} AND the works fetch fail outright -- the exact
        # double-failure scenario identified during review. expected_count
        # ends up None, so Gate 2 alone could never have caught this;
        # Gate 1 must.
        mock_get.side_effect = [None, None]
        cur = self._FakeCursor()
        record = process_researcher(cur, user_id=1, name='X', openalex_id='A1', apply_mode=True)
        self.assertEqual(record['status'], 'suspected_fetch_failure')
        self.assertEqual(record['pagination_status'], FETCH_FAILED)
        self.assertFalse(self._lastsynced_was_updated(cur))

    @patch('openalex_new_papers.sync_work', return_value={'paper_id': None, 'was_new': True, 'action': 'linked', 'report': None})
    @patch('openalex_new_papers.author_linking.load_member', return_value={'UserID': 1})
    @patch('openalex_new_papers.openalex_get')
    def test_8_pagination_complete_with_no_count_gap_proceeds_normally(self, mock_get, _member, _sync):
        mock_get.side_effect = [
            {'works_count': 2},  # authors/{id}
            _page([_work(1), _work(2)]),  # works, completes in one page
        ]
        cur = self._FakeCursor()
        record = process_researcher(cur, user_id=1, name='X', openalex_id='A1', apply_mode=False)
        self.assertEqual(record['pagination_status'], PAGINATION_COMPLETE)
        self.assertIn(record['status'], ('dry_run', 'applied'), record['error'])
        self.assertNotEqual(record['status'], 'suspected_fetch_failure')

    @patch('openalex_new_papers.openalex_get')
    def test_10_neither_early_exit_path_runs_any_sql(self, mock_get):
        """Stronger than checking for 'LastSyncedAt' alone: proves ZERO
        cur.execute() calls of any kind (no SAVEPOINT, no Authors/
        ResearchPaper write via upsert_work/link_author, no LastSyncedAt
        update) happen on either early-exit path. process_researcher()
        never references `cur` before Gate 1/Gate 2's `return record` --
        this is a structural guarantee from code order, not a runtime
        check, but this test pins it as a regression trip-wire."""
        # PAGINATION_INCOMPLETE path.
        mock_get.side_effect = [{'works_count': 5}, _page([_work(1), _work(2)], count=5)]
        cur = self._FakeCursor()
        record = process_researcher(cur, user_id=1, name='X', openalex_id='A1', apply_mode=True)
        self.assertEqual(record['status'], 'suspected_fetch_failure')
        self.assertEqual(record['pagination_status'], PAGINATION_INCOMPLETE)
        self.assertEqual(cur.executed, [])  # zero SQL statements of ANY kind

        # FETCH_FAILED path (both authors/{id} and works fetch fail).
        mock_get.side_effect = [None, None]
        cur2 = self._FakeCursor()
        record2 = process_researcher(cur2, user_id=1, name='X', openalex_id='A1', apply_mode=True)
        self.assertEqual(record2['status'], 'suspected_fetch_failure')
        self.assertEqual(record2['pagination_status'], FETCH_FAILED)
        self.assertEqual(cur2.executed, [])  # zero SQL statements of ANY kind

    @patch('openalex_new_papers.openalex_get')
    def test_9_expected_count_gap_guard_still_fires_independently_of_pagination_status(self, mock_get):
        # Pagination completes cleanly (Gate 1 passes) but the count-gap
        # guard (Gate 2, pre-existing) must still catch a suspicious gap on
        # its own -- the two gates are complementary, neither replaces the
        # other.
        mock_get.side_effect = [
            {'works_count': 100},  # authors/{id} says 100...
            _page([_work(1), _work(2)]),  # ...but only 2 come back, cleanly
        ]
        cur = self._FakeCursor()
        record = process_researcher(cur, user_id=1, name='X', openalex_id='A1', apply_mode=True)
        self.assertEqual(record['pagination_status'], PAGINATION_COMPLETE)  # Gate 1: fine
        self.assertEqual(record['status'], 'suspected_fetch_failure')  # Gate 2: still catches it
        self.assertFalse(self._lastsynced_was_updated(cur))


if __name__ == '__main__':
    unittest.main()
