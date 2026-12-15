# 2026-12-15 -- tests for audit_missing_sjr_rankings.py.
#
# How to run this file:
#   cd backend
#   python test_audit_missing_sjr_rankings.py
#
# Two kinds of tests:
#  - Pure-function tests (find_sjr_hits, build_journal_row) against the
#    REAL scimagojr<year>.csv files at the repo root -- no DB, no network.
#  - A population-query test against ::1:5433/litrix_mt_test ONLY -- never
#    production, never Neon, never anything read from .env.
import os
import sys
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_missing_sjr_rankings import (  # noqa: E402
    find_sjr_hits, build_journal_row, run_audit,
    fetch_journals_missing_sjr_rankings, fetch_official_paper_counts,
)

# Reserved JournalID/PaperID block for this file's fixtures -- distinct
# from every other test file's reserved block in this repo.
BASE_JOURNAL_ID = 946000
BASE_PAPER_ID = 946000


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


class FindSjrHitsTests(unittest.TestCase):
    """Reads the real scimagojr2022.csv/scimagojr2025.csv at the repo
    root -- no DB, no network. Same LNNS (book series, ISSNs 23673370/
    23673389) real-data sample audit_unranked_no_issn.py's own tests use."""

    def test_issn_print_hyphenated_matches_normalized_sjr_entry(self):
        journal = {'IssnL': None, 'ISSN_Print': '2367-3370', 'ISSN_Online': None}
        title, years = find_sjr_hits(journal, years=[2022])
        self.assertEqual(title, 'Lecture Notes in Networks and Systems')
        self.assertEqual(years, {2022: 'Q4'})

    def test_issn_online_also_matches(self):
        journal = {'IssnL': None, 'ISSN_Print': None, 'ISSN_Online': '2367-3389'}
        title, years = find_sjr_hits(journal, years=[2022])
        self.assertEqual(title, 'Lecture Notes in Networks and Systems')
        self.assertEqual(years, {2022: 'Q4'})

    def test_multiple_years_both_recorded(self):
        journal = {'IssnL': '2367-3370', 'ISSN_Print': None, 'ISSN_Online': None}
        title, years = find_sjr_hits(journal, years=[2022, 2025])
        self.assertEqual(title, 'Lecture Notes in Networks and Systems')
        self.assertEqual(years, {2022: 'Q4', 2025: 'Q4'})

    def test_dash_quartile_year_excluded_from_years_but_title_kept(self):
        journal = {'IssnL': '1063-6919', 'ISSN_Print': None, 'ISSN_Online': None}
        title, years = find_sjr_hits(journal, years=[2022])
        self.assertEqual(title, 'Proceedings of the IEEE Computer Society Conference '
                                 'on Computer Vision and Pattern Recognition')
        self.assertEqual(years, {})

    def test_no_issn_on_row_is_no_match(self):
        journal = {'IssnL': None, 'ISSN_Print': None, 'ISSN_Online': None}
        title, years = find_sjr_hits(journal, years=[2022])
        self.assertIsNone(title)
        self.assertEqual(years, {})

    def test_unknown_issn_is_no_match(self):
        journal = {'IssnL': '0000-0000', 'ISSN_Print': None, 'ISSN_Online': None}
        title, years = find_sjr_hits(journal, years=[2022])
        self.assertIsNone(title)
        self.assertEqual(years, {})


class BuildJournalRowTests(unittest.TestCase):
    def test_row_shape_and_values(self):
        journal = {'JournalID': 501, 'JournalName': 'LNNS Fixture',
                   'IssnL': '2367-3370', 'ISSN_Print': None, 'ISSN_Online': None}
        row = build_journal_row(journal, 7)
        self.assertEqual(row['JournalID'], 501)
        self.assertEqual(row['JournalName'], 'LNNS Fixture')
        self.assertEqual(row['Issns'], '23673370')
        self.assertEqual(row['SJRTitle'], 'Lecture Notes in Networks and Systems')
        self.assertIn('Q4', row['YearsWithQuartile'])
        self.assertEqual(row['OfficialPaperCount'], 7)

    def test_run_audit_wires_paper_counts_by_journal_id(self):
        journals = [
            {'JournalID': 1, 'JournalName': 'A', 'IssnL': None, 'ISSN_Print': None, 'ISSN_Online': None},
            {'JournalID': 2, 'JournalName': 'B', 'IssnL': None, 'ISSN_Print': None, 'ISSN_Online': None},
        ]
        rows = run_audit(journals, {1: 3})
        by_id = {r['JournalID']: r['OfficialPaperCount'] for r in rows}
        self.assertEqual(by_id, {1: 3, 2: 0})


class FetchJournalsMissingSjrRankingsTests(unittest.TestCase):
    """Real-DB tests against ::1:5433/litrix_mt_test ONLY."""

    @classmethod
    def setUpClass(cls):
        cls.conn = raw_conn()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        self.cur = self.conn.cursor()
        self._cleanup()

    def tearDown(self):
        self._cleanup()
        self.conn.commit()
        self.cur.close()

    def _cleanup(self):
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" >= %s', (BASE_PAPER_ID,))
        self.cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" >= %s', (BASE_JOURNAL_ID,))
        self.cur.execute('DELETE FROM "Journals" WHERE "JournalID" >= %s', (BASE_JOURNAL_ID,))
        self.conn.commit()

    def _insert_journal(self, journal_id, issn_l=None, issn_print=None, issn_online=None,
                         name='Fixture Journal'):
        self.cur.execute(
            'INSERT INTO "Journals" ("JournalID", "JournalName", "IssnL", "ISSN_Print", "ISSN_Online") '
            'VALUES (%s, %s, %s, %s, %s)',
            (journal_id, name, issn_l, issn_print, issn_online),
        )

    def _insert_ranking(self, journal_id, year, source, quartile='Q1'):
        self.cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile") '
            'VALUES (%s, %s, %s, %s)',
            (journal_id, year, source, quartile),
        )

    def _insert_paper(self, paper_id, journal_id, affiliation_verified=True, excluded_reason=None):
        self.cur.execute(
            'INSERT INTO "ResearchPaper" ("PaperID", "Title", "JournalID", '
            '"AffiliationVerified", "ExcludedReason") VALUES (%s, %s, %s, %s, %s)',
            (paper_id, f'Fixture paper {paper_id}', journal_id, affiliation_verified, excluded_reason),
        )

    def test_journal_with_issn_and_zero_scimago_rankings_is_in_population(self):
        jid = BASE_JOURNAL_ID + 1
        self._insert_journal(jid, issn_l='2367-3370')
        self.conn.commit()

        journals = fetch_journals_missing_sjr_rankings(self.conn)
        self.assertTrue(any(j['JournalID'] == jid for j in journals))

    def test_journal_with_scimago_ranking_is_excluded(self):
        jid = BASE_JOURNAL_ID + 2
        self._insert_journal(jid, issn_l='2367-3370')
        self._insert_ranking(jid, 2022, 'SCImago')
        self.conn.commit()

        journals = fetch_journals_missing_sjr_rankings(self.conn)
        self.assertFalse(any(j['JournalID'] == jid for j in journals))

    def test_non_scimago_ranking_does_not_exclude(self):
        jid = BASE_JOURNAL_ID + 3
        self._insert_journal(jid, issn_l='2367-3370')
        self._insert_ranking(jid, 2022, 'Scopus')
        self.conn.commit()

        journals = fetch_journals_missing_sjr_rankings(self.conn)
        self.assertTrue(any(j['JournalID'] == jid for j in journals))

    def test_journal_with_no_issn_at_all_is_excluded(self):
        jid = BASE_JOURNAL_ID + 4
        self._insert_journal(jid, issn_l=None, issn_print='', issn_online='')
        self.conn.commit()

        journals = fetch_journals_missing_sjr_rankings(self.conn)
        self.assertFalse(any(j['JournalID'] == jid for j in journals))

    def test_official_paper_count_only_counts_verified_non_excluded(self):
        jid = BASE_JOURNAL_ID + 5
        self._insert_journal(jid, issn_l='2367-3370')
        self._insert_paper(BASE_PAPER_ID + 1, jid, affiliation_verified=True, excluded_reason=None)
        self._insert_paper(BASE_PAPER_ID + 2, jid, affiliation_verified=True, excluded_reason=None)
        self._insert_paper(BASE_PAPER_ID + 3, jid, affiliation_verified=False, excluded_reason=None)
        self._insert_paper(BASE_PAPER_ID + 4, jid, affiliation_verified=True, excluded_reason='duplicate')
        self.conn.commit()

        counts = fetch_official_paper_counts(self.conn, [jid])
        self.assertEqual(counts[jid], 2)

    def test_journal_id_with_no_papers_counts_zero(self):
        counts = fetch_official_paper_counts(self.conn, [BASE_JOURNAL_ID + 999])
        self.assertEqual(counts[BASE_JOURNAL_ID + 999], 0)

    def test_empty_journal_ids_returns_empty_dict(self):
        self.assertEqual(fetch_official_paper_counts(self.conn, []), {})


if __name__ == '__main__':
    unittest.main(verbosity=2)
