# 2026-12-15 -- tests for audit_unranked_no_issn.py.
#
# How to run this file:
#   cd backend
#   python test_audit_unranked_no_issn.py
#
# Two kinds of tests:
#  - Pure-function tests (classify_proposal, load_sjr_year_index) against
#    the REAL scimagojr<year>.csv files at the repo root -- no DB, no
#    network.
#  - A population-query test against ::1:5433/litrix_mt_test ONLY --
#    never production, never Neon, never anything read from .env.
import os
import sys
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_unranked_no_issn import (  # noqa: E402
    classify_proposal, load_sjr_year_index, fetch_population,
    check_899_merge_candidate, run_audit,
)

# Reserved PaperID/JournalID block for this file's fixtures -- distinct
# from audit_duplicate_papers.py's 9456xx and apply_duplicate_exclusion's
# 9458xx blocks.
BASE_PAPER_ID = 945900
BASE_JOURNAL_ID = 945900


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


class SjrYearIndexTests(unittest.TestCase):
    """Reads the real scimagojr2022.csv at the repo root -- no DB, no network."""

    def test_lnns_book_series_matched_by_either_issn(self):
        index = load_sjr_year_index(2022)
        for issn in ('23673370', '23673389'):
            self.assertIn(issn, index)
            self.assertEqual(index[issn]['title'], 'Lecture Notes in Networks and Systems')
            self.assertEqual(index[issn]['type'], 'book series')
            self.assertEqual(index[issn]['quartile'], 'Q4')

    def test_proceedings_with_dash_quartile_is_none(self):
        index = load_sjr_year_index(2022)
        self.assertIn('10636919', index)
        self.assertIsNone(index['10636919']['quartile'])

    def test_unknown_year_returns_empty_index(self):
        self.assertEqual(load_sjr_year_index(1899), {})

    def test_unknown_issn_absent(self):
        index = load_sjr_year_index(2022)
        self.assertNotIn('00000000', index)


class ClassifyProposalTests(unittest.TestCase):
    """Pure -- no DB, no network. issn_index/ranked_journal_ids are plain
    in-memory fixtures built the same way build_issn_index() would."""

    def setUp(self):
        self.issn_index = {
            '23673370': [{'JournalID': 501, 'JournalName': 'Lecture Notes in Networks and Systems'}],
            '23673389': [{'JournalID': 501, 'JournalName': 'Lecture Notes in Networks and Systems'}],
        }
        self.ranked_journal_ids = {501}

    def test_no_crossref_issns_is_no_sjr_match(self):
        result = classify_proposal(
            {'container_title': 'Some Chapter', 'issns': [], 'year': 2022},
            2022, self.issn_index, self.ranked_journal_ids)
        self.assertEqual(result['Action'], 'NO_SJR_MATCH')

    def test_crossref_result_none_is_no_sjr_match(self):
        result = classify_proposal(None, 2022, self.issn_index, self.ranked_journal_ids)
        self.assertEqual(result['Action'], 'NO_SJR_MATCH')

    def test_issn_not_in_sjr_file_is_no_sjr_match(self):
        result = classify_proposal(
            {'container_title': 'Unknown Venue', 'issns': ['0000-0000'], 'year': 2022},
            2022, self.issn_index, self.ranked_journal_ids)
        self.assertEqual(result['Action'], 'NO_SJR_MATCH')

    def test_matched_proceedings_dash_quartile_is_proceedings_no_quartile(self):
        result = classify_proposal(
            {'container_title': 'Proc. IEEE CVPR', 'issns': ['1063-6919'], 'year': 2022},
            2022, self.issn_index, self.ranked_journal_ids)
        self.assertEqual(result['Action'], 'PROCEEDINGS_NO_QUARTILE')
        self.assertEqual(result['SJRType'], 'conference and proceedings')
        self.assertEqual(result['SJRQuartileAtYear'], '')

    def test_lnns_relink_when_existing_journal_row_has_issn(self):
        result = classify_proposal(
            {'container_title': 'A Chapter/In LNNS', 'issns': ['2367-3370', '2367-3389'], 'year': 2022},
            2022, self.issn_index, self.ranked_journal_ids)
        self.assertEqual(result['Action'], 'RELINK')
        self.assertEqual(result['SJRQuartileAtYear'], 'Q4')
        self.assertEqual(result['TargetJournalID'], 501)

    def test_need_new_journal_when_no_existing_row_has_issn(self):
        result = classify_proposal(
            {'container_title': 'A Chapter/In LNNS', 'issns': ['2367-3370'], 'year': 2022},
            2022, {}, set())
        self.assertEqual(result['Action'], 'NEED_NEW_JOURNAL')
        self.assertEqual(result['SJRQuartileAtYear'], 'Q4')
        self.assertEqual(result['TargetJournalID'], '')

    def test_pub_year_clamped_before_sjr_lookup(self):
        # PubYear 2099 clamps to 2025; LNNS should still match there.
        result = classify_proposal(
            {'container_title': 'A Chapter', 'issns': ['2367-3370'], 'year': 2099},
            2099, {}, set())
        self.assertIn(result['Action'], ('RELINK', 'NEED_NEW_JOURNAL'))
        self.assertEqual(result['SJRQuartileAtYear'], 'Q4')  # 2025 file's own LNNS quartile

    def test_none_pub_year_is_no_sjr_match(self):
        result = classify_proposal(
            {'container_title': 'A Chapter', 'issns': ['2367-3370'], 'year': None},
            None, {}, set())
        self.assertEqual(result['Action'], 'NO_SJR_MATCH')


class RunAuditTests(unittest.TestCase):
    """run_audit() wiring, with a stubbed resolver (no network)."""

    def test_no_doi_short_circuits_before_resolver_called(self):
        population = [{'PaperID': 1, 'DOI': '', 'PubYear': 2022, 'JournalID': 10, 'JournalName': 'X'}]
        calls = []

        def resolver(doi):
            calls.append(doi)
            return {}

        proposals = run_audit(population, {}, set(), resolve_crossref=resolver)
        self.assertEqual(proposals[0]['Action'], 'NO_DOI')
        self.assertEqual(calls, [])

    def test_doi_present_calls_resolver_once(self):
        population = [{'PaperID': 2, 'DOI': '10.1/x', 'PubYear': 2022, 'JournalID': 10, 'JournalName': 'X'}]
        calls = []

        def resolver(doi):
            calls.append(doi)
            return {'container_title': 'X', 'issns': [], 'year': 2022}

        proposals = run_audit(population, {}, set(), resolve_crossref=resolver)
        self.assertEqual(calls, ['10.1/x'])
        self.assertEqual(proposals[0]['Action'], 'NO_SJR_MATCH')


class FetchPopulationTests(unittest.TestCase):
    """Real-DB test against ::1:5433/litrix_mt_test ONLY."""

    @classmethod
    def setUpClass(cls):
        cls.conn = raw_conn()
        cls.conn.autocommit = False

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
        self.cur.execute('DELETE FROM "Journals" WHERE "JournalID" >= %s', (BASE_JOURNAL_ID,))
        self.conn.commit()

    def _insert_journal(self, journal_id, issn_print=None, issn_online=None, name='Fixture Journal'):
        self.cur.execute(
            'INSERT INTO "Journals" ("JournalID", "JournalName", "ISSN_Print", "ISSN_Online") '
            'VALUES (%s, %s, %s, %s)',
            (journal_id, name, issn_print, issn_online),
        )

    def _insert_paper(self, paper_id, journal_id, pub_year=2022, affiliation_verified=True,
                       excluded_reason=None, doi=None, tenant_id=1):
        self.cur.execute(
            'INSERT INTO "ResearchPaper" '
            '("PaperID", "Title", "JournalID", "PubYear", "AffiliationVerified", '
            '"ExcludedReason", "DOI", "TenantID") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
            (paper_id, f'Fixture paper {paper_id}', journal_id, pub_year,
             affiliation_verified, excluded_reason, doi, tenant_id),
        )

    def test_empty_issn_journal_unranked_paper_is_in_population(self):
        jid = BASE_JOURNAL_ID + 1
        pid = BASE_PAPER_ID + 1
        self._insert_journal(jid, issn_print='', issn_online=None)
        self._insert_paper(pid, jid, doi='10.1007/978-3-031-00000-0_1')
        self.conn.commit()

        population = fetch_population(self.conn)
        found = [r for r in population if r['PaperID'] == pid]
        self.assertEqual(len(found), 1)
        self.assertIsNone(found[0]['Quartile'])

    def test_journal_with_issn_is_excluded(self):
        jid = BASE_JOURNAL_ID + 2
        pid = BASE_PAPER_ID + 2
        self._insert_journal(jid, issn_print='1234-5678', issn_online=None)
        self._insert_paper(pid, jid, doi='10.1007/978-3-031-00000-0_2')
        self.conn.commit()

        population = fetch_population(self.conn)
        self.assertFalse(any(r['PaperID'] == pid for r in population))

    def test_excluded_paper_not_in_population(self):
        jid = BASE_JOURNAL_ID + 3
        pid = BASE_PAPER_ID + 3
        self._insert_journal(jid, issn_print='', issn_online='')
        self._insert_paper(pid, jid, excluded_reason='duplicate', doi='10.1007/978-3-031-00000-0_3')
        self.conn.commit()

        population = fetch_population(self.conn)
        self.assertFalse(any(r['PaperID'] == pid for r in population))

    def test_unverified_paper_not_in_population(self):
        jid = BASE_JOURNAL_ID + 4
        pid = BASE_PAPER_ID + 4
        self._insert_journal(jid, issn_print='', issn_online='')
        self._insert_paper(pid, jid, affiliation_verified=False, doi='10.1007/978-3-031-00000-0_4')
        self.conn.commit()

        population = fetch_population(self.conn)
        self.assertFalse(any(r['PaperID'] == pid for r in population))

    def test_no_journal_link_not_in_population(self):
        pid = BASE_PAPER_ID + 5
        self._insert_paper(pid, None, doi='10.1007/978-3-031-00000-0_5')
        self.conn.commit()

        population = fetch_population(self.conn)
        self.assertFalse(any(r['PaperID'] == pid for r in population))

    def test_check_899_merge_candidate_runs_without_crashing(self):
        result = check_899_merge_candidate(self.conn)
        self.assertIn('source_journal_id', result)
        self.assertIn('target_journal_id', result)
        self.assertEqual(result['source_journal_id'], 899)
        self.assertEqual(result['target_journal_id'], 2137)


if __name__ == '__main__':
    unittest.main(verbosity=2)
