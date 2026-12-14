"""Unit tests for audit_retractions.py's pure (no DB, no network) functions:
title_signal_roles(), relation_roles(), classify_paper(), quartile_bucket(),
find_by_norm_doi(), compute_summary().

fetch_scan_population()/fetch_paper_quartiles()/fetch_departments_by_paper()
(DB) and fetch_crossref_relations()/resolve_all_relations() (network) were
verified once, interactively, against litrix_mt_test with a throwaway
fixture built from the real, live PaperID 7855 (10.1155/2022/3941049) /
5769 (10.1155/2023/9896070) retraction pair -- including a real Crossref
round trip -- never committed as a test here, same convention
test_audit_duplicate_papers.py documents for its own DB/network-touching
functions.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_retractions import (  # noqa: E402
    classify_paper,
    compute_summary,
    find_by_norm_doi,
    quartile_bucket,
    relation_roles,
    title_signal_roles,
)


def make_paper(paper_id, title, doi=None, pub_year=2020, affiliation_verified=True,
               source='Scholar', journal_id=None, quartile=None):
    from doi_pipeline.normalize import normalize_doi
    return {
        'paper_id': paper_id, 'title': title, 'doi': doi, 'norm_doi': normalize_doi(doi),
        'pub_year': pub_year, 'affiliation_verified': affiliation_verified,
        'source': source, 'journal_id': journal_id, 'quartile': quartile,
    }


class TitleSignalRolesTests(unittest.TestCase):
    def test_retracted_article_prefix(self):
        roles, evidence = title_signal_roles('RETRACTED ARTICLE: Toward support-vector classification')
        self.assertEqual(roles, {'retracted'})
        self.assertTrue(any('RETRACTED ARTICLE' in e for e in evidence))

    def test_retraction_note_prefix(self):
        roles, _ = title_signal_roles('Retraction Note: Some Original Title')
        self.assertEqual(roles, {'retraction_notice'})

    def test_bracket_retracted_prefix(self):
        roles, _ = title_signal_roles('[retracted] Facial Features Detection System')
        self.assertEqual(roles, {'retraction_notice'})

    def test_retracted_colon_prefix_is_the_original_not_a_notice(self):
        # 2026-12-14 correction, real example: PaperID 7869 ("RETRACTED:
        # Enhancing security...", Elsevier) is the retracted ORIGINAL,
        # not a notice -- "RETRACTED:"/"Retracted:" maps to 'retracted'
        # only. (PaperID 5769, "Retracted: Facial Features Detection...",
        # is a real Hindawi-style counterexample where this title-only
        # signal is wrong -- Crossref relation evidence there supplies
        # the correct 'retraction_notice' role too; see classify_paper()
        # 's own "both roles" test below for that combined shape.)
        roles, _ = title_signal_roles('Retracted: Facial Features Detection System')
        self.assertEqual(roles, {'retracted'})

    def test_retracted_article_colon_variant(self):
        roles, _ = title_signal_roles('RETRACTED: Enhancing security in cloud computing')
        self.assertEqual(roles, {'retracted'})

    def test_withdrawn_prefix(self):
        roles, _ = title_signal_roles('Withdrawn: A Study of Something')
        self.assertEqual(roles, {'retraction_notice'})
        roles2, _ = title_signal_roles('Withdrawn by the author due to a data error')
        self.assertEqual(roles2, {'retraction_notice'})

    def test_ordinary_title_no_roles(self):
        roles, evidence = title_signal_roles('A Study of Deep Learning for Edge Devices')
        self.assertEqual(roles, set())
        self.assertEqual(evidence, [])

    def test_mid_title_mention_does_not_match(self):
        roles, _ = title_signal_roles('A survey of retraction policies in academic publishing')
        self.assertEqual(roles, set())

    def test_none_and_empty_safe(self):
        self.assertEqual(title_signal_roles(None), (set(), []))
        self.assertEqual(title_signal_roles(''), (set(), []))


class RelationRolesTests(unittest.TestCase):
    def test_updated_by_means_retracted(self):
        relations = {'updated_by': [{'doi': '10.1/notice', 'type': 'retraction', 'source': 'retraction-watch'}],
                     'update_to': []}
        roles, evidence = relation_roles(relations)
        self.assertEqual(roles, {'retracted'})
        self.assertTrue(any('crossref_updated_by' in e for e in evidence))

    def test_update_to_means_notice(self):
        relations = {'updated_by': [], 'update_to': [{'doi': '10.1/orig', 'type': 'retraction', 'source': 'publisher'}]}
        roles, evidence = relation_roles(relations)
        self.assertEqual(roles, {'retraction_notice'})
        self.assertTrue(any('crossref_update_to' in e for e in evidence))

    def test_both_present_means_both_roles(self):
        relations = {
            'updated_by': [{'doi': '10.1/a', 'type': 'retraction', 'source': 'publisher'}],
            'update_to': [{'doi': '10.1/b', 'type': 'withdrawal', 'source': 'publisher'}],
        }
        roles, _ = relation_roles(relations)
        self.assertEqual(roles, {'retracted', 'retraction_notice'})

    def test_empty_and_none_safe(self):
        self.assertEqual(relation_roles(None), (set(), []))
        self.assertEqual(relation_roles({'updated_by': [], 'update_to': []}), (set(), []))


class ClassifyPaperTests(unittest.TestCase):
    def test_title_only_evidence(self):
        p = make_paper(1, 'RETRACTED ARTICLE: Something')
        roles, evidence = classify_paper(p, None)
        self.assertEqual(roles, {'retracted'})
        self.assertEqual(len(evidence), 1)

    def test_crossref_only_evidence(self):
        # Real shape: PaperID 7855 has no retraction text in its own
        # title at all -- only Crossref's relation metadata catches it.
        p = make_paper(1, 'Facial Features Detection System')
        relations = {'updated_by': [{'doi': '10.1/notice', 'type': 'retraction', 'source': 'retraction-watch'}],
                     'update_to': []}
        roles, evidence = classify_paper(p, relations)
        self.assertEqual(roles, {'retracted'})
        self.assertEqual(len(evidence), 1)

    def test_both_kinds_of_evidence_combine(self):
        # Agreeing signals (both say 'retraction_notice') -> one role,
        # two pieces of evidence. Contrast with test_disagreeing_signals_
        # produce_both_roles() below, where the two signals disagree.
        p = make_paper(1, 'Retraction Note: Something')
        relations = {'updated_by': [], 'update_to': [{'doi': '10.1/orig', 'type': 'retraction', 'source': 'publisher'}]}
        roles, evidence = classify_paper(p, relations)
        self.assertEqual(roles, {'retraction_notice'})
        self.assertEqual(len(evidence), 2)

    def test_no_evidence_no_roles(self):
        p = make_paper(1, 'An Ordinary Paper Title')
        roles, evidence = classify_paper(p, None)
        self.assertEqual(roles, set())
        self.assertEqual(evidence, [])

    def test_disagreeing_signals_produce_both_roles(self):
        # Real shape, PaperID 5769: title says "Retracted:" (-> 'retracted'
        # under the corrected title rule) but Crossref's own "update-to"
        # relation says this row IS the notice for another paper (->
        # 'retraction_notice'). Both roles are kept, not silently
        # resolved -- see module docstring's "KNOWN TENSION" note.
        p = make_paper(1, 'Retracted: Facial Features Detection System')
        relations = {'updated_by': [], 'update_to': [{'doi': '10.1155/2022/3941049', 'type': 'retraction', 'source': 'retraction-watch'}]}
        roles, evidence = classify_paper(p, relations)
        self.assertEqual(roles, {'retracted', 'retraction_notice'})
        self.assertEqual(len(evidence), 2)


class QuartileBucketTests(unittest.TestCase):
    def test_known_values_pass_through(self):
        for q in ('Q1', 'Q2', 'Q3', 'Q4'):
            self.assertEqual(quartile_bucket(q), q)

    def test_none_is_unranked(self):
        self.assertEqual(quartile_bucket(None), 'unranked')

    def test_unexpected_value_is_other(self):
        self.assertEqual(quartile_bucket('Q5'), 'other')


class FindByNormDoiTests(unittest.TestCase):
    def test_finds_matching_paper(self):
        papers = {1: make_paper(1, 'A', doi='10.1234/abc'), 2: make_paper(2, 'B', doi='10.5555/xyz')}
        self.assertEqual(find_by_norm_doi(papers, '10.1234/abc'), 1)

    def test_no_match_returns_none(self):
        papers = {1: make_paper(1, 'A', doi='10.1234/abc')}
        self.assertIsNone(find_by_norm_doi(papers, '10.9999/nope'))

    def test_empty_doi_returns_none(self):
        papers = {1: make_paper(1, 'A', doi='10.1234/abc')}
        self.assertIsNone(find_by_norm_doi(papers, None))


class ComputeSummaryTests(unittest.TestCase):
    def test_only_affiliation_verified_counted_in_official_set(self):
        papers = {
            1: make_paper(1, 'RETRACTED ARTICLE: X', affiliation_verified=True),
            2: make_paper(2, 'Retraction Note: X', affiliation_verified=True),
            3: make_paper(3, 'Unrelated paper', affiliation_verified=True),
            4: make_paper(4, 'RETRACTED ARTICLE: Y', affiliation_verified=False),
        }
        summary = compute_summary(papers, {1, 4}, {2}, {}, {})
        self.assertEqual(summary['scan_population_total'], 4)
        self.assertEqual(summary['official_set_total_before'], 3)  # paper 4 excluded (not verified)
        self.assertEqual(summary['retracted_in_official_set'], 1)  # only paper 1
        self.assertEqual(summary['retraction_notices_in_official_set'], 1)
        self.assertEqual(summary['official_set_total_after'], 1)  # only paper 3 survives
        self.assertEqual(summary['all_retracted_paper_ids'], [1, 4])

    def test_no_retractions_leaves_set_unchanged(self):
        papers = {1: make_paper(1, 'A'), 2: make_paper(2, 'B')}
        summary = compute_summary(papers, set(), set(), {}, {})
        self.assertEqual(summary['official_set_total_before'], 2)
        self.assertEqual(summary['official_set_total_after'], 2)


if __name__ == '__main__':
    unittest.main()
