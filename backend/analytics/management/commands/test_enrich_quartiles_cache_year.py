"""Unit test for enrich_quartiles.py's _detect_cache_year() -- the
2026-12-12 fix replacing RankingYear=CURRENT_YEAR (run date) with the
actual year scimago_cache.csv's data came from.

Pure function, no Django settings/DB needed -- run directly:
    python analytics/management/commands/test_enrich_quartiles_cache_year.py
"""
import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..'))

from enrich_quartiles import _detect_cache_year  # noqa: E402


class DetectCacheYearTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        # mimic the real layout: <repo_root>/scimagojr<YEAR>.csv and
        # <repo_root>/backend/analytics/lookups/scimago_cache.csv (3 levels
        # under repo root, matching _detect_cache_year's own '../../../' math)
        self.lookups_dir = os.path.join(self.tmpdir, 'backend', 'analytics', 'lookups')
        os.makedirs(self.lookups_dir)
        self.cache_path = os.path.join(self.lookups_dir, 'scimago_cache.csv')

    def _write(self, path, content):
        with open(path, 'wb') as f:
            f.write(content)

    def test_matches_the_identical_year_file(self):
        content = b'Title;Issn;SJR Best Quartile\nFoo;12345678;Q1\n'
        self._write(self.cache_path, content)
        self._write(os.path.join(self.tmpdir, 'scimagojr2025.csv'), content)
        self._write(os.path.join(self.tmpdir, 'scimagojr2024.csv'), b'different content\n')
        self.assertEqual(_detect_cache_year(self.cache_path), 2025)

    def test_no_matching_file_returns_none(self):
        self._write(self.cache_path, b'unique content nobody else has\n')
        self._write(os.path.join(self.tmpdir, 'scimagojr2025.csv'), b'something else\n')
        self.assertIsNone(_detect_cache_year(self.cache_path))

    def test_missing_cache_file_returns_none(self):
        self.assertIsNone(_detect_cache_year(os.path.join(self.lookups_dir, 'does_not_exist.csv')))

    def test_real_repo_cache_matches_2025(self):
        # the actual repo state this fix was written against
        real_cache = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), '..', '..', 'lookups', 'scimago_cache.csv',
        )
        if not os.path.exists(real_cache):
            self.skipTest('scimago_cache.csv not present in this checkout')
        self.assertEqual(_detect_cache_year(real_cache), 2025)


if __name__ == '__main__':
    unittest.main()
