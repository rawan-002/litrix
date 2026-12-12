"""Unit tests for apply_journal_issnl_fill.py's pure (no DB) functions,
plus an integration test of compute_fill_proposals() against
litrix_mt_test -- real fixture rows inserted and voted on inside one
transaction, rolled back at the end, never committed (same convention as
test_apply_archive_non_scimago_rankings.py).

Requires migrations/20261212_journal_issnl_fill_support.sql already
applied to litrix_mt_test.

How to run this file:
    cd backend
    python test_apply_journal_issnl_fill.py
"""
import csv
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from apply_journal_issnl_fill import (  # noqa: E402
    candidate_issn_for_paper,
    compute_fill_proposals,
    has_audit_table,
    has_issnl_column,
    load_per_paper_audit,
    require_schema,
    sjr_entry_any_year,
)

MARKER_PREFIX = '[TEST-ISSNL-FILL]'


class FakeConn:
    """Stands in for a psycopg2 connection whose Journals table has no
    "IssnL" column and no "JournalIssnFillAudit" table -- used to prove
    require_schema() refuses instead of creating either itself."""

    def cursor(self):
        class FakeCursor:
            def execute(self, *a, **k):
                pass

            def fetchone(self):
                return None  # "not found" for every information_schema check

            def close(self):
                pass
        return FakeCursor()


class RequireSchemaTests(unittest.TestCase):
    def test_refuses_without_creating_anything_when_schema_missing(self):
        with self.assertRaises(SystemExit) as ctx:
            require_schema(FakeConn())
        self.assertEqual(ctx.exception.code, 1)

    def test_passes_when_schema_already_applied(self):
        conn = psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")
        try:
            self.assertTrue(has_issnl_column(conn))
            self.assertTrue(has_audit_table(conn))
            require_schema(conn)  # must not raise
        finally:
            conn.close()


class CandidateIssnForPaperTests(unittest.TestCase):
    def test_prefers_issnl(self):
        entry = {'issnl': '12345678', 'resolved_issns': ['99999999']}
        self.assertEqual(candidate_issn_for_paper(entry), '12345678')

    def test_falls_back_to_single_distinct_resolved_issn(self):
        entry = {'issnl': None, 'resolved_issns': ['12345678', '12345678']}
        self.assertEqual(candidate_issn_for_paper(entry), '12345678')

    def test_ambiguous_resolved_issns_yield_none(self):
        entry = {'issnl': None, 'resolved_issns': ['12345678', '87654321']}
        self.assertIsNone(candidate_issn_for_paper(entry))

    def test_no_issn_at_all_yields_none(self):
        entry = {'issnl': None, 'resolved_issns': []}
        self.assertIsNone(candidate_issn_for_paper(entry))


class SjrEntryAnyYearTests(unittest.TestCase):
    def test_prefers_most_recent_year(self):
        idx = {
            2020: {'12345678': {'quartile': 'Q2', 'sjr': 0.5, 'title': 'Old Title'}},
            2025: {'12345678': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'New Title'}},
        }
        year, entry = sjr_entry_any_year(idx, '12345678')
        self.assertEqual(year, 2025)
        self.assertEqual(entry['title'], 'New Title')

    def test_falls_back_to_older_year_if_missing_in_newest(self):
        idx = {
            2020: {'12345678': {'quartile': 'Q2', 'sjr': 0.5, 'title': 'Old Title'}},
            2025: {},
        }
        year, entry = sjr_entry_any_year(idx, '12345678')
        self.assertEqual(year, 2020)

    def test_not_found_anywhere(self):
        idx = {2025: {'11111111': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'X'}}}
        year, entry = sjr_entry_any_year(idx, '99999999')
        self.assertIsNone(year)
        self.assertIsNone(entry)


class LoadPerPaperAuditTests(unittest.TestCase):
    def _write(self, rows):
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                         encoding='utf-8', newline='')
        w = csv.DictWriter(f, fieldnames=['PaperID', 'Verdict', 'ResolvedIssnL', 'ResolvedIssns'])
        w.writeheader()
        w.writerows(rows)
        f.close()
        self.addCleanup(os.remove, f.name)
        return f.name

    def test_basic_row(self):
        path = self._write([{'PaperID': '42', 'Verdict': 'OK',
                              'ResolvedIssnL': '1757-8981', 'ResolvedIssns': '17578981,20991111'}])
        out = load_per_paper_audit(path)
        self.assertEqual(out[42]['verdict'], 'OK')
        self.assertEqual(out[42]['issnl'], '17578981')
        self.assertEqual(out[42]['resolved_issns'], ['17578981', '20991111'])

    def test_missing_file_returns_empty_dict(self):
        self.assertEqual(load_per_paper_audit('/no/such/file.csv'), {})

    def test_row_with_no_paperid_is_skipped(self):
        path = self._write([{'PaperID': '', 'Verdict': 'OK', 'ResolvedIssnL': '', 'ResolvedIssns': ''}])
        self.assertEqual(load_per_paper_audit(path), {})


class ComputeFillProposalsIntegrationTests(unittest.TestCase):
    """Real fixture rows against litrix_mt_test, inside one rolled-back
    transaction -- never committed."""

    def setUp(self):
        self.conn = psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")
        self.cur = self.conn.cursor()

    def tearDown(self):
        self.conn.rollback()
        self.cur.close()
        self.conn.close()

    def _make_journal(self, name_suffix, issn_print=None):
        self.cur.execute(
            '''INSERT INTO "Journals" ("JournalName", "ISSN_Print") VALUES (%s, %s)
               RETURNING "JournalID"''',
            (f'{MARKER_PREFIX} {name_suffix}', issn_print),
        )
        return self.cur.fetchone()[0]

    _paper_counter = 0

    def _make_paper(self, journal_id, official=True, pub_year=2024):
        type(self)._paper_counter += 1
        affiliation_verified = True if official else False
        excluded_reason = None if official else 'TEST_EXCLUDED'
        self.cur.execute(
            '''INSERT INTO "ResearchPaper"
                   ("Title", "JournalID", "PubYear", "AffiliationVerified", "ExcludedReason")
               VALUES (%s, %s, %s, %s, %s) RETURNING "PaperID"''',
            (f'{MARKER_PREFIX} paper {self._paper_counter}', journal_id, pub_year,
             affiliation_verified, excluded_reason),
        )
        return self.cur.fetchone()[0]

    def test_agreeing_resolvable_papers_with_sjr_title_match_proposes_fill(self):
        jid = self._make_journal('Agree Journal')
        p1 = self._make_paper(jid, official=True)
        p2 = self._make_paper(jid, official=False)  # non-official still counts as a vote
        per_paper_audit = {
            p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []},
            p2: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []},
        }
        sjr = {2025: {'12345678': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Agree Journal'}}}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertIn(jid, proposals)
        self.assertEqual(proposals[jid]['ProposedIssnL'], '12345678')
        self.assertEqual(proposals[jid]['SjrYearMatched'], 2025)
        self.assertEqual(set(proposals[jid]['SourcePaperIDs'].split(';')), {str(p1), str(p2)})
        self.assertNotIn(jid, [r['JournalID'] for r in skipped])

    def test_disagreeing_resolved_issns_are_skipped(self):
        jid = self._make_journal('Disagree Journal')
        p1 = self._make_paper(jid, official=True)
        p2 = self._make_paper(jid, official=True)
        per_paper_audit = {
            p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []},
            p2: {'verdict': 'OK', 'issnl': '87654321', 'resolved_issns': []},
        }
        sjr = {}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        reasons = {r['JournalID']: r['Reason'] for r in skipped}
        self.assertEqual(reasons[jid], 'resolvable_papers_disagree')

    def test_flagged_verdict_skips_entire_row_even_if_others_agree(self):
        jid = self._make_journal('Flagged Journal')
        p1 = self._make_paper(jid, official=True)
        p2 = self._make_paper(jid, official=True)
        per_paper_audit = {
            p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []},
            p2: {'verdict': 'TRUE_MISLINK', 'issnl': '12345678', 'resolved_issns': []},
        }
        sjr = {2025: {'12345678': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Flagged Journal'}}}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        reasons = {r['JournalID']: r['Reason'] for r in skipped}
        self.assertEqual(reasons[jid], 'has_flagged_paper_verdict')

    def test_issn_not_in_any_sjr_file_is_skipped(self):
        jid = self._make_journal('No SJR Journal')
        p1 = self._make_paper(jid, official=True)
        per_paper_audit = {p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []}}
        sjr = {2025: {'99999999': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Someone Else'}}}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        reasons = {r['JournalID']: r['Reason'] for r in skipped}
        self.assertEqual(reasons[jid], 'issn_not_in_any_sjr_file')

    def test_title_mismatch_is_skipped(self):
        jid = self._make_journal('Our Name')
        p1 = self._make_paper(jid, official=True)
        per_paper_audit = {p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []}}
        sjr = {2025: {'12345678': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'A Completely Different Venue'}}}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        reasons = {r['JournalID']: r['Reason'] for r in skipped}
        self.assertEqual(reasons[jid], 'title_mismatch')

    def test_no_resolvable_linked_papers_is_skipped(self):
        jid = self._make_journal('Unresolved Journal')
        p1 = self._make_paper(jid, official=True)
        per_paper_audit = {p1: {'verdict': 'UNRESOLVED', 'issnl': None, 'resolved_issns': []}}
        sjr = {}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        reasons = {r['JournalID']: r['Reason'] for r in skipped}
        self.assertEqual(reasons[jid], 'no_resolvable_linked_papers')

    def test_row_with_no_official_set_paper_is_never_selected(self):
        jid = self._make_journal('Non Official Only Journal')
        p1 = self._make_paper(jid, official=False)
        per_paper_audit = {p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []}}
        sjr = {2025: {'12345678': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Non Official Only Journal'}}}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        self.assertNotIn(jid, [r['JournalID'] for r in skipped])

    def test_row_with_existing_issn_is_never_selected(self):
        jid = self._make_journal('Already Has Issn', issn_print='99999999')
        p1 = self._make_paper(jid, official=True)
        per_paper_audit = {p1: {'verdict': 'OK', 'issnl': '12345678', 'resolved_issns': []}}
        sjr = {2025: {'12345678': {'quartile': 'Q1', 'sjr': 1.0, 'title': 'Already Has Issn'}}}

        proposals, skipped = compute_fill_proposals(self.conn, per_paper_audit, sjr)

        self.assertNotIn(jid, proposals)
        self.assertNotIn(jid, [r['JournalID'] for r in skipped])


if __name__ == '__main__':
    unittest.main(verbosity=2)
