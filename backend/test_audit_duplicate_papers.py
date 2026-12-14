"""Unit tests for audit_duplicate_papers.py's pure (no DB) functions:
is_distinct_record(), quartile_bucket(), title_prefix_or_suffix(),
classify_pair(), pair_is_blocked(), survivor_score()/choose_survivor(),
shared_al_baha_authors(), and UnionFind.

DB-touching functions (fetch_candidate_papers(), fetch_paper_quartiles(),
fetch_departments_by_paper(), fetch_merge_approval_index()) were verified
once, interactively, against litrix_mt_test with a throwaway fixture
(inserted and deleted within the same run, never committed as a test
here) -- same convention test_effective_quartile_audit.py documents for
its own DB-touching functions ("validated only by reading that SQL").
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_duplicate_papers import (  # noqa: E402
    UnionFind,
    choose_survivor,
    classify_pair,
    compute_summary,
    is_distinct_record,
    is_related_not_duplicate,
    pair_is_blocked,
    quartile_bucket,
    run_self_check,
    shared_al_baha_authors,
    title_prefix_or_suffix,
    venue_class,
)


def make_paper(paper_id, title, doi=None, pub_year=2020, source='Scholar',
                affiliation_verified=True, citations=0, venue_type=None,
                authors_raw_text='', external_authors_text='',
                al_baha_display_names=None):
    from doi_pipeline.normalize import normalize_doi
    return {
        'paper_id': paper_id, 'title': title, 'doi': doi, 'norm_doi': normalize_doi(doi),
        'pub_year': pub_year, 'source': source, 'affiliation_verified': affiliation_verified,
        'journal_id': None, 'journal_name': None, 'venue_type': venue_type,
        'citations': citations, 'authors_raw_text': authors_raw_text,
        'external_authors_text': external_authors_text,
        'al_baha_display_names': al_baha_display_names or [],
        'quartile': None,
    }


class IsDistinctRecordTests(unittest.TestCase):
    def test_corrigendum_erratum_retraction_prefixes_match(self):
        self.assertTrue(is_distinct_record('Corrigendum to: Some Title'))
        self.assertTrue(is_distinct_record('Erratum: Some Title'))
        self.assertTrue(is_distinct_record('Retraction: Some Title'))
        self.assertTrue(is_distinct_record('  corrigendum to the article...'))

    def test_ordinary_title_does_not_match(self):
        self.assertFalse(is_distinct_record('A Study of Deep Learning'))
        self.assertFalse(is_distinct_record(None))
        self.assertFalse(is_distinct_record(''))

    def test_mid_title_mention_does_not_match_only_prefix_does(self):
        # "erratum"/"corrigendum" mentioned mid-title (discussing the
        # concept) is not itself an errata notice -- only a leading
        # prefix is, same rule as tools/dedup_papers.py.
        self.assertFalse(is_distinct_record('A survey of erratum handling in digital libraries'))

    def test_correction_notice_prefixes_match(self):
        # Real bug, PaperID 5451: a bare "Correction:" notice slipped
        # past the original 3-prefix guard entirely (2026-12-14 fix).
        self.assertTrue(is_distinct_record('Correction: Some Title'))
        self.assertTrue(is_distinct_record('Correction to: Some Title'))
        self.assertTrue(is_distinct_record('Publisher Correction: Some Title'))
        self.assertTrue(is_distinct_record('Author Correction: Some Title'))

    def test_correction_as_a_topic_does_not_match(self):
        # Mirrors non_paper_filter's own anchoring: discussing correction
        # mid-title (not a leading notice prefix) must not match.
        self.assertFalse(is_distinct_record('Error correction codes for flash memory'))


class QuartileBucketTests(unittest.TestCase):
    def test_known_values_pass_through(self):
        for q in ('Q1', 'Q2', 'Q3', 'Q4'):
            self.assertEqual(quartile_bucket(q), q)

    def test_none_is_unranked(self):
        self.assertEqual(quartile_bucket(None), 'unranked')

    def test_unexpected_value_is_other(self):
        self.assertEqual(quartile_bucket('Q5'), 'other')


class TitlePrefixOrSuffixTests(unittest.TestCase):
    def test_subtitle_prefix_detected(self):
        self.assertTrue(title_prefix_or_suffix(
            'Deep learning for edge devices',
            'Deep learning for edge devices: a systematic review'))

    def test_unrelated_titles_not_detected(self):
        self.assertFalse(title_prefix_or_suffix(
            'Deep learning for edge devices',
            'Blockchain consensus protocols for IoT'))

    def test_short_titles_never_match_even_if_technically_a_prefix(self):
        self.assertFalse(title_prefix_or_suffix('AI', 'AI in healthcare systems'))

    def test_exact_match_is_not_reported_as_a_difference(self):
        self.assertFalse(title_prefix_or_suffix(
            'Deep learning for edge devices', 'Deep Learning For Edge Devices'))


class ClassifyPairTests(unittest.TestCase):
    def test_tier_a_same_doi_after_normalization(self):
        a = make_paper(1, 'Deep Learning for Edge Devices', doi='10.1234/abc.001')
        b = make_paper(2, 'Deep Learning for Edge Devices.', doi='https://doi.org/10.1234/ABC.001')
        tier, evidence = classify_pair(a, b)
        self.assertEqual(tier, 'A')
        self.assertIn('10.1234/abc.001', evidence)

    def test_tier_a_short_circuits_without_author_evidence(self):
        # Same DOI is certain on its own -- no author overlap needed.
        a = make_paper(1, 'Some Title', doi='10.1234/x', authors_raw_text='')
        b = make_paper(2, 'Some Title', doi='10.1234/x', authors_raw_text='')
        tier, _ = classify_pair(a, b)
        self.assertEqual(tier, 'A')

    def test_tier_b_one_sided_doi_high_jaccard_author_overlap(self):
        # title_jaccard=0.909 here -- in [0.9, 0.95), i.e. above Tier B's
        # floor but below Tier A2's 0.95 same-title floor, so this stays
        # a Tier B (author-overlap-gated) match, not A2.
        a = make_paper(1, 'Secure Energy Aware Clustering Routing Protocol for Large Scale Wireless Sensor Networks',
                        doi='10.5/x', authors_raw_text='Saad Alqithami, Hassan Khan')
        b = make_paper(2, 'Secure Energy Aware Clustering Routing for Large Scale Wireless Sensor Networks',
                        doi=None, authors_raw_text='S Alqithami, H Khan')
        tier, evidence = classify_pair(a, b)
        self.assertEqual(tier, 'B')
        self.assertIn('one side has a DOI', evidence)

    def test_tier_b_rejected_when_both_sides_have_different_dois(self):
        # Spec: Tier B requires "one has DOI, other none (or both none)" --
        # two DIFFERENT real DOIs is never Tier B even at jaccard=0.909
        # (above B's 0.9 floor, below A2's 0.95 same-title floor, so this
        # unambiguously exercises the one_sided_doi gate, not A2).
        a = make_paper(1, 'Secure Energy Aware Clustering Routing Protocol for Large Scale Wireless Sensor Networks',
                        doi='10.5555/one', authors_raw_text='Saad Alqithami')
        b = make_paper(2, 'Secure Energy Aware Clustering Routing for Large Scale Wireless Sensor Networks',
                        doi='10.5555/two', authors_raw_text='S Alqithami')
        tier, _ = classify_pair(a, b) or (None, None)
        self.assertNotEqual(tier, 'B')

    def test_tier_c_title_jaccard_band(self):
        a = make_paper(1, 'Fuzzy logic routing for ad hoc networks', doi=None,
                        authors_raw_text='Nora Fathi')
        b = make_paper(2, 'Fuzzy logic based routing for mobile ad hoc networks', doi=None,
                        authors_raw_text='N Fathi')
        tier, _ = classify_pair(a, b)
        self.assertEqual(tier, 'C')

    def test_no_match_without_author_overlap_below_a2_floor(self):
        # title_jaccard=0.857 here -- inside the Tier C band but below
        # A2's 0.95 same-title floor, so author overlap still gates it.
        a = make_paper(1, 'Fuzzy logic routing for ad hoc networks', doi=None,
                        authors_raw_text='Saad Alqithami')
        b = make_paper(2, 'Fuzzy logic based routing for mobile ad hoc networks', doi=None,
                        authors_raw_text='Totally Different Person')
        self.assertIsNone(classify_pair(a, b))

    def test_identical_title_matches_a2_even_without_author_overlap(self):
        # The flip side of the above: an EXACT title match (jaccard=1.0)
        # clears the A2 floor and needs no author evidence at all -- the
        # 2026-12-14 recall fix (task 2b): author-name formatting often
        # differs across scrape sources for the same real paper.
        a = make_paper(1, 'Deep Learning for Edge Devices', doi=None,
                        authors_raw_text='Saad Alqithami')
        b = make_paper(2, 'Deep Learning for Edge Devices', doi=None,
                        authors_raw_text='Totally Different Person')
        tier, evidence = classify_pair(a, b)
        self.assertEqual(tier, 'A2')
        self.assertIn('no author evidence required', evidence)

    def test_a2_title_halves_swapped(self):
        # Real example shape (PaperID 4226/4232): the two halves of the
        # title are swapped -- title_token_jaccard() operates on a SET,
        # so word order never affects the score.
        a = make_paper(1, 'Energy Efficient Routing: A Survey of Wireless Sensor Networks', doi=None)
        b = make_paper(2, 'A Survey of Wireless Sensor Networks: Energy Efficient Routing', doi=None)
        tier, _ = classify_pair(a, b)
        self.assertEqual(tier, 'A2')

    def test_a2_still_requires_year_within_one(self):
        a = make_paper(1, 'Deep Learning for Edge Devices', pub_year=2018)
        b = make_paper(2, 'Deep Learning for Edge Devices', pub_year=2022)
        self.assertIsNone(classify_pair(a, b))

    def test_no_match_when_year_gap_exceeds_one(self):
        a = make_paper(1, 'Deep Learning for Edge Devices', pub_year=2018,
                        authors_raw_text='Saad Alqithami')
        b = make_paper(2, 'Deep Learning for Edge Devices', pub_year=2022,
                        authors_raw_text='Saad Alqithami')
        self.assertIsNone(classify_pair(a, b))

    def test_external_authors_also_count_toward_overlap(self):
        a = make_paper(1, 'Fuzzy logic routing for ad hoc networks', authors_raw_text='',
                        external_authors_text='Nora Fathi')
        b = make_paper(2, 'Fuzzy logic based routing for mobile ad hoc networks',
                        authors_raw_text='N Fathi', external_authors_text='')
        tier, _ = classify_pair(a, b)
        self.assertEqual(tier, 'C')


class PairIsBlockedTests(unittest.TestCase):
    def test_corrigendum_vs_original_is_blocked(self):
        original = make_paper(1, 'Original Work On Clustering')
        corrigendum = make_paper(2, 'Corrigendum to: Original Work On Clustering')
        self.assertTrue(pair_is_blocked(original, corrigendum))

    def test_corrigendum_vs_corrigendum_not_blocked(self):
        # PaperID 7494 (Scopus) / 7574 (Scholar), same corrigendum --
        # the real motivating example: two copies of the SAME notice.
        c1 = make_paper(1, 'Corrigendum to: Original Work On Clustering')
        c2 = make_paper(2, 'Corrigendum: Original Work On Clustering')
        self.assertFalse(pair_is_blocked(c1, c2))

    def test_preprint_vs_published_is_blocked(self):
        preprint = make_paper(1, 'Some Title', venue_type='Preprint')
        published = make_paper(2, 'Some Title', venue_type='Journal')
        self.assertTrue(pair_is_blocked(preprint, published))

    def test_two_ordinary_papers_not_blocked(self):
        a = make_paper(1, 'Some Title')
        b = make_paper(2, 'Some Other Title')
        self.assertFalse(pair_is_blocked(a, b))

    def test_correction_notice_vs_original_is_blocked(self):
        # Real bug, PaperID 5451: a bare "Correction:" notice was not
        # blocked against its own original article before this fix.
        original = make_paper(1, 'Some Title About Clustering')
        correction = make_paper(2, 'Correction: Some Title About Clustering')
        self.assertTrue(pair_is_blocked(original, correction))


class VenueClassTests(unittest.TestCase):
    def test_conference_variants(self):
        self.assertEqual(venue_class(make_paper(1, 'A', venue_type='Conference')), 'Conference')
        self.assertEqual(venue_class(make_paper(1, 'A', venue_type='Conference Paper')), 'Conference')

    def test_journal_default(self):
        self.assertEqual(venue_class(make_paper(1, 'A', venue_type='Journal')), 'Journal')
        self.assertEqual(venue_class(make_paper(1, 'A', venue_type=None)), 'Journal')

    def test_other_bucket(self):
        for vt in ('Book', 'BookChapter', 'Preprint'):
            self.assertEqual(venue_class(make_paper(1, 'A', venue_type=vt)), 'Other')


class IsRelatedNotDuplicateTests(unittest.TestCase):
    def test_conference_vs_journal_different_dois_is_related(self):
        a = make_paper(1, 'A', doi='10.1109/conf', venue_type='Conference')
        b = make_paper(2, 'B', doi='10.1109/journal', venue_type='Journal')
        self.assertTrue(is_related_not_duplicate(a, b, 'C'))

    def test_tier_a_never_downgraded_to_related(self):
        a = make_paper(1, 'A', doi='10.1109/conf', venue_type='Conference')
        b = make_paper(2, 'B', doi='10.1109/journal', venue_type='Journal')
        self.assertFalse(is_related_not_duplicate(a, b, 'A'))
        self.assertFalse(is_related_not_duplicate(a, b, 'A2'))

    def test_same_venue_class_not_related(self):
        a = make_paper(1, 'A', doi='10.1109/one', venue_type='Journal')
        b = make_paper(2, 'B', doi='10.1109/two', venue_type='Journal')
        self.assertFalse(is_related_not_duplicate(a, b, 'C'))

    def test_one_sided_doi_not_related(self):
        a = make_paper(1, 'A', doi='10.1109/conf', venue_type='Conference')
        b = make_paper(2, 'B', doi=None, venue_type='Journal')
        self.assertFalse(is_related_not_duplicate(a, b, 'B'))


class ChooseSurvivorTests(unittest.TestCase):
    def test_doi_beats_no_doi(self):
        a = make_paper(1, 'A', doi='10.1/x', affiliation_verified=False, source='Scholar')
        b = make_paper(2, 'B', doi=None, affiliation_verified=True, source='Scopus')
        self.assertEqual(choose_survivor([a, b])['paper_id'], 1)

    def test_affiliation_verified_beats_source_and_citations(self):
        a = make_paper(1, 'A', doi='10.1/x', affiliation_verified=True,
                        source='Scholar', citations=0)
        b = make_paper(2, 'B', doi='10.1/x', affiliation_verified=False,
                        source='Scopus', citations=100)
        self.assertEqual(choose_survivor([a, b])['paper_id'], 1)

    def test_preferred_source_beats_citations(self):
        a = make_paper(1, 'A', doi='10.1/x', affiliation_verified=True,
                        source='OpenAlex', citations=0)
        b = make_paper(2, 'B', doi='10.1/x', affiliation_verified=True,
                        source='Scholar', citations=1000)
        self.assertEqual(choose_survivor([a, b])['paper_id'], 1)

    def test_citations_beat_paper_id_tiebreak(self):
        a = make_paper(1, 'A', doi='10.1/x', affiliation_verified=True,
                        source='Scholar', citations=5)
        b = make_paper(2, 'B', doi='10.1/x', affiliation_verified=True,
                        source='Scholar', citations=50)
        self.assertEqual(choose_survivor([a, b])['paper_id'], 2)

    def test_lower_paper_id_wins_full_tie(self):
        a = make_paper(5, 'A', doi='10.1/x', affiliation_verified=True,
                        source='Scholar', citations=10)
        b = make_paper(3, 'B', doi='10.1/x', affiliation_verified=True,
                        source='Scholar', citations=10)
        self.assertEqual(choose_survivor([a, b])['paper_id'], 3)


class SharedAlBahaAuthorsTests(unittest.TestCase):
    def test_shared_names_by_initial_and_surname(self):
        a = make_paper(1, 'A', al_baha_display_names=['Moez Krichen', 'Abdullah Alghamdi'])
        b = make_paper(2, 'B', al_baha_display_names=['M Krichen'])
        self.assertEqual(shared_al_baha_authors(a, b), ['Moez Krichen'])

    def test_no_overlap_returns_empty(self):
        a = make_paper(1, 'A', al_baha_display_names=['Moez Krichen'])
        b = make_paper(2, 'B', al_baha_display_names=['Hassan Khan'])
        self.assertEqual(shared_al_baha_authors(a, b), [])

    def test_no_linked_authors_on_either_side_returns_empty(self):
        a = make_paper(1, 'A', al_baha_display_names=[])
        b = make_paper(2, 'B', al_baha_display_names=[])
        self.assertEqual(shared_al_baha_authors(a, b), [])


class UnionFindTests(unittest.TestCase):
    def test_transitive_grouping(self):
        uf = UnionFind([1, 2, 3, 4, 5])
        uf.union(1, 2)
        uf.union(2, 3)
        uf.union(4, 5)
        groups = sorted(sorted(g) for g in uf.groups())
        self.assertEqual(groups, [[1, 2, 3], [4, 5]])

    def test_singletons_stay_alone(self):
        uf = UnionFind([1, 2, 3])
        uf.union(1, 2)
        groups = {frozenset(g) for g in uf.groups()}
        self.assertIn(frozenset({1, 2}), groups)
        self.assertIn(frozenset({3}), groups)


class RunSelfCheckTests(unittest.TestCase):
    def test_all_five_known_pairs_pass(self):
        # Permanent regression guard for the 2026-12-14 population-filter
        # bug: 5 real production pairs were silently hidden because at
        # least one side of each had AffiliationVerified NULL/FALSE and
        # the old WHERE clause required TRUE.
        self.assertTrue(run_self_check())


class ComputeSummaryOfficialSetScopeTests(unittest.TestCase):
    def test_only_affiliation_verified_true_counted_as_official(self):
        # The scan population is now broader than the official set
        # (2026-12-14 fix) -- compute_summary() must still restrict its
        # official-set impact numbers to AffiliationVerified=TRUE.
        a = make_paper(1, 'Some Title', doi='10.1234/x', affiliation_verified=True)
        b = make_paper(2, 'Some Title', doi='10.1234/x', affiliation_verified=None)
        papers = {1: a, 2: b}
        summary = compute_summary(papers, [(1, 2, 'A', 'same DOI')], {}, {})
        self.assertEqual(summary['scan_population_total'], 2)
        self.assertEqual(summary['official_set_total_before'], 1)  # only paper 1
        # paper 2 (unverified) is the loser (survivor_score prefers
        # affiliation_verified=True) -- not an OFFICIAL duplicate.
        self.assertEqual(summary['duplicate_papers_removed'], 0)
        self.assertEqual(summary['official_duplicate_paper_ids'], [])
        self.assertEqual(summary['loser_paper_ids'], [2])

    def test_official_loser_counted_when_both_sides_verified(self):
        a = make_paper(1, 'Some Title', doi='10.1234/x', affiliation_verified=True, citations=10)
        b = make_paper(2, 'Some Title', doi='10.1234/x', affiliation_verified=True, citations=5)
        papers = {1: a, 2: b}
        summary = compute_summary(papers, [(1, 2, 'A', 'same DOI')], {}, {})
        self.assertEqual(summary['official_set_total_before'], 2)
        self.assertEqual(summary['duplicate_papers_removed'], 1)
        self.assertEqual(summary['official_duplicate_paper_ids'], [2])


if __name__ == '__main__':
    unittest.main()
