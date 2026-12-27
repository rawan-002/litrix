"""The year of a new paper is the year of the issue; stored years never change.

    cd backend
    python test_crossref_issue_year.py

Only on ::1:5433/litrix_mt_test; every test is rolled back. Crossref is a dict.
"""
import csv
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_author_linking as base  # pins the test database, disables .env

import requests
from rest_framework.test import APIRequestFactory, force_authenticate

import crossref_dates as cd
base._streams += [sys.stdout, sys.stderr]     # see there: these re-wrap the console
import manual
base._streams += [sys.stdout, sys.stderr]
from analytics import import_provenance, manual_paper_service, manual_paper_views, paper_submission_service
from analytics.lookups import core
from tools import issue_year_audit as audit
base._streams += [sys.stdout, sys.stderr]

DOI = '10.9999/issue-1'


def on(*parts):
    return {'date-parts': [list(parts)]}


def reply(status, message=None):
    return Mock(status_code=status, json=lambda: {'message': message})


class RuleTests(unittest.TestCase):
    def test_order_of_the_dates(self):
        online, issue = on(2025, 11, 3), {'published-print': on(2026, 2), 'published-online': on(2024)}
        for item, year in (
                ({'published-print': on(2027, 1), 'journal-issue': issue, 'published-online': online}, 2027),
                ({'journal-issue': issue, 'published-online': online}, 2026),
                ({'journal-issue': {'published-online': on(2024)}, 'published-online': online}, 2024),
                ({'published-online': online, 'issued': online}, None),
                ({'published-print': {'date-parts': [[None]]}, 'journal-issue': issue}, 2026),
                ({'published-print': on(0), 'journal-issue': None}, None), ({'published-print': on(9999)}, None),
                ({}, None), (None, None)):
            with self.subTest(item=item):
                self.assertEqual(cd.issue_year_of(item), year)

    def test_dates_that_do_not_replace_the_source_year(self):
        """The four papers the first audit run got wrong, and what must keep working."""
        def issue_online(*parts):
            return {'journal-issue': {'published-online': on(*parts)}}
        for name, item, source, kept in (
                ('4941', issue_online(1970, 1, 1), 2019, True), ('4041', issue_online(2023, 12, 9), 2024, True),
                ('4352', issue_online(2025, 11, 26), 2026, True), ('5620', issue_online(2026, 12), 2025, False),
                ('print date, earlier', {'published-print': on(2016)}, 2017, False),
                ('issue print date, earlier', {'journal-issue': {'published-print': on(2016)}}, 2017, False),
                ('print date, 2 years', {'published-print': on(2020)}, 2018, False),
                ('print date, 3 years', {'published-print': on(2021)}, 2018, True),
                ('no source year', issue_online(2023), None, False), ('no issue date', {}, 2024, False),
                ('no answer', None, 2024, False)):
            with self.subTest(name), patch.object(cd._lookup, 'ask', lambda doi: item), redirect_stdout(io.StringIO()):
                self.assertEqual(cd.doubtful(item, source), kept)
                year = cd.issue_year_of(item)
                expected = (source, 'OpenAlex') if kept or not year else (year, 'CrossRef')
                self.assertEqual(cd.year_for_new_paper(DOI, source, 'OpenAlex'), expected)

    def test_without_a_source_year_the_works_own_date_is_compared(self):
        item = {'published-online': on(2019, 12, 20), 'journal-issue': {'published-online': on(1970, 1, 1)}}
        with patch.object(cd._lookup, 'ask', lambda doi: item):
            self.assertIsNone(cd.issue_year(DOI))
            self.assertEqual(cd.year_for_new_paper(DOI, None, 'Scholar'), (None, 'Scholar'))

    def test_batch_does_not_select_a_field_crossref_refuses(self):
        session = Mock()
        session.get.return_value = reply(200, {'items': [
            {'DOI': '10.9999/A', 'title': ['x'], 'journal-issue': {'published-print': on(2026)}}]})
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            dates = cd.IssueDates(folder, delay=0, session=session)
            dates.load(['10.9999/a', '10.9999/b'])
            self.assertNotIn('select', session.get.call_args.kwargs['params'])
            again = cd.IssueDates(folder, delay=0, session=Mock())
            again.load(['10.9999/a', '10.9999/b'])
            self.assertEqual([again.year(d) for d in ('10.9999/a', '10.9999/b', '10.9999/c')],
                             [(True, 2026), (True, None), (False, None)])


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.took, self.get = 1000.0, 0.1, Mock()

        def get(*a, **k):
            self.clock += self.took
            return self.get(*a, **k)
        self.timeouts = []
        lookup = cd._Lookup()
        fake_time = SimpleNamespace(monotonic=lambda: self.clock, sleep=lambda s: None)
        for p in (patch.object(cd, 'time', fake_time), patch.object(cd, '_lookup', lookup),
                  patch.object(cd.requests, 'Session', lambda: SimpleNamespace(get=get)), redirect_stdout(io.StringIO())):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)

    def test_one_short_request(self):
        self.get.return_value = reply(200, {'published-print': on(2026)})
        self.assertEqual(cd.year_for_new_paper('https://doi.org/' + DOI, 2025, 'OpenAlex'), (2026, 'CrossRef'))
        self.assertEqual((self.get.call_count, self.get.call_args.kwargs['timeout']), (1, 5))

    def test_the_same_paper_is_asked_once(self):
        self.get.side_effect = [requests.Timeout(), reply(200, {'published-print': on(2026), 'type': 'book', 'title': ['x']})]
        self.assertIsNone(cd.work(DOI))                 # no answer is not remembered
        self.assertEqual(cd.work(DOI), {'published-print': on(2026), 'type': 'book'})
        self.assertEqual((cd.issue_year(DOI), self.get.call_count), (2026, 2))
        self.get.side_effect = lambda *a, **k: reply(404)
        for n in range(200):
            self.assertEqual(cd.work(f'10.9999/many-{n}'), {})
        self.assertEqual(len(cd._lookup.answers), cd._Lookup.REMEMBERED)

    def test_failures_keep_the_source_year(self):
        for answer in (reply(404), reply(500), reply(200, {'published-online': on(2024)}), requests.Timeout(), ValueError()):
            cd._lookup.strikes = 0
            cd._lookup.answers.clear()
            self.get.side_effect = [answer]
            self.assertEqual(cd.year_for_new_paper(DOI, 2025, 'OpenAlex'), (2025, 'OpenAlex'))
        self.get.side_effect = MemoryError('anything at all')
        self.assertEqual(cd.year_for_new_paper(DOI, None, 'Scholar'), (None, 'Scholar'))
        self.get.reset_mock()
        for no_doi in (None, '', 'not a doi'):
            self.assertIsNone(cd.issue_year(no_doi))
        self.get.assert_not_called()

    def test_three_slow_or_failed_answers_pause_the_lookups(self):
        for took, answer in ((5, requests.Timeout()), (4, reply(200, {'published-print': on(2026)}))):
            with self.subTest(took=took):
                self.took = took
                self.get.reset_mock()
                self.get.side_effect = lambda *a, **k: (_ for _ in ()).throw(answer) if isinstance(answer, Exception) else answer
                for n in range(50):
                    cd.issue_year(f'{DOI}-{took}-{n}')
                self.assertEqual(self.get.call_count, 3)
                self.clock += 301
                cd.issue_year(DOI)
                self.assertEqual(self.get.call_count, 4)
                cd._lookup.strikes = 0


class ImporterTests(base.ScholarTests):
    """Borrows the fixtures only: load_tests() below drops the inherited tests."""

    def provider(self, paper):
        return self.one('SELECT "AppliedValue", "SourceProvider" FROM "PaperFieldProvenance" '
                        'WHERE "PaperID" = %s AND "FieldName" = \'PubYear\'', paper)

    def year(self, paper):
        return self.one('SELECT "PubYear" FROM "ResearchPaper" WHERE "PaperID" = %s', paper)

    def test_orcid_and_openalex(self):
        run = self.import_run('OPENALEX')
        for n, (issue, stored) in enumerate(((2027, (2027, 'CrossRef')), (None, (2026, 'OpenAlex')))):
            work = self.work(base.ship('Sami Harbi', **base.STRONG))
            doi = work['doi'].replace('https://doi.org/', '')
            self.issue_years[doi] = issue
            paper = self.sync(work, import_run_id=run, source_record_id=f'w{n}')['paper_id']
            self.assertEqual((self.year(paper), self.provider(paper)), (stored[0], (str(stored[0]), stored[1])))
            self.issue_years[doi] = 2020            # stored now: the year stays
            base.orcid.upsert_work(self.cur, work, self.uid)
            self.assertEqual(self.year(paper), stored[0])

    def test_both_scholar_scripts(self):
        for n, script in enumerate(('scholar', 'new_papers'), 1):
            with self.subTest(script=script):
                self.older_paper()
                doi, kept = f'10.9999/sch-{n}', f'10.9999/kept-{n}'
                new, old, plain = self.article(10 * n, 2025), self.article(10 * n + 1, 2025), self.article(10 * n + 2, 2025)
                self.known(new, base.ship('Sami Harbi', **base.STRONG), doi=doi, wid=f'W{n}', year=2025)
                self.known(old, base.ship('Sami Harbi', **base.STRONG), doi=kept, wid=f'W2{n}', year=2025)
                stored = self.stored(old, year=2025)
                self.issue_years.update({doi: 2026, kept: 2026})
                self.run_script(script, new, old, plain)
                paper = self.state(new)[0]
                self.assertEqual((self.year(paper), self.provider(paper)), (2026, ('2026', 'CrossRef')))
                self.assertEqual(self.year(stored), 2025)
                self.assertEqual(self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', stored), kept)
                paper = self.state(plain)[0]
                self.assertEqual((self.year(paper), self.provider(paper)), (2025, ('2025', 'Scholar')))

    def test_a_future_issue_year_does_not_hide_this_years_articles(self):
        this_year = date.today().year
        paper = self.paper()
        self.cur.execute('UPDATE "ResearchPaper" SET "PubYear" = %s WHERE "PaperID" = %s', [this_year + 1, paper])
        self.author(paper, self.uid)
        self.assertEqual(base.scholar_new_papers.latest_pub_year(self.cur, self.uid), this_year)
        self.run_script('new_papers', self.article(1, this_year))
        self.assertIsNotNone(self.state(self.article(1))[0])

    def test_manual_py(self):
        run = self.import_run('SCHOLAR')
        self.issue_years['10.9999/m1'] = 2026
        for n, (doi, stored) in enumerate((('10.9999/m1', (2026, ('2026', 'CrossRef'))), ('10.9999/m2', (2025, ('2025', 'Manual'))))):
            meta = {'title': f'A manual.py paper {n}', 'year': 2025, 'doi': doi}
            paper, status = manual.upsert_paper(self.cur, meta, self.uid, tenant_id=self.tenant,
                                                import_run_id=run, source_record_id=f'm{n}')
            self.assertEqual((status, self.year(paper), self.provider(paper)), ('new', *stored))

    def test_manual_entry_on_the_website(self):
        person = SimpleNamespace(user_id=self.uid, tenant_id=self.tenant, is_authenticated=True, is_active=True,
                                 has_litrix_perm=lambda p: True)
        self.issue_years.update({f'10.9999/e{n}': 2026 for n in (1, 2)})

        def post(view, body, user=person):
            request = APIRequestFactory().post('/', body, format='json')
            force_authenticate(request, user=user)
            return view(request)
        with patch.object(manual_paper_views, 'audit'), \
                patch.object(manual_paper_views.affiliation_auto_verify, 'trigger_verify_for_paper'):
            for title, doi, typed, stored in (
                    ('Typed year wins over the issue', '10.9999/e1', 2024, (2024, ('2024', 'Manual'))),
                    ('Empty year takes the issue year', '10.9999/e2', None, (2026, ('2026', 'CrossRef'))),
                    ('Nobody knows when this appeared', '10.9999/e3', None, (None, None))):
                made = post(manual_paper_views.create_paper, {'title': title, 'doi': doi, 'pub_year': typed})
                self.assertEqual(made.status_code, 201, made.data)
                paper = made.data['paperId']
                self.assertEqual((self.year(paper), self.provider(paper)), stored)
        self.assertEqual([post(manual_paper_views.issue_year, {'doi': d}).data for d in ('10.9999/e1', '10.9999/e3')],
                         [{'year': 2026}, {'year': None}])
        self.assertEqual(post(manual_paper_views.issue_year, {}).status_code, 400)
        person.has_litrix_perm = lambda p: False
        self.assertEqual(post(manual_paper_views.issue_year, {'doi': DOI}).status_code, 403)


class SubmissionTests(base.DbTest):
    CROSSREF = {'title': ['T'], 'container-title': ['J'], 'DOI': DOI, 'published-online': on(2025),
                'journal-issue': {'published-print': on(2026)}}

    def lookup(self, crossref, openalex=None):
        with patch.object(core, '_request_json',
                          lambda url, **k: {'message': crossref} if 'crossref' in url else openalex):
            return core.paper_metadata_by_doi(DOI)

    def test_the_preview_and_the_stored_paper_have_the_issue_year(self):
        found = self.lookup(self.CROSSREF)
        self.assertEqual((found['year'], found['field_sources']['year']), (2026, 'CrossRef'))
        self.assertEqual(self.lookup({**self.CROSSREF, 'journal-issue': {'issue': '4'}})['year'], 2025)
        paper, _ = paper_submission_service._create_paper_from_snapshot(self.cur, self.tenant, DOI, found)
        self.assertEqual(self.one('SELECT "PubYear" FROM "ResearchPaper" WHERE "PaperID" = %s', paper), 2026)

    def test_openalex_metadata_with_a_crossref_issue_year(self):
        openalex = {'title': 'T', 'publication_year': 2025, 'primary_location': {'source': {'display_name': 'J'}}}
        found = self.lookup({'published-print': on(2026)}, openalex)
        self.assertEqual((found['source'], found['year'], found['field_sources']['year']), ('OpenAlex', 2026, 'CrossRef'))
        for item in ({'published-print': on(2030)}, {'journal-issue': {'published-online': on(2024)}}):
            self.assertEqual(self.lookup(item, openalex)['year'], 2025)
        self.assertEqual(self.lookup({**self.CROSSREF, 'journal-issue': {'published-online': on(1970)}})['year'], 2025)
        found = self.lookup({'published-online': on(2024)}, openalex)
        self.assertEqual((found['year'], found['field_sources']['year']), (2025, 'OpenAlex'))


class FakeDates(cd.IssueDates):
    def __init__(self, answers):
        super().__init__(cache_dir=None, session=Mock(side_effect=AssertionError('no network in tests')))
        self.answers = answers

    def load(self, dois):
        self.asked = dois
        self.found = {d: a for d, a in self.answers.items() if d in dois and a is not None}


class AuditTests(base.DbTest):
    def official(self, doi, year, verified=True, excluded=None, details=None):
        paper = self.paper(verified=verified, excluded=excluded, details=details)
        self.cur.execute('UPDATE "ResearchPaper" SET "DOI" = %s, "PubYear" = %s WHERE "PaperID" = %s', [doi, year, paper])
        return paper

    def test_report_and_sql(self):
        self.cur.execute('SELECT COALESCE(MAX("PaperID"), 0) FROM "ResearchPaper"')
        since = self.cur.fetchone()[0]
        p2026 = {'published-print': on(2026, 1)}
        cases = {'late': (2025, p2026, 'year_differs'), 'none': (None, p2026, 'year_differs'),
                 'far': (2019, p2026, 'check'),
                 'before': (2024, {'journal-issue': {'published-online': on(2023, 12, 9)}}, 'check'), 'same': (2026, p2026, None),
                 'online': (2025, {}, 'no_issue_date'), 'silent': (2025, None, 'not_answered')}
        papers = {k: self.official(f'10.9999/au-{k}', year) for k, (year, _, _) in cases.items()}
        papers['nodoi'] = self.official(None, 2025)
        for n, kw in enumerate((dict(verified=False), dict(verified=None), dict(excluded='preprint'),
                                dict(details={'year_fix_20261227': {'old': 1}}))):
            self.official(f'10.9999/skip-{n}', 2025, **kw)
        dates = FakeDates({f'10.9999/au-{k}': item for k, (_, item, _) in cases.items()})
        shared = base.SharedConnection()
        shared.set_session = Mock()
        before = self.everything()
        out = io.StringIO()
        slug = self.one('SELECT "Slug" FROM "Tenant" WHERE "TenantID" = %s', self.tenant)
        with tempfile.TemporaryDirectory() as folder, patch.object(audit, 'db', lambda: shared), redirect_stdout(out):
            rows = audit.main(['--tenant-slug', slug, '--since-paper-id', str(since)], dates=dates, output_dir=folder)
            files = {f.rsplit('.', 1)[1]: Path(folder, f).read_bytes() for f in os.listdir(folder)}
        self.assertEqual(self.everything(), before)
        shared.set_session.assert_called_once_with(readonly=True)
        self.assertEqual({r['PaperID']: r['Result'] for r in rows},
                         {**{papers[k]: result for k, (_, _, result) in cases.items() if result}, papers['nodoi']: 'no_doi'})
        self.assertNotIn(b'\r', files['csv'] + files['sql'])
        table = list(csv.DictReader(io.StringIO(files['csv'].decode('utf-8-sig'))))
        self.assertEqual((table[0]['PubYear'], table[0]['IssueYear'], table[0]['Difference']), ('2025', '2026', '1'))

        # The SQL does what it says when a person runs it, and only for these papers.
        sql = files['sql'].decode()
        for name in ('far', 'before'):
            self.assertNotIn(f"({papers[name]},", sql)
            self.assertIn(str(papers[name]), {r['PaperID'] for r in table if r['Result'] == 'check'})
        self.cur.execute('UPDATE "ResearchPaper" SET "PubYear" = 2024 WHERE "PaperID" = %s', [papers['late']])
        self.cur.execute(re.sub(r'(?m)^(BEGIN|COMMIT);$', '', sql))
        years = {k: self.one('SELECT "PubYear" FROM "ResearchPaper" WHERE "PaperID" = %s', p) for k, p in papers.items()}
        self.assertEqual(years, {'late': 2024, 'none': 2026, 'far': 2019, 'before': 2024, 'same': 2026, 'online': 2025, 'silent': 2025,
                                 'nodoi': 2025})
        self.assertEqual(self.one(f'''SELECT "VerificationDetails"->'year_fix_{datetime.now(timezone.utc):%Y%m%d}'->>'new'
                                      FROM "ResearchPaper" WHERE "PaperID" = %s''', papers['none']), '2026')

    everything = base.ScholarTests.everything

    def test_excluded_paper_id_and_nothing_to_change(self):
        self.assertIn(4639, audit.SKIPPED_PAPERS)
        self.assertIsNone(audit.fix_sql([{'Result': 'no_doi'}], 1, date.today()))


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (RuleTests, LookupTests, ImporterTests, SubmissionTests, AuditTests):
        suite.addTests(case(name) for name in sorted(vars(case)) if name.startswith('test_'))
    return suite


if __name__ == '__main__':
    unittest.main()
