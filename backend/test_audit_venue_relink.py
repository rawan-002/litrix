"""Unit + integration tests for audit_venue_relink.py.

Pure-function tests need no DB/network. The integration test at the
bottom (PlannerIntegrationTests) runs the real load_db_snapshot()/
plan_relink()/plan_merge()/compute_summary() pipeline against
litrix_mt_test only -- connects ONLY via a hardcoded DSN (host="::1",
port=5433, dbname="litrix_mt_test"), same convention as
test_audit_paper_venue_links.py. Set RUN_LOCAL_DB_TESTS=1 to opt in.
"""
import csv
import os
import sys
import tempfile
import unittest

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_venue_relink import (  # noqa: E402
    UnionFind,
    build_issn_index,
    build_relink_proposal_row,
    build_sjr_quartile_index,
    clamp_ranking_year,
    compute_summary,
    find_relink_target,
    group_merge_candidates,
    load_db_snapshot,
    load_rename_proposals,
    load_resolved_papers,
    pick_survivor,
    plan_merge,
    plan_relink,
    quartile_bucket,
    ranking_year_overlaps,
    resolved_issns_for_paper,
    select_relink_candidates,
    sjr_quartile_for_new_target,
)


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


class ClampRankingYearTests(unittest.TestCase):
    def test_above_range_clamps_to_2025(self):
        self.assertEqual(clamp_ranking_year(2030), 2025)

    def test_below_range_clamps_to_2006(self):
        self.assertEqual(clamp_ranking_year(1990), 2006)

    def test_in_range_unchanged(self):
        self.assertEqual(clamp_ranking_year(2015), 2015)

    def test_none_is_none(self):
        self.assertIsNone(clamp_ranking_year(None))


class QuartileBucketTests(unittest.TestCase):
    def test_known_quartiles_pass_through(self):
        for q in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked'):
            self.assertEqual(quartile_bucket(q), q)

    def test_unknown_is_other(self):
        self.assertEqual(quartile_bucket('garbage'), 'other')

    def test_none_is_unranked_not_other(self):
        # Regression (2026-12-13): paper_quartile()'s real SQL NULL comes
        # back as Python None, not the string 'unranked' -- a run that
        # bucketed it as 'other' reported 0 unranked / 458 other instead
        # of the real split.
        self.assertEqual(quartile_bucket(None), 'unranked')


class LoadResolvedPapersTests(unittest.TestCase):
    def test_parses_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'per_paper.csv')
            with open(path, 'w', newline='', encoding='utf-8') as f:
                w = csv.DictWriter(f, fieldnames=[
                    'PaperID', 'DOI', 'Title', 'CurrentJournalID', 'CurrentJournalName',
                    'ResolvedVenueName', 'ResolvedIssnL', 'ResolvedIssns', 'ResolutionMethod',
                    'Verdict', 'AffiliationVerified', 'CurrentQuartile',
                    'ProposedTargetJournalID', 'ProposedTargetJournalName', 'ProposedQuartile',
                    'QuartileChangeReason'])
                w.writeheader()
                w.writerow({
                    'PaperID': '7', 'DOI': '10.1/x', 'Title': 'T', 'CurrentJournalID': '',
                    'CurrentJournalName': '', 'ResolvedVenueName': 'Journal X',
                    'ResolvedIssnL': '12345678', 'ResolvedIssns': '12345678',
                    'ResolutionMethod': 'openalex', 'Verdict': 'NO_LINK',
                    'AffiliationVerified': 'True', 'CurrentQuartile': 'unranked',
                    'ProposedTargetJournalID': '', 'ProposedTargetJournalName': '',
                    'ProposedQuartile': 'unranked', 'QuartileChangeReason': 'NO_LINK',
                })
            rows = load_resolved_papers(tmp)
            self.assertEqual(rows[0]['PaperID'], 7)
            self.assertIsNone(rows[0]['CurrentJournalID'])
            self.assertIsNone(rows[0]['ProposedTargetJournalID'])
            self.assertTrue(rows[0]['AffiliationVerified'])


class LoadRenameProposalsTests(unittest.TestCase):
    def test_parses_journal_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'rename_proposals.csv')
            with open(path, 'w', newline='', encoding='utf-8') as f:
                w = csv.DictWriter(f, fieldnames=['JournalID', 'CurrentName', 'ProposedName',
                                                   'ProposedIssnL', 'LinkedPaperCount'])
                w.writeheader()
                w.writerow({'JournalID': '42', 'CurrentName': 'Junk, 2019', 'ProposedName': 'Clean',
                            'ProposedIssnL': '', 'LinkedPaperCount': '1'})
            rows = load_rename_proposals(tmp)
            self.assertEqual(rows[0]['JournalID'], 42)


class SelectRelinkCandidatesTests(unittest.TestCase):
    def test_filters_to_no_link_and_true_mislink_reasons(self):
        papers = [
            {'PaperID': 1, 'QuartileChangeReason': 'NO_LINK'},
            {'PaperID': 2, 'QuartileChangeReason': 'TRUE_MISLINK'},
            {'PaperID': 3, 'QuartileChangeReason': 'RANKING_SUSPECT'},
            {'PaperID': 4, 'QuartileChangeReason': ''},
        ]
        got = {p['PaperID'] for p in select_relink_candidates(papers)}
        self.assertEqual(got, {1, 2})


class ResolvedIssnsForPaperTests(unittest.TestCase):
    def test_issn_l_first_then_issns(self):
        p = {'ResolvedIssnL': '11112222', 'ResolvedIssns': '11112222; 33334444'}
        self.assertEqual(resolved_issns_for_paper(p), ['11112222', '33334444'])

    def test_empty_is_empty(self):
        self.assertEqual(resolved_issns_for_paper({'ResolvedIssnL': '', 'ResolvedIssns': ''}), [])

    def test_hyphenated_issn_is_normalized(self):
        # Regression (2026-12-13): audit_paper_venue_links.py writes
        # ResolvedIssnL/ResolvedIssns RAW -- OpenAlex's own hyphenated
        # form (e.g. CMC's real ISSN, "1546-2218") -- never normalized.
        # Before the fix this returned '1546-2218' unchanged, which never
        # matched build_issn_index()'s normalized 8-char keys.
        p = {'ResolvedIssnL': '1546-2218', 'ResolvedIssns': ''}
        self.assertEqual(resolved_issns_for_paper(p), ['15462218'])

    def test_hyphenated_and_normalized_duplicates_are_deduped(self):
        p = {'ResolvedIssnL': '1757-8981', 'ResolvedIssns': '17578981; 1757-8981'}
        self.assertEqual(resolved_issns_for_paper(p), ['17578981'])


class FindRelinkTargetNormalizationRegressionTests(unittest.TestCase):
    """PaperID 3946 (Computers, Materials & Continua, ISSN 1546-2218) and
    PaperID 3878 (IOP Conf. Series: Materials Science and Engineering,
    ISSN 1757-8981, real production JournalID 2372) -- both exist as a
    Journals row already, but were proposed as TargetJournalID=NEW
    because find_relink_target() never matched the raw hyphenated
    resolved ISSN against the index's normalized keys."""

    def test_paper_3946_cmc_matches_existing_journal_despite_hyphen(self):
        journals = {501: {'JournalName': 'Computers, Materials & Continua',
                           'ISSN_Print': '1546-2218', 'ISSN_Online': None, 'IssnL': None}}
        idx = build_issn_index(journals)
        resolved_issns = resolved_issns_for_paper({'ResolvedIssnL': '1546-2218', 'ResolvedIssns': ''})
        target = find_relink_target(resolved_issns, idx, scimago_ranked_journal_ids=set())
        self.assertIsNotNone(target)
        self.assertEqual(target['JournalID'], 501)

    def test_paper_3878_iop_conf_series_matches_journalid_2372_despite_hyphen(self):
        journals = {2372: {'JournalName': 'IOP Conference Series: Materials Science and Engineering',
                            'ISSN_Print': '1757-8981', 'ISSN_Online': None, 'IssnL': None}}
        idx = build_issn_index(journals)
        resolved_issns = resolved_issns_for_paper({'ResolvedIssnL': '1757-8981', 'ResolvedIssns': ''})
        target = find_relink_target(resolved_issns, idx, scimago_ranked_journal_ids=set())
        self.assertIsNotNone(target)
        self.assertEqual(target['JournalID'], 2372)

    def test_new_target_quartile_found_despite_hyphen(self):
        # Same CMC shape, but as a NEW target (no existing Journals row) --
        # the hyphen bug ALSO forced QuartileAfter='unranked' even when
        # the SJR files had real ranking data for that ISSN.
        resolved_issns = resolved_issns_for_paper({'ResolvedIssnL': '1546-2218', 'ResolvedIssns': ''})
        sjr_quartile_index = {(2024, '15462218'): 'Q1'}
        self.assertEqual(sjr_quartile_for_new_target(resolved_issns, 2024, sjr_quartile_index), 'Q1')


class BuildIssnIndexTests(unittest.TestCase):
    def test_covers_issn_print_online_and_issnl(self):
        journals = {
            1: {'JournalName': 'A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
            2: {'JournalName': 'B', 'ISSN_Print': None, 'ISSN_Online': None, 'IssnL': '2222-2222'},
        }
        idx = build_issn_index(journals)
        self.assertEqual(idx['11111111'][0]['JournalID'], 1)
        self.assertEqual(idx['22222222'][0]['JournalID'], 2)


class FindRelinkTargetTests(unittest.TestCase):
    def test_prefers_scimago_ranked_journal(self):
        journals = {
            1: {'JournalName': 'A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
            2: {'JournalName': 'B', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
        }
        idx = build_issn_index(journals)
        target = find_relink_target(['11111111'], idx, scimago_ranked_journal_ids={2})
        self.assertEqual(target['JournalID'], 2)

    def test_none_when_no_candidates(self):
        idx = build_issn_index({1: {'JournalName': 'X', 'ISSN_Print': None, 'ISSN_Online': None, 'IssnL': None}})
        self.assertIsNone(find_relink_target(['99999999'], idx, scimago_ranked_journal_ids=set()))

    def test_tiebreaks_on_lowest_journal_id_when_none_scimago_ranked(self):
        journals = {
            5: {'JournalName': 'A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
            3: {'JournalName': 'B', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
        }
        idx = build_issn_index(journals)
        target = find_relink_target(['11111111'], idx, scimago_ranked_journal_ids=set())
        self.assertEqual(target['JournalID'], 3)


class SjrQuartileIndexTests(unittest.TestCase):
    def test_round_trip_via_temp_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'scimagojr2020.csv')
            with open(path, 'w', newline='', encoding='utf-8') as f:
                f.write('Title,Issn,SJR Best Quartile,SJR,Categories\n')
                f.write('Journal X,1111-2222,Q1,1.5,Computer Science\n')
            idx = build_sjr_quartile_index({2020: path})
            self.assertEqual(idx[(2020, '11112222')], 'Q1')

    def test_conflicting_quartile_in_same_year_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'scimagojr2021.csv')
            with open(path, 'w', newline='', encoding='utf-8') as f:
                f.write('Title,Issn,SJR Best Quartile,SJR,Categories\n')
                f.write('Journal X,1111-2222,Q1,1.5,Computer Science\n')
                f.write('Journal X Dup,1111-2222,Q2,1.5,Computer Science\n')
            idx = build_sjr_quartile_index({2021: path})
            self.assertNotIn((2021, '11112222'), idx)


class SjrQuartileForNewTargetTests(unittest.TestCase):
    def test_clamps_year_and_matches_issn(self):
        idx = {(2025, '11112222'): 'Q3'}
        self.assertEqual(sjr_quartile_for_new_target(['11112222'], 2099, idx), 'Q3')

    def test_no_match_is_none(self):
        idx = {(2025, '11112222'): 'Q3'}
        self.assertIsNone(sjr_quartile_for_new_target(['99998888'], 2025, idx))

    def test_none_pub_year_is_none(self):
        idx = {(2025, '11112222'): 'Q3'}
        self.assertIsNone(sjr_quartile_for_new_target(['11112222'], None, idx))


class BuildRelinkProposalRowTests(unittest.TestCase):
    def test_existing_target_row(self):
        paper = {'PaperID': 1, 'DOI': '10.1/x', 'Title': 'T', 'CurrentJournalID': 9,
                  'CurrentJournalName': 'Old', 'QuartileChangeReason': 'TRUE_MISLINK',
                  'AffiliationVerified': True, 'ResolvedIssnL': '11112222', 'ResolvedIssns': '11112222',
                  'ResolvedVenueName': 'New Venue', 'ResolutionMethod': 'openalex'}
        target = {'JournalID': 42, 'JournalName': 'New Venue'}
        row = build_relink_proposal_row(paper, target, 'Q2', 'Q1', None)
        self.assertEqual(row['TargetJournalID'], 42)
        self.assertEqual(row['QuartileNow'], 'Q2')
        self.assertEqual(row['QuartileAfter'], 'Q1')

    def test_new_target_row(self):
        paper = {'PaperID': 1, 'DOI': '10.1/x', 'Title': 'T', 'CurrentJournalID': None,
                  'CurrentJournalName': '', 'QuartileChangeReason': 'NO_LINK',
                  'AffiliationVerified': False, 'ResolvedIssnL': '11112222', 'ResolvedIssns': '11112222',
                  'ResolvedVenueName': 'Brand New Venue', 'ResolutionMethod': 'crossref-fallback'}
        row = build_relink_proposal_row(paper, None, None, 'Q3', '11112222')
        self.assertEqual(row['TargetJournalID'], 'NEW')
        self.assertEqual(row['TargetJournalName'], 'Brand New Venue')
        self.assertEqual(row['TargetIssnL'], '11112222')
        self.assertEqual(row['QuartileNow'], 'unranked')
        self.assertEqual(row['QuartileAfter'], 'Q3')


class UnionFindTests(unittest.TestCase):
    def test_union_and_groups(self):
        uf = UnionFind()
        uf.union(1, 2)
        uf.union(2, 3)
        uf.union(5, 6)
        groups = uf.groups([1, 2, 3, 4, 5, 6])
        as_sets = sorted(sorted(g) for g in groups)
        self.assertIn([1, 2, 3], as_sets)
        self.assertIn([5, 6], as_sets)
        self.assertIn([4], as_sets)


class GroupMergeCandidatesTests(unittest.TestCase):
    def test_groups_by_shared_issn(self):
        journals = {
            1: {'JournalName': 'A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
            2: {'JournalName': 'B', 'ISSN_Print': None, 'ISSN_Online': '1111-1111', 'IssnL': None},
            3: {'JournalName': 'C', 'ISSN_Print': '9999-9999', 'ISSN_Online': None, 'IssnL': None},
        }
        groups = group_merge_candidates(journals, [])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['journal_ids'], [1, 2])
        self.assertEqual(groups[0]['source'], 'issn')

    def test_groups_by_name_collision_with_no_issn(self):
        journals = {
            10: {'JournalName': 'Lecture notes in computer science', 'ISSN_Print': None,
                 'ISSN_Online': None, 'IssnL': None},
            11: {'JournalName': 'Lecture notes in computer science', 'ISSN_Print': None,
                 'ISSN_Online': None, 'IssnL': None},
        }
        rename_proposals = [
            {'JournalID': 10, 'ProposedName': 'Lecture Notes in Computer Science'},
            {'JournalID': 11, 'ProposedName': 'Lecture Notes in Computer Science'},
        ]
        groups = group_merge_candidates(journals, rename_proposals)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['journal_ids'], [10, 11])
        self.assertEqual(groups[0]['source'], 'name_collision')

    def test_singletons_excluded(self):
        journals = {1: {'JournalName': 'A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None}}
        self.assertEqual(group_merge_candidates(journals, []), [])

    def test_transitive_grouping_across_issn_and_name(self):
        # 1&2 share an ISSN; 2&3 collide on ProposedName -- all three
        # should land in ONE group even though 1 and 3 have no direct link.
        journals = {
            1: {'JournalName': 'A', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
            2: {'JournalName': 'B', 'ISSN_Print': '1111-1111', 'ISSN_Online': None, 'IssnL': None},
            3: {'JournalName': 'Junk 2019', 'ISSN_Print': None, 'ISSN_Online': None, 'IssnL': None},
        }
        rename_proposals = [
            {'JournalID': 2, 'ProposedName': 'Clean Name'},
            {'JournalID': 3, 'ProposedName': 'Clean Name'},
        ]
        groups = group_merge_candidates(journals, rename_proposals)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['journal_ids'], [1, 2, 3])


class PickSurvivorTests(unittest.TestCase):
    def test_prefers_scimago_ranked(self):
        self.assertEqual(pick_survivor([5, 3, 7], scimago_ranked_journal_ids={7}), 7)

    def test_falls_back_to_lowest_id(self):
        self.assertEqual(pick_survivor([5, 3, 7], scimago_ranked_journal_ids=set()), 3)


class RankingYearOverlapsTests(unittest.TestCase):
    def test_splits_movable_and_overlapping(self):
        movable, overlapping = ranking_year_overlaps({2024, 2025}, {2023, 2024, 2026})
        self.assertEqual(movable, [2023, 2026])
        self.assertEqual(overlapping, [2024])


@unittest.skipUnless(os.environ.get('RUN_LOCAL_DB_TESTS') == '1',
                      'set RUN_LOCAL_DB_TESTS=1 to run against local litrix_mt_test')
class PlannerIntegrationTests(unittest.TestCase):
    """End-to-end: a hand-crafted audit-dir (per_paper.csv + rename_
    proposals.csv) + a real litrix_mt_test snapshot, run through
    load_db_snapshot()/plan_relink()/plan_merge()/compute_summary()."""

    MARKER = '[TEST-VENUERELINK]'

    @classmethod
    def setUpClass(cls):
        conn = raw_conn()
        cur = conn.cursor()

        # Target journal for the TRUE_MISLINK relink candidate -- has a
        # real SCImago row so plan_relink's "quartile after" is non-null.
        cur.execute(
            'INSERT INTO "Journals" ("JournalName", "ISSN_Print") VALUES (%s, %s) RETURNING "JournalID"',
            (f'{cls.MARKER} Clean Target Journal', '1111-2222'))
        cls.target_jid = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile", "Issn") '
            'VALUES (%s, %s, %s, %s, %s)',
            (cls.target_jid, 2024, 'SCImago', 'Q1', None))

        # The paper's CURRENT (wrong) journal -- no SCImago row -> unranked now.
        cur.execute(
            'INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"',
            (f'{cls.MARKER} Wrong Current Journal',))
        cls.current_jid = cur.fetchone()[0]

        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "PubYear", '
            '"AffiliationVerified") VALUES (%s, %s, %s, %s, %s) RETURNING "PaperID"',
            (f'{cls.MARKER} Mislinked Paper', '10.9999/venuerelink-test', cls.current_jid, 2024, True))
        cls.paper_id = cur.fetchone()[0]

        # Two rows that should merge: same ISSN, one holds the SCImago
        # ranking (must survive), the other has one paper + an overlapping
        # ranking year that must be archived, not moved.
        cur.execute(
            'INSERT INTO "Journals" ("JournalName", "ISSN_Print") VALUES (%s, %s) RETURNING "JournalID"',
            (f'{cls.MARKER} Merge Survivor', '3333-4444'))
        cls.survivor_jid = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile", "Issn") '
            'VALUES (%s, %s, %s, %s, %s)',
            (cls.survivor_jid, 2020, 'SCImago', 'Q2', None))

        # Same ISSN as the survivor but in a DIFFERENT column (ISSN_Online,
        # not ISSN_Print) -- uq_journals_normalized_issn_print only covers
        # ISSN_Print, so this is exactly the real-world gap merge_
        # candidates.csv exists to catch, and the only way two rows can
        # share an ISSN without violating that constraint.
        cur.execute(
            'INSERT INTO "Journals" ("JournalName", "ISSN_Online") VALUES (%s, %s) RETURNING "JournalID"',
            (f'{cls.MARKER} Merge Duplicate', '3333-4444'))
        cls.dup_jid = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile", "Issn") '
            'VALUES (%s, %s, %s, %s, %s)',
            (cls.dup_jid, 2020, 'Scopus', 'Q4', None))  # overlaps survivor's 2020 -> must archive
        cur.execute(
            'INSERT INTO "ResearchPaper" ("Title", "DOI", "JournalID", "PubYear", '
            '"AffiliationVerified") VALUES (%s, %s, %s, %s, %s) RETURNING "PaperID"',
            (f'{cls.MARKER} Dup Journal Paper', '10.9999/venuerelink-dup-test', cls.dup_jid, 2020, True))
        cls.dup_paper_id = cur.fetchone()[0]

        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = raw_conn()
        cur = conn.cursor()
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)',
                    ([cls.paper_id, cls.dup_paper_id],))
        cur.execute('DELETE FROM "JournalRankings" WHERE "JournalID" = ANY(%s)',
                    ([cls.target_jid, cls.survivor_jid, cls.dup_jid],))
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)',
                    ([cls.target_jid, cls.current_jid, cls.survivor_jid, cls.dup_jid],))
        conn.commit()
        conn.close()

    def test_end_to_end_plan(self):
        with tempfile.TemporaryDirectory() as audit_dir:
            with open(os.path.join(audit_dir, 'per_paper.csv'), 'w', newline='', encoding='utf-8') as f:
                w = csv.DictWriter(f, fieldnames=[
                    'PaperID', 'DOI', 'Title', 'CurrentJournalID', 'CurrentJournalName',
                    'ResolvedVenueName', 'ResolvedIssnL', 'ResolvedIssns', 'ResolutionMethod',
                    'Verdict', 'AffiliationVerified', 'CurrentQuartile',
                    'ProposedTargetJournalID', 'ProposedTargetJournalName', 'ProposedQuartile',
                    'QuartileChangeReason'])
                w.writeheader()
                w.writerow({
                    'PaperID': self.paper_id, 'DOI': '10.9999/venuerelink-test',
                    'Title': f'{self.MARKER} Mislinked Paper',
                    'CurrentJournalID': self.current_jid,
                    'CurrentJournalName': f'{self.MARKER} Wrong Current Journal',
                    'ResolvedVenueName': f'{self.MARKER} Clean Target Journal',
                    'ResolvedIssnL': '11112222', 'ResolvedIssns': '11112222',
                    'ResolutionMethod': 'openalex', 'Verdict': 'TRUE_MISLINK',
                    'AffiliationVerified': 'True', 'CurrentQuartile': 'unranked',
                    'ProposedTargetJournalID': '', 'ProposedTargetJournalName': '',
                    'ProposedQuartile': '', 'QuartileChangeReason': 'TRUE_MISLINK',
                })
            with open(os.path.join(audit_dir, 'rename_proposals.csv'), 'w', newline='', encoding='utf-8') as f:
                w = csv.DictWriter(f, fieldnames=['JournalID', 'CurrentName', 'ProposedName',
                                                   'ProposedIssnL', 'LinkedPaperCount'])
                w.writeheader()

            resolved_papers = load_resolved_papers(audit_dir)
            rename_proposals = load_rename_proposals(audit_dir)

            conn = raw_conn()
            conn.set_session(readonly=True)
            try:
                snapshot = load_db_snapshot(conn)
                relink_rows = plan_relink(conn, snapshot, resolved_papers, sjr_quartile_index={})
                merge_rows = plan_merge(snapshot, rename_proposals)
                summary = compute_summary(conn, snapshot, relink_rows, merge_rows, audit_dir)
            finally:
                conn.close()

        relink_by_paper = {r['PaperID']: r for r in relink_rows}
        self.assertIn(self.paper_id, relink_by_paper)
        r = relink_by_paper[self.paper_id]
        self.assertEqual(r['TargetJournalID'], self.target_jid)
        self.assertEqual(r['QuartileNow'], 'unranked')
        self.assertEqual(r['QuartileAfter'], 'Q1')

        merge_by_member = {r['MemberJournalID']: r for r in merge_rows}
        self.assertIn(self.dup_jid, merge_by_member)
        m = merge_by_member[self.dup_jid]
        self.assertEqual(m['SurvivorJournalID'], self.survivor_jid)
        self.assertEqual(m['OverlappingRankingYears'], '2020')
        self.assertEqual(m['MovableRankingYears'], '')

        self.assertGreaterEqual(summary['official_set']['papers_in_set'], 2)
        self.assertGreaterEqual(summary['official_set']['papers_with_quartile_change'], 2)
        self.assertEqual(summary['counts_per_action']['relink_to_existing_journal'], 1)
        self.assertEqual(summary['counts_per_action']['merge_rows_to_merge'], 1)


if __name__ == '__main__':
    unittest.main()
