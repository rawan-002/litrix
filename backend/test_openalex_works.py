"""citations/openalex_works.py: every work of a filter without cursor paging.

    cd backend
    python test_openalex_works.py

No DB, no network: OpenAlex is a list of works.
"""
import os
import re
import sys
import unittest
from datetime import date, timedelta
from unittest.mock import patch

sys.path[:0] = [os.path.join(os.path.dirname(os.path.abspath(__file__)), 'citations')]
import openalex_works as ow  # noqa: E402


class FakeOpenAlex:
    """openalex_get() over a list of works. `fail`: the numbers of the requests
    that get no answer, counted from 1."""

    def __init__(self, works, fail=()):
        self.works, self.fail, self.filters = works, fail, []

    def __call__(self, path, params=None, retries=3):
        assert path == 'works' and set(params) == {'filter', 'per-page'} and params['per-page'] == 200, params
        self.filters.append(params['filter'])
        if len(self.filters) in self.fail:
            return None
        bounds = dict(re.findall(r'(from|to)_publication_date:([\d-]+)', params['filter']))
        found = [w for w in self.works if not bounds or w.get('publication_date')
                 and bounds.get('from', '0') <= w['publication_date'] <= bounds.get('to', '9')]
        return {'results': found[:200], 'meta': {'count': len(found), 'next_cursor': 'never used'}}


def works(number, first=date(2024, 1, 1), days=1):
    """One work every `days` days; days=0: all on one day."""
    return [{'id': f'https://openalex.org/W{first:%Y%m%d}{n}',
             'publication_date': (first + timedelta(days=n * days)).isoformat()} for n in range(number)]


class FetchWorksTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(ow.time, 'sleep')
        p.start()
        self.addCleanup(p.stop)

    def fetch(self, listed, fail=(), **kw):
        self.api = FakeOpenAlex(listed, fail)
        found, status = ow.fetch_works(self.api, 'author.id:A1', **kw)
        self.assertEqual(len({w['id'] for w in found}), len(found))
        for f in self.api.filters:
            self.assertTrue(f.startswith('author.id:A1'))
            self.assertNotIn('cursor', f)
        return found, status

    def test_up_to_200_works_are_one_request(self):
        for number in (0, 1, 200):
            with self.subTest(number):
                found, status = self.fetch(works(number))
                self.assertEqual((len(found), status, self.api.filters),
                                 (number, ow.PAGINATION_COMPLETE, ['author.id:A1']))

    def test_more_works_are_read_in_date_windows(self):
        for listed in (works(201), works(700), works(700, date(2010, 3, 1), 9)):
            with self.subTest(len(listed)):
                found, status = self.fetch(listed)
                self.assertEqual(status, ow.PAGINATION_COMPLETE)
                self.assertEqual({w['id'] for w in found}, {w['id'] for w in listed})
                self.assertLess(len(self.api.filters), 40)

    def test_very_old_and_future_works_are_in_the_outer_windows(self):
        listed = works(201) + works(3, date(1890, 1, 1)) + works(3, date(date.today().year + 30, 1, 1))
        found, status = self.fetch(listed)
        self.assertEqual((len(found), status), (207, ow.PAGINATION_COMPLETE))

    def test_one_day_with_200_works_is_complete_and_with_more_never(self):
        for number, status in ((200, ow.PAGINATION_COMPLETE), (201, ow.PAGINATION_INCOMPLETE)):
            with self.subTest(number):
                found, got = self.fetch(works(number, date(2025, 1, 1), 0) + works(50))
                self.assertEqual((len(found), got), (250, status))

    def test_a_failed_request_is_never_complete(self):
        self.assertEqual(self.fetch(works(5), fail=(1,)), ([], ow.FETCH_FAILED))
        self.fetch(works(700))
        for number in range(1, len(self.api.filters) + 1):
            self.assertEqual(self.fetch(works(700), fail=(number,))[1], ow.FETCH_FAILED, number)
        self.assertEqual(ow.fetch_works(lambda *a: {'results': []}, 'x'), ([], ow.FETCH_FAILED))  # no count

    def test_works_without_a_date_are_not_lost_silently(self):
        undated = [{'id': 'https://openalex.org/W1', 'publication_date': None}]
        found, status = self.fetch(works(201) + undated)
        self.assertEqual((len(found), status), (201, ow.PAGINATION_INCOMPLETE))
        found, status = self.fetch(works(199) + undated)      # one request without dates has it
        self.assertEqual((len(found), status), (200, ow.PAGINATION_COMPLETE))

    def test_since_is_in_every_request(self):
        since = date(2025, 1, 1)
        found, status = self.fetch(works(900, date(2024, 1, 1)), since=since)
        self.assertEqual((len(found), status), (900 - 366, ow.PAGINATION_COMPLETE))
        for f in self.api.filters:
            self.assertGreaterEqual(re.search(r'from_publication_date:([\d-]+)', f).group(1), since.isoformat())

    def test_the_author_filter(self):
        for given, expected in (('A5', 'A5'), (' 5 ', 'A5'), ('https://openalex.org/A5', 'https://openalex.org/A5')):
            self.assertEqual(ow.author_works_filter(given), f'author.id:{expected}')


if __name__ == '__main__':
    unittest.main()
