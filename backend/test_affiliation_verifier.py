"""Phase 3.4 Slice 1 -- mocked tests for affiliation_verifier.py's accuracy
fix: Unicode dash/space normalization in detect_albaha_in_text(), OpenAlex
raw_affiliation_strings scanning in verify_via_openalex(), the Phase A/
Phase B supporting-tier-override rule in verify_paper(), the new
--only-status CLI filter in fetch_pending_papers(), and the logic_revision
audit marker.

No network, no DB. DATABASE_URL is set to a dummy DSN BEFORE importing the
module under test, so its module-level DB_KWARGS setup takes the
DATABASE_URL branch and never calls django.setup() or reads .env (same
hard requirement as the rest of this phase). Every HTTP call and every
tier function is mocked -- the real network functions are never invoked.

Run: cd backend && python -m unittest test_affiliation_verifier -v
"""
import json
import logging
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault('DATABASE_URL', 'postgresql://test@[::1]:5433/litrix_mt_test')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import affiliation_verifier as av  # noqa: E402


class DetectAlbahaUnicodeNormalizationTests(unittest.TestCase):
    """detect_albaha_in_text() -- Unicode dash/space normalization."""

    def test_u2010_hyphen_variant_matches(self):
        # "Al‐Baha University" -- U+2010 HYPHEN instead of ASCII '-'.
        text = 'Faculty of Computing, Al‐Baha University, Saudi Arabia'
        self.assertIsNotNone(av.detect_albaha_in_text(text))

    def test_u2013_en_dash_variant_matches(self):
        # "Al–Baha University" -- U+2013 EN DASH instead of ASCII '-'.
        text = 'Faculty of Computing, Al–Baha University, Saudi Arabia'
        self.assertIsNotNone(av.detect_albaha_in_text(text))

    def test_u2212_minus_sign_variant_matches(self):
        text = 'Al−Baha University'
        self.assertIsNotNone(av.detect_albaha_in_text(text))

    def test_nbsp_space_variant_matches(self):
        # NBSP (U+00A0) between "Al-Baha" and "University".
        text = 'Al-Baha University'
        self.assertIsNotNone(av.detect_albaha_in_text(text))

    def test_plain_ascii_still_matches_unchanged(self):
        self.assertIsNotNone(av.detect_albaha_in_text('Al-Baha University, Saudi Arabia'))

    def test_unrelated_text_still_none(self):
        self.assertIsNone(av.detect_albaha_in_text('Harvard University, USA'))

    def test_empty_and_none_text(self):
        self.assertIsNone(av.detect_albaha_in_text(''))
        self.assertIsNone(av.detect_albaha_in_text(None))


class AiBahaOcrTypoTests(unittest.TestCase):
    """r3: "AI-Baha"/"AI Baha" -- a capital-I OCR/typo confusion of
    lowercase "l" in "Al-Baha" -- accepted ONLY immediately before
    "University" (word-boundaried), never bare, never before an
    unrelated "AI ..." phrase."""

    def test_ai_hyphen_baha_university_is_detected(self):
        self.assertIsNotNone(av.detect_albaha_in_text('AI-Baha University, Saudi Arabia'))

    def test_ai_space_baha_university_is_detected(self):
        self.assertIsNotNone(av.detect_albaha_in_text('AI Baha University, Saudi Arabia'))

    def test_bare_ai_baha_with_no_university_is_not_detected(self):
        self.assertIsNone(av.detect_albaha_in_text('AI-Baha, Saudi Arabia'))

    def test_unrelated_ai_phrase_is_not_detected(self):
        self.assertIsNone(av.detect_albaha_in_text('AI Research Lab, MIT, USA'))


def _authorship(name, institutions=None, raw_affiliation_strings=None):
    return {
        'author': {'display_name': name},
        'institutions': institutions or [],
        'raw_affiliation_strings': raw_affiliation_strings or [],
    }


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json_data = json_data or {}

    def json(self):
        return self._json_data


class VerifyViaOpenAlexRawAffiliationTests(unittest.TestCase):
    """verify_via_openalex() -- raw_affiliation_strings scanning (change 2)."""

    @patch('affiliation_verifier.requests.get')
    def test_raw_affiliation_string_match_returns_true_with_evidence(self, mock_get):
        # PaperID 7960's real shape: institutions[] empty, but
        # raw_affiliation_strings carries the Al-Baha text verbatim.
        mock_get.return_value = _FakeResponse(200, {
            'authorships': [_authorship(
                'Jane Doe',
                institutions=[],
                raw_affiliation_strings=[
                    'Faculty of computing and information , Al-Baha University , '
                    'Al-Aqiq , Saudi Arabia,',
                ],
            )],
        })
        verified, ev = av.verify_via_openalex('10.1/x')
        self.assertTrue(verified)
        self.assertEqual(ev['tier'], 'openalex')
        self.assertEqual(ev['matched_author'], 'Jane Doe')
        self.assertIn('Al-Baha', ev['matched_raw_affiliation'])
        self.assertTrue(ev['matched_substring'])

    @patch('affiliation_verifier.requests.get')
    def test_raw_affiliation_string_counts_toward_completeness_no_match_is_false(self, mock_get):
        # Every author has SOME affiliation data (raw string, no resolved
        # institution) and none mentions Al-Baha -> complete, decisive FALSE.
        mock_get.return_value = _FakeResponse(200, {
            'authorships': [
                _authorship('A', raw_affiliation_strings=['MIT, USA']),
                _authorship('B', raw_affiliation_strings=['Stanford University, USA']),
            ],
        })
        verified, ev = av.verify_via_openalex('10.1/x')
        self.assertFalse(verified)
        self.assertEqual(ev['reason'], 'no_albaha_complete_affiliations')
        self.assertEqual(ev['authors_with_institution'], 2)

    @patch('affiliation_verifier.requests.get')
    def test_author_with_neither_institution_nor_raw_string_is_incomplete(self, mock_get):
        mock_get.return_value = _FakeResponse(200, {
            'authorships': [
                _authorship('A', raw_affiliation_strings=['MIT, USA']),
                _authorship('B'),  # neither institutions nor raw strings
            ],
        })
        verified, ev = av.verify_via_openalex('10.1/x')
        self.assertIsNone(verified)
        self.assertEqual(ev['reason'], 'openalex_incomplete_affiliations')

    @patch('affiliation_verifier.requests.get')
    def test_institution_match_still_works_unchanged(self, mock_get):
        mock_get.return_value = _FakeResponse(200, {
            'authorships': [_authorship(
                'Jane Doe',
                institutions=[{'display_name': 'Al-Baha University', 'ror': '', 'country_code': 'SA'}],
            )],
        })
        verified, ev = av.verify_via_openalex('10.1/x')
        self.assertTrue(verified)
        self.assertEqual(ev['matched_institution'], 'Al-Baha University')


def _tier_result(verified, **extra):
    """Build a (verified, evidence) tuple as _run_tier would return it."""
    ev = dict(extra)
    return verified, ev


class VerifyPaperSupportingOverrideTests(unittest.TestCase):
    """verify_paper() -- the Phase A/Phase B override rule (change 3)."""

    def _run(self, side_effects, mode='strict', doi='10.1/x'):
        """side_effects: dict tier_name -> (verified, evidence_extra)."""
        def fake_run_tier(tier_name, doi_arg):
            v, extra = side_effects.get(tier_name, (None, {'reason': 'not_mocked'}))
            ev = {**extra, 'tier': tier_name}
            return v, ev
        with patch('affiliation_verifier._run_tier', side_effect=fake_run_tier):
            return av.verify_paper(paper_id=1, doi=doi, source='Scholar', mode=mode)

    def test_structured_false_plus_openalex_raw_match_is_supporting_override(self):
        # PaperID 6099's shape: publisher_html says structured no-Al-Baha,
        # OpenAlex carries the raw affiliation string.
        result = self._run({
            'publisher_html': (False, {'reason': 'structured_affiliation_no_albaha'}),
            'pdf':             (None,  {'reason': 'no_oa_pdf_available'}),
            'openalex':        (True,  {'matched_author': 'J', 'matched_raw_affiliation': 'Al-Baha University',
                                         'matched_substring': 'al-baha univ'}),
            'crossref':        (None,  {'reason': 'crossref_not_found'}),
        })
        self.assertTrue(result['verified'])
        self.assertEqual(result['verification_source'], 'openalex')
        self.assertEqual(result['details']['confidence'], 'supporting_override')
        self.assertTrue(result['details']['conflict'])
        self.assertEqual(result['details']['overridden_negative'],
                          {'tier': 'publisher_html', 'reason': 'structured_affiliation_no_albaha'})
        self.assertIn('Al-Baha University', result['details']['matched_raw_affiliation'])

    def test_full_text_miss_plus_openalex_match_is_also_supporting_override(self):
        # PaperID 7960's shape: pdf tier is a FULL-TEXT miss (pdf_no_albaha),
        # not structured -- the override rule applies to BOTH kinds of
        # authoritative negative, per explicit approval.
        result = self._run({
            'publisher_html': (None,  {'reason': 'html_http_403'}),
            'pdf':             (False, {'reason': 'pdf_no_albaha'}),
            'openalex':        (True,  {'matched_author': 'J', 'matched_raw_affiliation': 'Al-Baha University',
                                         'matched_substring': 'al-baha univ'}),
            'crossref':        (None,  {'reason': 'crossref_not_found'}),
        })
        self.assertTrue(result['verified'])
        self.assertEqual(result['details']['confidence'], 'supporting_override')
        self.assertTrue(result['details']['conflict'])
        self.assertEqual(result['details']['overridden_negative']['tier'], 'pdf')
        self.assertEqual(result['details']['overridden_negative']['reason'], 'pdf_no_albaha')

    def test_crossref_match_can_also_override(self):
        result = self._run({
            'publisher_html': (False, {'reason': 'structured_affiliation_no_albaha'}),
            'pdf':             (None,  {'reason': 'no_oa_pdf_available'}),
            'openalex':        (None,  {'reason': 'openalex_incomplete_affiliations'}),
            'crossref':        (True,  {'matched_author': 'J', 'matched_affiliation': 'Al-Baha University',
                                         'matched_substring': 'al-baha univ'}),
        })
        self.assertTrue(result['verified'])
        self.assertEqual(result['verification_source'], 'crossref')
        self.assertEqual(result['details']['confidence'], 'supporting_override')

    def test_structured_false_plus_openalex_no_match_stays_false_unchanged(self):
        result = self._run({
            'publisher_html': (False, {'reason': 'structured_affiliation_no_albaha'}),
            'pdf':             (None,  {'reason': 'no_oa_pdf_available'}),
            'openalex':        (False, {'reason': 'no_albaha_complete_affiliations'}),
            'crossref':        (None,  {'reason': 'crossref_not_found'}),
        })
        self.assertFalse(result['verified'])
        self.assertEqual(result['verification_source'], 'publisher_html')
        self.assertEqual(result['details']['confidence'], 'authoritative')
        self.assertNotIn('conflict', result['details'])

    def test_structured_false_plus_openalex_incomplete_stays_false_unchanged(self):
        # "Incomplete" (None) from a supporting tier must NEVER override.
        result = self._run({
            'publisher_html': (False, {'reason': 'structured_affiliation_no_albaha'}),
            'pdf':             (None,  {'reason': 'no_oa_pdf_available'}),
            'openalex':        (None,  {'reason': 'openalex_incomplete_affiliations'}),
            'crossref':        (None,  {'reason': 'crossref_not_found'}),
        })
        self.assertFalse(result['verified'])
        self.assertEqual(result['details']['confidence'], 'authoritative')
        self.assertNotIn('conflict', result['details'])

    def test_authoritative_true_never_consults_supporting_tiers(self):
        call_log = []

        def fake_run_tier(tier_name, doi_arg):
            call_log.append(tier_name)
            if tier_name == 'publisher_html':
                return True, {'tier': tier_name, 'matched_substring': 'al-baha univ'}
            return None, {'tier': tier_name, 'reason': 'not_reached'}

        with patch('affiliation_verifier._run_tier', side_effect=fake_run_tier):
            result = av.verify_paper(paper_id=1, doi='10.1/x', source='Scholar')

        self.assertTrue(result['verified'])
        self.assertEqual(result['details']['confidence'], 'authoritative')
        self.assertNotIn('openalex', call_log)
        self.assertNotIn('crossref', call_log)

    def test_openalex_incomplete_no_authoritative_data_stays_none(self):
        # Phase A entirely silent + Phase B incomplete -> unchanged NULL path.
        result = self._run({
            'publisher_html': (None, {'reason': 'html_http_403'}),
            'pdf':             (None, {'reason': 'no_oa_pdf_available'}),
            'openalex':        (None, {'reason': 'openalex_incomplete_affiliations'}),
            'crossref':        (None, {'reason': 'crossref_not_found'}),
        })
        self.assertIsNone(result['verified'])
        self.assertEqual(result['verification_source'], 'pending-review')

    def test_performance_mode_structured_false_plus_openalex_match_still_overrides(self):
        result = self._run({
            'publisher_html': (False, {'reason': 'structured_affiliation_no_albaha'}),
            'openalex':        (True,  {'matched_author': 'J', 'matched_raw_affiliation': 'Al-Baha University',
                                         'matched_substring': 'al-baha univ'}),
            'crossref':        (None,  {'reason': 'crossref_not_found'}),
        }, mode='performance')
        self.assertTrue(result['verified'])
        self.assertEqual(result['details']['confidence'], 'supporting_override')


# PaperID 4797 and 5613, as printed.
STUDENTSHIP = '...we would also like to thank the Albaha University for providing a studentship for...'
SPONSORED = 'Funding Statement This research is a part of PhD programme sponsored by the Al Baha University...'
ADDRESS = 'Faculty of Computing and Information, Al\u2011Baha University, Al\u2011Baha 65779, Saudi Arabia'


class AcknowledgementOnlyTests(unittest.TestCase):
    """r5: a thank-you or funding sentence is not an address."""

    def _html(self, body, head=''):
        page = MagicMock(status_code=200, url='https://publisher.test/x', headers={'Content-Type': 'text/html'},
                         text=f'<html><head>{head}</head><body>{body}<p>{"filler text " * 60}</p></body></html>')
        with patch('affiliation_verifier.requests.get', return_value=page):
            return av.verify_via_publisher_html('10.1/x')

    def _pdf(self, *pages):
        unpaywall = MagicMock(status_code=200)
        unpaywall.json.return_value = {'best_oa_location': {'url_for_pdf': 'https://publisher.test/x.pdf'}}
        download = MagicMock(status_code=200, headers={'Content-Type': 'application/pdf'})
        download.iter_content.return_value = [b'%PDF-1.7']
        lib = MagicMock()
        lib.PdfReader.return_value.pages = [MagicMock(**{'extract_text.return_value': p}) for p in pages]
        with patch('affiliation_verifier.requests.get', side_effect=[unpaywall, download]), \
                patch('affiliation_verifier._import_pdf_lib', return_value=lib):
            return av.verify_via_pdf('10.1/x')

    def _tiers(self):
        return (('fulltext', lambda *t: self._html(''.join(f'<p>{x}</p>' for x in t))), ('pdf', lambda *t: self._pdf('\n'.join(t))))

    def test_only_thanks_is_not_a_verdict(self):
        for name, read in self._tiers():
            for text in (STUDENTSHIP, SPONSORED):
                with self.subTest(tier=name, text=text):
                    verified, ev = read(text)
                    self.assertIsNone(verified)
                    self.assertEqual(ev['reason'], 'acknowledgement_only')
                    self.assertIn(text[30:60], ev['matched_context'])

    def test_an_address_after_or_before_the_thanks_still_counts(self):
        for name, read in self._tiers():
            for texts in ((STUDENTSHIP, 'Author details', ADDRESS), (ADDRESS, SPONSORED), (ADDRESS,)):
                with self.subTest(tier=name, texts=texts):
                    verified, ev = read(*texts)
                    self.assertIs(verified, True)
                    self.assertIn('Faculty of Computing', ev['matched_context'])
                    self.assertEqual(ev['matched_substring'], 'al-baha univ')
                    self.assertEqual(ev.get('acknowledgement_matches', 0), len(texts) > 1)

    def test_context_is_right_when_normalizing_changes_the_length(self):
        # Ligatures grow under NFKC, so positions must come from one text.
        _, ev = self._pdf('\ufb03' * 200 + ' ' + ADDRESS)
        self.assertIn('Al-Baha University, Al-Baha 65779', ev['matched_context'])

    def test_no_match_is_unchanged(self):
        self.assertEqual(self._html('<p>MIT</p>')[1]['reason'], 'no_structured_affiliation_data')
        verified, ev = self._pdf('MIT')
        self.assertIs(verified, False)
        self.assertEqual(ev['reason'], 'pdf_no_albaha')

    def test_meta_tag_address_wins_over_a_thanks_in_the_text(self):
        verified, ev = self._html(f'<p>{STUDENTSHIP}</p>',
                                  head=f'<meta name="citation_author_institution" content="{ADDRESS}">')
        self.assertIs(verified, True)
        self.assertEqual(ev['strategy'], 'meta_tag')

    def _verify(self, mode='strict', doi='10.1/x', **tiers):
        def fake(tier, _doi):
            v, reason = tiers.get(tier, (None, 'nothing'))
            return v, {'tier': tier, 'reason': reason}
        with patch('affiliation_verifier._run_tier', side_effect=fake):
            return av.verify_paper(paper_id=1, doi=doi, source='Scholar', mode=mode)

    def test_no_other_tier_can_make_it_false(self):
        thanks = (None, 'acknowledgement_only')
        negatives = {
            'pdf full-text miss': dict(publisher_html=thanks, pdf=(False, 'pdf_no_albaha')),
            'publisher structured': dict(pdf=thanks, publisher_html=(False, 'structured_affiliation_no_albaha')),
            'ieee structured': dict(publisher_html=thanks, ieee_browser=(False, 'no_albaha'), doi='10.1109/x'),
            'openalex complete': dict(publisher_html=thanks, openalex=(False, 'no_albaha_complete_affiliations')),
            'crossref complete': dict(pdf=thanks, crossref=(False, 'no_albaha_complete_affiliations')),
            'nothing else': dict(publisher_html=thanks),
        }
        for name, tiers in negatives.items():
            # Performance mode stops at the first official FALSE, so a later
            # PDF is never read there; that is the mode's own rule.
            for mode in ('strict',) if name == 'publisher structured' else ('strict', 'performance'):
                with self.subTest(name, mode=mode):
                    result = self._verify(mode=mode, **tiers)
                    self.assertIsNone(result['verified'])
                    self.assertEqual(result['verification_source'], 'pending-review')
                    self.assertEqual(result['details']['reason'], 'acknowledgement_only')
                    self.assertIsNone(result['details']['decision_basis'])
                    self.assertEqual(len(result['details']['negative_evidence']), name != 'nothing else')

    def test_a_real_address_in_a_later_tier_wins(self):
        thanks = (None, 'acknowledgement_only')
        for tier in ('pdf', 'openalex', 'crossref'):
            with self.subTest(tier):
                result = self._verify(publisher_html=thanks, **{tier: (True, None)})
                self.assertIs(result['verified'], True)
                self.assertEqual(result['verification_source'], tier)

    def test_revision_is_raised_and_the_resume_version_is_not(self):
        self.assertEqual((av.LOGIC_REVISION, av.VERIFIER_VERSION), ('3.0.0-r6', '3.0.0'))


class JsonLdAddressTests(unittest.TestCase):
    """r6: in JSON-LD only an author's affiliation is an address."""

    AB = {'@type': 'Organization', 'name': 'Al-Baha University'}
    MIT = {'@type': 'Organization', 'name': 'MIT'}

    def _page(self, *data, body=''):
        scripts = ''.join(f'<script type="application/ld+json">{json.dumps(d)}</script>' for d in data)
        page = MagicMock(status_code=200, url='https://publisher.test/x', headers={'Content-Type': 'text/html'},
                         text=f'<html><head>{scripts}</head><body>{body}<p>{"filler text " * 60}</p></body></html>')
        with patch('affiliation_verifier.requests.get', return_value=page):
            return av.verify_via_publisher_html('10.1/x')

    def _article(self, **extra):
        return {'@type': 'ScholarlyArticle', 'author': [{'@type': 'Person', 'name': 'A', 'affiliation': self.MIT}], **extra}

    def test_named_anywhere_but_an_author_affiliation_is_ignored(self):
        cases = {
            **{key: self._article(**{key: self.AB}) for key in
               ('funder', 'sponsor', 'publisher', 'sourceOrganization', 'provider', 'copyrightHolder')},
            'funder list': self._article(funder=[self.MIT, self.AB]),
            'funding grant': self._article(funding={'@type': 'Grant', 'funder': self.AB}),
            'abstract': self._article(description='We thank Al-Baha University.'),
            'editor': self._article(editor={'name': 'E', 'affiliation': self.AB}),
            'cited paper': self._article(citation=[{'author': [{'name': 'C', 'affiliation': self.AB}]}]),
            'funder of the author': self._article(author={'name': 'A', 'affiliation': self.MIT, 'funder': self.AB}),
            'funder in @graph': {'@graph': [self._article(funder={'@id': '#ab'}), {**self.AB, '@id': '#ab'}]},
            'person who is no author': {'@graph': [self._article(), {'@type': 'Person', 'affiliation': self.AB}]},
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assertIsNone(av._search_jsonld_for_albaha(data))

    def test_funder_only_continues_with_the_next_strategies(self):
        funded = self._article(funder=self.AB)
        verified, ev = self._page(funded)
        self.assertIsNone(verified)
        self.assertEqual(ev['reason'], 'no_structured_affiliation_data')
        self.assertEqual(self._page(funded, body='<p class="affiliation">MIT</p>')[1]['reason'],
                         'structured_affiliation_no_albaha')
        self.assertEqual(self._page(funded, body=f'<p class="affiliation">{ADDRESS}</p>')[1]['strategy'],
                         'publisher_selector')
        self.assertEqual(self._page(funded, body=f'<p>{ADDRESS}</p>')[1]['strategy'], 'fulltext')
        self.assertEqual(self._page(funded, body=f'<p>{STUDENTSHIP}</p>')[1]['reason'], 'acknowledgement_only')
        # A later script on the same page is still read.
        self.assertEqual(self._page(funded, self._article(author={'affiliation': self.AB}))[1]['strategy'], 'jsonld')

    def test_author_affiliations_count(self):
        person = {'@type': 'Person', 'name': 'B', 'affiliation': self.AB}
        cases = {
            'funder plus author': (self._article(funder=self.AB, author=[person]), '$.author[0].affiliation.name'),
            'one author': (self._article(author=person), '$.author.affiliation.name'),
            'later author, later affiliation': (
                self._article(author=[{'affiliation': self.MIT}, {'affiliation': [self.MIT, self.AB]}]),
                '$.author[1].affiliation[1].name'),
            'creator': (self._article(creator=[person]), '$.creator[0].affiliation.name'),
            'contributor': (self._article(contributor=person), '$.contributor.affiliation.name'),
            'top-level list': ([{'@type': 'WebPage'}, self._article(author=[person])], '$[1].author[0].affiliation.name'),
            '@graph': ({'@graph': [{'@type': 'WebSite'}, self._article(author=[person])]},
                       '$.@graph[1].author[0].affiliation.name'),
            # Frontiers: a list of plain strings.
            'strings': (self._article(author=[{'name': 'B', 'affiliation': ['MIT', ADDRESS]}]),
                        '$.author[0].affiliation[1]'),
            # Springer: under mainEntity, the full address inside the organization.
            'mainEntity': ({'mainEntity': self._article(author=[{'affiliation': [
                {'name': 'College', 'address': {'@type': 'PostalAddress', 'name': ADDRESS}}]}])},
                '$.mainEntity.author[0].affiliation[0].address.name'),
            'ROR only': (self._article(author={'affiliation': {'@id': 'https://ror.org/0403jak37'}}),
                         '$.author.affiliation.@id'),
            # MDPI: authors are pointers to other nodes of @graph.
            'pointer to a person': (
                {'@graph': [{**person, '@id': '#p'}, self._article(author=[{'@id': '#p'}])]},
                '$.@graph[1].author[0]->#p.affiliation.name'),
            'pointer to person and organization': (
                {'@graph': [self._article(author=[{'@id': '#p'}], funder={'@id': '#ab'}),
                            {'@id': '#p', 'affiliation': {'@id': '#ab'}}, {**self.AB, '@id': '#ab'}]},
                '$.@graph[0].author[0]->#p.affiliation->#ab.name'),
        }
        for name, (data, path) in cases.items():
            with self.subTest(name):
                verified, ev = self._page(data)
                self.assertIs(verified, True)
                self.assertEqual((ev['strategy'], ev['matched_path']), ('jsonld', path))

    def test_pointers_in_a_circle_end(self):
        data = {'@graph': [self._article(author={'@id': '#p'}),
                           {'@id': '#p', 'affiliation': {'@id': '#o'}}, {'@id': '#o', 'member': {'@id': '#p'}}]}
        self.assertIsNone(av._search_jsonld_for_albaha(data))


class LogicRevisionStampTests(unittest.TestCase):
    """logic_revision must be present in details for TRUE, FALSE, and None
    results, and must NEVER be referenced by the resume SQL."""

    def _run(self, side_effects, doi='10.1/x'):
        def fake_run_tier(tier_name, doi_arg):
            v, extra = side_effects.get(tier_name, (None, {'reason': 'not_mocked'}))
            return v, {**extra, 'tier': tier_name}
        with patch('affiliation_verifier._run_tier', side_effect=fake_run_tier):
            return av.verify_paper(paper_id=1, doi=doi, source='Scholar')

    def test_logic_revision_present_on_true(self):
        result = self._run({'publisher_html': (True, {'matched_substring': 'al-baha univ'})})
        self.assertEqual(result['details']['logic_revision'], av.LOGIC_REVISION)

    def test_logic_revision_present_on_false(self):
        result = self._run({
            'publisher_html': (False, {'reason': 'structured_affiliation_no_albaha'}),
            'pdf':             (None,  {'reason': 'no_oa_pdf_available'}),
            'openalex':        (False, {'reason': 'no_albaha_complete_affiliations'}),
            'crossref':        (None,  {'reason': 'crossref_not_found'}),
        })
        self.assertFalse(result['verified'])
        self.assertEqual(result['details']['logic_revision'], av.LOGIC_REVISION)

    def test_logic_revision_present_on_none(self):
        result = self._run({
            'publisher_html': (None, {'reason': 'html_http_403'}),
            'pdf':             (None, {'reason': 'no_oa_pdf_available'}),
            'openalex':        (None, {'reason': 'openalex_incomplete_affiliations'}),
            'crossref':        (None, {'reason': 'crossref_not_found'}),
        })
        self.assertIsNone(result['verified'])
        self.assertEqual(result['details']['logic_revision'], av.LOGIC_REVISION)

    def test_inconclusive_kept_existing_stamps_logic_revision_too(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        result = {'verified': None, 'verification_source': 'pending-review',
                   'details': {'reason': 'no_conclusive_data'}}
        av.update_paper_verification(mock_conn, paper_id=42, result=result, existing_verified=True)
        executed_sql, executed_params = mock_cur.execute.call_args[0]
        self.assertIn('COALESCE', executed_sql)
        import json as _json
        payload = _json.loads(executed_params[0])
        self.assertEqual(payload['logic_revision'], av.LOGIC_REVISION)
        self.assertEqual(payload['verifier_version'], av.VERIFIER_VERSION)

    def test_resume_sql_unchanged_keyed_only_on_verifier_version(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.fetch_pending_papers(mock_conn, source_filter='Scholar', limit=None,
                                resume=True, re_verify=False)
        executed_sql, executed_params = mock_cur.execute.call_args[0]
        self.assertIn('VerificationDetails', executed_sql)
        self.assertIn('verifier_version', executed_params)
        self.assertNotIn('logic_revision', executed_sql)
        self.assertNotIn('logic_revision', executed_params)


class OnlyStatusFilterTests(unittest.TestCase):
    """--only-status / fetch_pending_papers() SQL-building (change 4)."""

    def _captured_sql(self, **kwargs):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.fetch_pending_papers(mock_conn, source_filter='Scholar', limit=None, **kwargs)
        sql, params = mock_cur.execute.call_args[0]
        return sql, params

    def test_only_status_false_adds_affiliationverified_false_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False, only_status='false')
        self.assertIn('"AffiliationVerified" = FALSE', sql)

    def test_only_status_null_adds_is_null_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False, only_status='null')
        self.assertIn('"AffiliationVerified" IS NULL', sql)

    def test_only_status_pending_adds_verificationsource_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False, only_status='pending')
        self.assertIn('"VerificationSource" = %s', sql)
        self.assertIn('pending-review', params)

    def test_default_selection_unchanged_when_only_status_omitted(self):
        # The sync chain never passes --only-status -- confirm the SQL is
        # byte-for-byte what it was before this slice (resume clause only,
        # no AffiliationVerified=FALSE/IS NULL/pending clause added).
        sql, params = self._captured_sql(resume=True, re_verify=False)
        self.assertNotIn('"AffiliationVerified" = FALSE', sql)
        self.assertIn('rp."AffiliationVerified" IS NULL', sql)  # resume clause present
        self.assertIn('verifier_version', params)

    def test_only_status_combines_with_re_verify_resume_clause_absent(self):
        # re_verify=True must skip the resume clause entirely (unchanged
        # behavior) while only_status's clause still applies.
        sql, params = self._captured_sql(resume=True, re_verify=True, only_status='false')
        self.assertIn('"AffiliationVerified" = FALSE', sql)
        self.assertNotIn('verifier_version', params)

    def test_only_status_combines_with_limit_and_years_and_source(self):
        sql, params = self._captured_sql(
            resume=True, re_verify=True, only_status='false', years=[2024, 2025],
        )
        self.assertIn('"AffiliationVerified" = FALSE', sql)
        self.assertIn('"PubYear" = ANY(%s)', sql)
        self.assertIn([2024, 2025], params)
        self.assertIn('Scholar', params)


class ManualReviewProtectionTests(unittest.TestCase):
    """Phase 3.4 Slice 1b, change 1 -- manual-review rows are protected from
    automated selection (fetch_pending_papers) and automated overwrite
    (update_paper_verification), both by default."""

    def _captured_sql(self, **kwargs):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.fetch_pending_papers(mock_conn, source_filter='Scholar', limit=None, **kwargs)
        sql, params = mock_cur.execute.call_args[0]
        return sql, params

    def test_excluded_by_default(self):
        sql, params = self._captured_sql(resume=True, re_verify=False)
        self.assertIn('VerificationSource', sql)
        self.assertIn('<> %s', sql)
        self.assertIn('manual-review', params)

    def test_included_with_flag(self):
        sql, params = self._captured_sql(resume=True, re_verify=False,
                                         include_manual_review=True)
        self.assertNotIn('manual-review', params)

    def test_default_sql_unchanged_except_manual_review_exclusion(self):
        # Everything else about the default (resume=True, re_verify=False,
        # only_status omitted) selection is untouched by this slice.
        sql, params = self._captured_sql(resume=True, re_verify=False)
        self.assertIn('rp."AffiliationVerified" IS NULL', sql)  # resume clause present
        self.assertIn('verifier_version', params)
        self.assertNotIn('"AffiliationVerified" = FALSE', sql)  # no only_status clause
        self.assertNotIn('logic_revision', params)  # skip_current_revision off by default

    def test_update_guard_skips_manual_review_row(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchone.return_value = ('manual-review',)
        result = {'verified': False, 'verification_source': 'publisher_html',
                   'details': {'reason': 'structured_affiliation_no_albaha'}}
        av.update_paper_verification(mock_conn, paper_id=99, result=result,
                                     existing_verified=None)
        # Only the guard's own SELECT ... FOR UPDATE ran; the write never did.
        self.assertEqual(mock_cur.execute.call_count, 1)
        select_sql = mock_cur.execute.call_args[0][0]
        self.assertIn('FOR UPDATE', select_sql)

    def test_update_guard_bypassed_with_include_manual_review(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchone.return_value = ('manual-review',)
        result = {'verified': False, 'verification_source': 'publisher_html',
                   'details': {'reason': 'structured_affiliation_no_albaha'}}
        av.update_paper_verification(mock_conn, paper_id=99, result=result,
                                     existing_verified=None, include_manual_review=True)
        # No guard SELECT at all -- straight to the write.
        self.assertEqual(mock_cur.execute.call_count, 1)
        write_sql = mock_cur.execute.call_args[0][0]
        self.assertIn('UPDATE "ResearchPaper"', write_sql)


class SkipCurrentRevisionTests(unittest.TestCase):
    """Phase 3.4 Slice 1b, change 2 -- --skip-current-revision filter."""

    def _captured_sql(self, **kwargs):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.fetch_pending_papers(mock_conn, source_filter='Scholar', limit=None, **kwargs)
        sql, params = mock_cur.execute.call_args[0]
        return sql, params

    def test_flag_absent_no_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False)
        self.assertNotIn('logic_revision', sql)
        self.assertNotIn('logic_revision', params)

    def test_flag_present_adds_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False,
                                         skip_current_revision=True)
        self.assertIn('logic_revision', params)
        self.assertIn(av.LOGIC_REVISION, params)

    def test_combined_with_re_verify_and_only_status_false(self):
        sql, params = self._captured_sql(
            resume=True, re_verify=True, only_status='false',
            skip_current_revision=True,
        )
        self.assertIn('"AffiliationVerified" = FALSE', sql)
        self.assertIn('logic_revision', params)
        self.assertIn(av.LOGIC_REVISION, params)
        # re_verify=True still skips the resume/verifier_version clause.
        self.assertNotIn('verifier_version', params)
        # manual-review exclusion still applies (default on).
        self.assertIn('manual-review', params)


class AlbahaIdentifiersTests(unittest.TestCase):
    """Phase 3.4 Slice 2, change 1 -- ALBAHA_IDENTIFIERS fix: the OpenAlex
    institution id (I52207611) and its ROR suffix (0403jak37) are the
    verified identifiers for Al-Baha University in OpenAlex; the old ROR
    '0270eb240' never resolved to Al-Baha there and has been removed."""

    def test_correct_ror_suffix_matches(self):
        self.assertIsNotNone(av.detect_albaha_in_text('https://ror.org/0403jak37'))

    def test_openalex_institution_id_matches(self):
        self.assertIsNotNone(av.detect_albaha_in_text('https://openalex.org/I52207611'))

    def test_old_incorrect_ror_no_longer_matches(self):
        # '0270eb240' never resolved to Al-Baha in OpenAlex (Phase 3.4
        # Slice 2 finding) -- removed from ALBAHA_IDENTIFIERS so it can
        # never again produce a false positive.
        self.assertIsNone(av.detect_albaha_in_text('https://ror.org/0270eb240'))

    def test_identifiers_list_contents(self):
        self.assertIn('0403jak37', av.ALBAHA_IDENTIFIERS)
        self.assertIn('I52207611', av.ALBAHA_IDENTIFIERS)
        self.assertNotIn('0270eb240', av.ALBAHA_IDENTIFIERS)


class ThirdPartyLogLevelTests(unittest.TestCase):
    """Phase 3.4 Slice 2, change 4 -- pypdf/PyPDF2's own loggers are quieted
    to ERROR (module-level side effect of importing affiliation_verifier),
    without touching the module's own 'verifier' logger."""

    def test_pypdf_logger_quieted(self):
        self.assertEqual(logging.getLogger('pypdf').level, logging.ERROR)

    def test_pypdf2_logger_quieted(self):
        self.assertEqual(logging.getLogger('PyPDF2').level, logging.ERROR)

    def test_own_logger_unaffected(self):
        self.assertEqual(av.log.name, 'verifier')
        self.assertNotEqual(av.log.getEffectiveLevel(), logging.ERROR)


class XmlContentDetectionTests(unittest.TestCase):
    """Phase 3.4 Slice 2, change 4 -- _looks_like_xml() detects an XML
    response (JATS/PMC-style publisher pages) so verify_via_publisher_html()
    parses it with bs4's 'xml' feature instead of 'lxml'/'html.parser'
    (avoids XMLParsedAsHTMLWarning AND is the correct parser)."""

    def test_xml_content_type_detected(self):
        self.assertTrue(av._looks_like_xml('<root/>', 'application/xml; charset=utf-8'))

    def test_text_xml_content_type_detected(self):
        self.assertTrue(av._looks_like_xml('<root/>', 'text/xml'))

    def test_xhtml_content_type_not_treated_as_xml(self):
        self.assertFalse(av._looks_like_xml('<html/>', 'application/xhtml+xml'))

    def test_xml_prolog_detected_without_content_type(self):
        html = '<?xml version="1.0" encoding="UTF-8"?><article>...</article>'
        self.assertTrue(av._looks_like_xml(html, ''))

    def test_plain_html_not_detected_as_xml(self):
        self.assertFalse(av._looks_like_xml('<html><body>Hi</body></html>', 'text/html'))

    def test_empty_content_type_and_html_body(self):
        self.assertFalse(av._looks_like_xml('   <!DOCTYPE html><html></html>', ''))


class ImportRunAndPaperIdFilterTests(unittest.TestCase):
    """Phase 3.6 Slice 1 -- --import-run / --paper-id selectors on
    fetch_pending_papers(). Both are pure additions (ANDed onto the WHERE
    list, same shape as user_id/department_id above) -- default behavior
    (neither passed) must be byte-for-byte unchanged."""

    def _captured_sql(self, **kwargs):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.fetch_pending_papers(mock_conn, source_filter='Scholar', limit=None, **kwargs)
        sql, params = mock_cur.execute.call_args[0]
        return sql, params

    def test_import_run_id_adds_paperimportrecord_exists_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False, import_run_id=4)
        self.assertIn('"PaperImportRecord"', sql)
        self.assertIn('"ImportRunID" = %s', sql)
        self.assertIn("'CREATED'", sql)
        self.assertIn("'UPDATED'", sql)
        self.assertIn(4, params)

    def test_paper_ids_adds_any_clause(self):
        sql, params = self._captured_sql(resume=True, re_verify=False, paper_ids=[101, 102])
        self.assertIn('"PaperID" = ANY(%s)', sql)
        self.assertIn([101, 102], params)

    def test_empty_paper_ids_list_adds_no_clause(self):
        # paper_ids=[] is falsy -- must behave exactly like paper_ids=None,
        # not add an ANY(%s) clause that would match nothing.
        sql, params = self._captured_sql(resume=True, re_verify=False, paper_ids=[])
        self.assertNotIn('"PaperID" = ANY(%s)', sql)

    def test_default_selection_unchanged_when_neither_passed(self):
        sql, params = self._captured_sql(resume=True, re_verify=False)
        self.assertNotIn('"PaperImportRecord"', sql)
        self.assertNotIn('"PaperID" = ANY(%s)', sql)
        self.assertIn('verifier_version', params)  # resume clause still present, unchanged

    def test_manual_review_exclusion_still_applies_with_import_run(self):
        # The manual-review exclusion (unconditional, ANDed in first) must
        # never be bypassed by either new selector.
        sql, params = self._captured_sql(resume=True, re_verify=False, import_run_id=4)
        self.assertIn('manual-review', params)

    def test_manual_review_exclusion_still_applies_with_paper_ids(self):
        sql, params = self._captured_sql(resume=True, re_verify=False, paper_ids=[101])
        self.assertIn('manual-review', params)

    def test_import_run_and_paper_ids_are_independent_and_combine(self):
        sql, params = self._captured_sql(
            resume=True, re_verify=False, import_run_id=4, paper_ids=[101, 102],
        )
        self.assertIn('"PaperImportRecord"', sql)
        self.assertIn('"PaperID" = ANY(%s)', sql)
        self.assertIn(4, params)
        self.assertIn([101, 102], params)

    def test_import_run_combines_with_only_status_and_source(self):
        sql, params = self._captured_sql(
            resume=True, re_verify=True, import_run_id=4, only_status='null',
        )
        self.assertIn('"PaperImportRecord"', sql)
        self.assertIn('"AffiliationVerified" IS NULL', sql)
        self.assertIn('Scholar', params)  # source_filter from _captured_sql's own default


def _crossref_payload(items):
    return {'message': {'items': items}}


def _crossref_item(doi, title, year, author_names):
    """`author_names` is a list of full name strings (e.g. 'Mahmoud
    Ghaly') or a bare surname (e.g. 'Deepak') -- split into Crossref's own
    {given, family} shape, matching real Crossref responses closely
    enough for doi_identity_match()'s surname+first-initial comparison."""
    authors = []
    for n in author_names:
        parts = n.split()
        given = ' '.join(parts[:-1])
        family = parts[-1] if parts else ''
        authors.append({'given': given, 'family': family})
    return {
        'DOI': doi,
        'title': [title],
        'issued': {'date-parts': [[year]]},
        'author': authors,
    }


def _openalex_payload(results):
    return {'results': results}


def _openalex_result(doi, title, year, names):
    return {
        'doi': f'https://doi.org/{doi}' if doi else None,
        'title': title,
        'publication_year': year,
        'authorships': [{'author': {'display_name': n}} for n in names],
    }


_EMPTY_OPENALEX = _FakeResponse(200, _openalex_payload([]))


class ResolveDoiByTitleHardeningTests(unittest.TestCase):
    """resolve_doi_by_title() -- 2026-12-07 hardening: absent evidence must
    mean NO MATCH, never agreement (PaperID 5973: a 2024 Scholar record,
    unsplit AuthorNameRaw containing "Ghaly", received the DOI of an
    unrelated 2022 Shahraki/Abbasi/Taherkordi/Jurcut paper)."""

    SHARED_TITLE = 'A Deep Learning Approach For Network Traffic Classification'

    @patch('affiliation_verifier.requests.get')
    def test_paperid_5973_shaped_fixture_does_not_match_unrelated_paper(self, mock_get):
        mock_get.side_effect = [
            _FakeResponse(200, _crossref_payload([
                _crossref_item('10.1016/j.comnet.2022.108836', self.SHARED_TITLE, 2022,
                                ['Reza Shahraki', 'Amin Abbasi', 'Alex Taherkordi',
                                 'Caroline Jurcut']),
            ])),
            _EMPTY_OPENALEX,
        ]
        doi, via, skip_reason = av.resolve_doi_by_title(
            self.SHARED_TITLE, year=2024,
            authors_raw='DAS 1Dr. D. Haripriya, 2Mahmoud Abou Ghaly, 3A. Deepak, 4Kamal Sharma',
        )
        self.assertIsNone(doi)
        self.assertIsNone(via)
        self.assertEqual(skip_reason, 'insufficient_evidence')

    @patch('affiliation_verifier.requests.get')
    def test_genuine_match_with_year_and_author_evidence_still_resolves(self, mock_get):
        mock_get.side_effect = [
            _FakeResponse(200, _crossref_payload([
                _crossref_item('10.1234/real-match', self.SHARED_TITLE, 2024,
                                ['Mahmoud Ghaly', 'A. Deepak']),
            ])),
        ]
        doi, via, skip_reason = av.resolve_doi_by_title(
            self.SHARED_TITLE, year=2024,
            authors_raw='2Mahmoud Abou Ghaly, 3A. Deepak',
        )
        self.assertEqual(doi, '10.1234/real-match')
        self.assertEqual(via, 'crossref-title')
        self.assertIsNone(skip_reason)

    @patch('affiliation_verifier.requests.get')
    def test_missing_our_year_is_no_match_even_with_title_and_author_evidence(self, mock_get):
        mock_get.side_effect = [
            _FakeResponse(200, _crossref_payload([
                _crossref_item('10.1234/real-match', self.SHARED_TITLE, 2022, ['Mahmoud Ghaly']),
            ])),
            _EMPTY_OPENALEX,
        ]
        doi, via, skip_reason = av.resolve_doi_by_title(
            self.SHARED_TITLE, year=None, authors_raw='Mahmoud Ghaly',
        )
        self.assertIsNone(doi)
        self.assertEqual(skip_reason, 'insufficient_evidence')

    @patch('affiliation_verifier.requests.get')
    def test_missing_author_evidence_is_no_match_even_with_title_and_year_match(self, mock_get):
        mock_get.side_effect = [
            _FakeResponse(200, _crossref_payload([
                _crossref_item('10.1234/real-match', self.SHARED_TITLE, 2024, ['Mahmoud Ghaly']),
            ])),
            _EMPTY_OPENALEX,
        ]
        doi, via, skip_reason = av.resolve_doi_by_title(
            self.SHARED_TITLE, year=2024, authors_raw=None,
        )
        self.assertIsNone(doi)
        self.assertEqual(skip_reason, 'insufficient_evidence')

    @patch('affiliation_verifier.requests.get')
    def test_duplicate_doi_already_owned_by_another_paper_is_no_match(self, mock_get):
        mock_get.side_effect = [
            _FakeResponse(200, _crossref_payload([
                _crossref_item('10.1234/already-taken', self.SHARED_TITLE, 2024,
                                ['Mahmoud Ghaly']),
            ])),
            _EMPTY_OPENALEX,
        ]
        doi, via, skip_reason = av.resolve_doi_by_title(
            self.SHARED_TITLE, year=2024, authors_raw='Mahmoud Ghaly',
            known_dois={'10.1234/already-taken': 77},
        )
        self.assertIsNone(doi)
        self.assertEqual(skip_reason, 'duplicate_doi_owned_by_paper_77')

    @patch('affiliation_verifier.requests.get')
    def test_no_candidate_at_all_is_distinguished_from_insufficient_evidence(self, mock_get):
        mock_get.side_effect = [_FakeResponse(200, _crossref_payload([])), _EMPTY_OPENALEX]
        doi, via, skip_reason = av.resolve_doi_by_title(
            self.SHARED_TITLE, year=2024, authors_raw='Mahmoud Ghaly',
        )
        self.assertIsNone(doi)
        self.assertEqual(skip_reason, 'no_candidate_found')


class ExcludedReasonGuardTests(unittest.TestCase):
    """2026-12-10 re-audit follow-up: fetch_pending_papers() must NEVER
    select an excluded (ExcludedReason IS NOT NULL) row, regardless of any
    other argument combination -- confirms the existing, unconditional
    guard stays unconditional."""

    def _captured_sql(self, **kwargs):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.fetch_pending_papers(mock_conn, source_filter='Scholar', limit=None, **kwargs)
        sql, params = mock_cur.execute.call_args[0]
        return sql, params

    def test_excluded_reason_is_null_with_resume(self):
        sql, _ = self._captured_sql(resume=True, re_verify=False)
        self.assertIn('rp."ExcludedReason" IS NULL', sql)

    def test_excluded_reason_is_null_with_re_verify(self):
        sql, _ = self._captured_sql(resume=False, re_verify=True)
        self.assertIn('rp."ExcludedReason" IS NULL', sql)

    def test_excluded_reason_is_null_with_include_manual_review(self):
        sql, _ = self._captured_sql(resume=True, re_verify=False, include_manual_review=True)
        self.assertIn('rp."ExcludedReason" IS NULL', sql)

    def test_excluded_reason_is_null_with_explicit_paper_ids(self):
        # Even an explicit --paper-id list (e.g. a single Manual Entry
        # submission) must not bypass the exclusion guard.
        sql, _ = self._captured_sql(resume=True, re_verify=False, paper_ids=[101, 102])
        self.assertIn('rp."ExcludedReason" IS NULL', sql)


class CmdReportExcludesNonOfficialRowsTests(unittest.TestCase):
    """2026-12-10: cmd_report()'s VERIFICATION REPORT must count only the
    official set (ExcludedReason IS NULL) -- the bug this fixes: it was
    showing 1091 Al-Baha papers against an official total of 1065 (the
    26-row gap being the AffiliationVerified=TRUE preprint/erratum
    exclusions applied that day), because the report counted every row
    regardless of ExcludedReason."""

    def test_main_query_filters_excluded_rows(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.cmd_report(mock_conn)
        all_sql = [c.args[0] for c in mock_cur.execute.call_args_list]
        self.assertTrue(any('rp."ExcludedReason" IS NULL' in sql for sql in all_sql))

    def test_a_separate_query_reports_excluded_counts_by_reason(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.cmd_report(mock_conn)
        all_sql = [c.args[0] for c in mock_cur.execute.call_args_list]
        self.assertTrue(any('rp."ExcludedReason" IS NOT NULL' in sql for sql in all_sql))

    def test_year_scope_applies_to_the_excluded_breakdown_too(self):
        mock_conn = MagicMock()
        mock_cur = mock_conn.cursor.return_value.__enter__.return_value
        mock_cur.fetchall.return_value = []
        av.cmd_report(mock_conn, years=[2023, 2024])
        calls = mock_cur.execute.call_args_list
        excluded_calls = [c for c in calls if 'rp."ExcludedReason" IS NOT NULL' in c.args[0]]
        self.assertEqual(len(excluded_calls), 1)
        self.assertIn('rp."PubYear" = ANY(%s)', excluded_calls[0].args[0])
        self.assertIn([2023, 2024], excluded_calls[0].args[1])


if __name__ == '__main__':
    unittest.main(verbosity=2)
