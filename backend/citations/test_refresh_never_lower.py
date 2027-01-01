"""citations/refresh_hybrid.py: a citation count is never lowered, a paper never
gets the count of a different paper, and every write can be undone.

Real rows in the local test database, invented data, no network: OpenAlex and
SerpAPI are replaced, and .env is never read.

    cd backend && python citations/test_refresh_never_lower.py
"""
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

DSN = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DATABASE_URL'] = DSN
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'
import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

import psycopg2  # noqa: E402
from psycopg2.extras import Json  # noqa: E402

_streams = [sys.stdout, sys.stderr]     # the script re-wraps the console on import
import refresh_hybrid as rh  # noqa: E402

MIGRATION = HERE.parent / 'migrations' / '20270101_citation_refresh_undo.sql'
USER, P1 = 9907001, 9907101
OLD_YEARS = {'2020': 4, '2021': 6}


def work(total, years=None, **more):
    """An OpenAlex work. paper() gives it the stored title unless it has one."""
    return {'cited_by_count': total,
            'counts_by_year': [{'year': int(y), 'cited_by_count': n} for y, n in (years or {}).items()], **more}


def found_work(title, total, authors=('Sami Harbiqui',), year=2019, doi=None):
    """A work as the title search returns it."""
    return work(total, {'2025': total}, title=title, publication_year=year, doi=doi,
                authorships=[{'author': {'display_name': a}} for a in authors])


def scholar_result(title, total, summary='S Harbiqui - Journal of Invented Work, 2019 - example.org', **info):
    """A SerpAPI organic result."""
    return {'title': title, 'publication_info': {'summary': summary, **info},
            'inline_links': {} if total is None else {'cited_by': {'total': total}}}


class TitlesMatchTest(unittest.TestCase):

    DIFFERENT = [
        ('Data Migration in Graph-oriented Databases.', 'Graph Matching in Graph-Oriented Databases'),
        ('Intrusion Detection System for Internet of Things with Deep Learning',
         'Intrusion Detection System for Industrial Internet of Things Based on Deep Learning'),
        ('Cooperative game theory-based approach for energy-aware job scheduling in cloud',
         'Cooperative game theoretic approach for job scheduling in cloud computing'),
        ('Harnessing Machine Learning for Arabic COVID-19 Omicron News Classification',
         'Machine Learning for Arabic Text Classification: A Comparative Study'),
        ('Blockchain Technology for Beginners', 'Blockchain Technology'),
        ('', ''), (None, 'WSCCT'), ('WSCCT', None), ('...', '...'), (': a tool', ': b tool for sand'),
    ]
    SAME = [
        ('WSCCT', 'WSCCT: a tool for WS-BPEL compositions conformance testing'),
        ('Enhancing IoT Security in 5G Networks',
         'Enhancing IoT Security in 5G Networks: Mitigating DDoS Attacks With Deep Learning'),
        ("Research Article Optimization of Students' Performance Prediction through an Iterative Model",
         "Optimization of Students' Performance Prediction through an Iterative Model"),
        ('Hybrid deep-learning model to detect botnet attacks over internet of things environments',
         'RETRACTED ARTICLE: Hybrid deep-learning model to detect botnet attacks over internet of things environments'),
        ('\uff37\uff33\uff23\uff23\uff34\uff1a a tool', 'wscct'),       # full-width letters and colon
    ]

    def test_pairs(self):
        for want, pairs in ((False, self.DIFFERENT), (True, self.SAME)):
            for a, b in pairs:
                with self.subTest(a=a, b=b):
                    self.assertIs(rh.titles_match(a, b), want)
                    self.assertIs(rh.titles_match(b, a), want)


class RefreshTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with closing(psycopg2.connect(DSN)) as conn:
            conn.autocommit = True
            conn.cursor().execute(MIGRATION.read_text(encoding='utf-8'))

    def setUp(self):
        self.conn = psycopg2.connect(DSN)
        self.conn.autocommit = True
        self.cur = self.conn.cursor()
        self.addCleanup(self.conn.close)
        self.clean()
        self.addCleanup(self.clean)
        self.cur.execute('INSERT INTO "Users" ("UserID", "FirstName", "LastName", "UserType", "Litrix_ID") '
                         "VALUES (%s, 'Sami', 'Harbiqui', 'Faculty', 'T-9907001')", (USER,))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.audits = Path(folder.name)
        self.works = {}
        self.count = 0
        self.search_results = []        # what the OpenAlex title search answers
        self.searched, self.serp_searched = [], []

    def clean(self):
        self.cur.execute('DELETE FROM "Authors" WHERE "UserID" = %s', (USER,))
        for table in ('CitationsHistory', 'Citations', 'ResearchPaper', 'CitationRefreshUndo'):
            self.cur.execute(f'DELETE FROM "{table}" WHERE "PaperID" BETWEEN %s AND %s', (P1, P1 + 50))
        self.cur.execute('DELETE FROM "Users" WHERE "UserID" = %s', (USER,))

    def paper(self, log, found, years=OLD_YEARS, source='ORCID', year=2019, title=None, has_doi=True):
        """A stored paper and what OpenAlex answers for its DOI."""
        pid = P1 + self.count
        self.count += 1
        doi = f'10.9999/invented.{pid}' if has_doi else None
        title = title or f'An invented paper with a long title {pid}'
        self.works[doi] = found and {'title': title, **found}
        self.cur.execute('INSERT INTO "ResearchPaper" ("PaperID", "Title", "DOI", "PubYear", "Source", "RawData_Log", '
                         '"CitationsByYear") VALUES (%s, %s, %s, %s, %s, %s, %s)',
                         (pid, title, doi, year, source,
                          None if log is None else Json(log), None if years is None else Json(years)))
        self.cur.execute('INSERT INTO "Authors" ("PaperID", "UserID", "AuthorOrder") VALUES (%s, %s, 1)', (pid, USER))
        return pid

    def stored(self, pid):
        self.cur.execute('SELECT "CitationsByYear", "RawData_Log" FROM "ResearchPaper" WHERE "PaperID" = %s', (pid,))
        return self.cur.fetchone()

    def everything(self):
        self.cur.execute('SELECT "PaperID", "ResearchPaper"::text FROM "ResearchPaper" '
                         'WHERE "PaperID" BETWEEN %s AND %s ORDER BY 1', (P1, P1 + 50))
        return self.cur.fetchall()

    def script(self, *args, scholar=None):
        """Run the script's own main(). `scholar`: {title: total, or a list of results} of the SerpAPI search."""
        def by_doi(client, doi):
            return self.works.get(doi)

        def search(client, url, params=None, retries=5):
            self.searched.append(params['search'])
            return {'results': self.search_results}

        def by_title(title, retries=5):
            self.serp_searched.append(title)
            found = (scholar or {}).get(title)
            return found if isinstance(found, list) else [] if found is None else [scholar_result(title, found)]

        def connect():
            opened.append(psycopg2.connect(DSN))
            return opened[-1]

        opened, out = [], io.StringIO()
        with mock.patch.object(sys, 'argv', ['refresh_hybrid.py', *args]), \
                mock.patch.object(rh, 'AUDIT_DIR', self.audits), mock.patch.object(rh, 'SERP_KEY', 'not-a-key'), \
                mock.patch.object(rh, 'db', connect), \
                mock.patch.object(rh.OpenAlexClient, 'lookup_by_doi', by_doi), \
                mock.patch.object(rh.OpenAlexClient, '_get', search), \
                mock.patch('httpx.Client.get', side_effect=AssertionError('network')), \
                mock.patch.object(rh, 'serp_scholar_search', by_title), mock.patch.object(rh.time, 'sleep'), \
                redirect_stdout(out):
            try:
                rh.main()
            finally:            # a crashed process loses its connections
                for conn in opened:
                    conn.close()
        return out.getvalue()

    def refresh(self, *args, mode='--apply', **kw):
        """(audit, output) of one run."""
        before = set(self.audits.glob('*.json'))
        extra = () if '--serp-budget' in args else ('--no-serp',)
        out = self.script(mode, '--all', '--user', str(USER), *extra, *args, **kw)
        self.audit_path, = set(self.audits.glob('*.json')) - before
        return json.loads(self.audit_path.read_text(encoding='utf-8')), out

    def rows(self, audit):
        return {r['paper_id']: r for r in audit['rows']}

    # -- never lower ------------------------------------------------------

    def test_a_lower_result_changes_nothing(self):
        scholar_log = {'cited_by': {'value': 50, 'link': 'x'}, 'cited_by_count': 7, 'authors': 'S Harbiqui'}
        self.paper(scholar_log, work(12, {'2024': 12}), source='Scholar')
        self.paper({'cited_by_count': 10}, work(9, {'2024': 9}))
        self.paper({'cited_by_count': 3}, work(0))
        before = self.everything()
        audit, _ = self.refresh('--write-citations-table')
        self.assertEqual(self.everything(), before)
        for row in audit['rows']:
            self.assertEqual((row['accepted'], row['result'], row['year_dict_source']),
                             ('no (lower than current)', 'lower', 'unchanged'))
        self.assertEqual((audit['written'], audit['undo']), (0, []))
        self.cur.execute('SELECT count(*) FROM "Citations" WHERE "PaperID" BETWEEN %s AND %s', (P1, P1 + 50))
        self.assertEqual(self.cur.fetchone()[0], 0)

    def test_the_total_is_cited_by_count_not_the_sum_of_the_years(self):
        # Stored 10, recent years add up to 8, the real total is 30.
        pid = self.paper({'cited_by': {'value': 10}, 'title': 'kept'}, work(30, {'2024': 5, '2025': 3}))
        self.refresh()
        self.assertEqual(self.stored(pid), ({'2024': 5, '2025': 3},
                                            {'cited_by': {'value': 30}, 'cited_by_count': 30, 'title': 'kept'}))

    def test_only_old_citations_keep_the_stored_years(self):
        pid = self.paper({'cited_by_count': 10}, work(11))
        self.refresh()
        self.assertEqual(self.stored(pid), (OLD_YEARS, {'cited_by_count': 11}))

    def test_an_answer_without_a_total_is_not_used(self):
        self.paper({'cited_by_count': 1}, {'counts_by_year': [{'year': 2025, 'cited_by_count': 90}]})
        before = self.everything()
        audit, _ = self.refresh()
        self.assertEqual((self.everything(), audit['totals']['not_found']), (before, 1))

    def test_compared_with_the_total_at_the_moment_of_writing(self):
        # Another job raises the paper after this run read it.
        pid = self.paper({'cited_by_count': 10}, work(12, {'2025': 12}))
        real = rh.select_papers

        def then_raised(*a, **k):
            found = real(*a, **k)
            self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = \'{"cited_by_count": 20}\' WHERE "PaperID" = %s', (pid,))
            return found

        with mock.patch.object(rh, 'select_papers', then_raised):
            audit, _ = self.refresh()
        self.assertEqual(self.stored(pid), (OLD_YEARS, {'cited_by_count': 20}))
        self.assertEqual((self.rows(audit)[pid]['old_total'], audit['totals']['kept_lower']), (20, 1))

    def test_scholar_results_follow_the_same_rule(self):
        log = {'cited_by': {'value': 10}, 'authors': 'S Harbiqui'}
        low = self.paper(log, None, source='Scholar')
        high = self.paper(log, None, source='Scholar')
        titles = {f'An invented paper with a long title {low}': 9, f'An invented paper with a long title {high}': 15}
        dry, _ = self.refresh('--serp-budget', '5', mode='--dry-run', scholar=titles)
        audit, _ = self.refresh('--serp-budget', '5', scholar=titles)
        self.assertEqual(self.stored(low), (OLD_YEARS, log))
        self.assertEqual(self.stored(high)[1], {**log, 'cited_by': {'value': 15}, 'cited_by_count': 15})
        self.assertEqual(self.rows(audit)[low]['accepted'], 'no (lower than current)')
        self.assertEqual(dry['totals'], audit['totals'])

    def press_the_button(self, **body):
        """Run the script with the arguments the button builds from this body."""
        import django
        django.setup()
        from django.db import connection, transaction
        from rest_framework.test import APIRequestFactory, force_authenticate
        from accounts import sync_views
        self.cur.execute('SELECT min("TenantID") FROM "Users"')
        user = mock.Mock(is_authenticated=True, tenant_id=self.cur.fetchone()[0], user_id=USER)
        user.has_litrix_perm.return_value = True
        request = APIRequestFactory().post('/', {'user_id': USER, **body}, format='json')
        force_authenticate(request, user)
        self.addCleanup(connection.close)
        with transaction.atomic(), mock.patch.object(sync_views.threading, 'Thread') as thread:
            self.assertEqual(sync_views.trigger_citation_refresh(request).status_code, 201)
            transaction.set_rollback(True)
        job_id, args = thread.call_args.kwargs['args']
        with mock.patch.object(sync_views, '_run_project_script') as run:
            thread.call_args.kwargs['target'](job_id, args)
        (_, path, args, _), = run.call_args.args[1]
        self.assertEqual(Path(path).resolve(), Path(rh.__file__).resolve())
        return self.script(*args)

    def test_the_refresh_citations_button(self):
        low = self.paper({'cited_by': {'value': 50}}, work(12, {'2024': 12}), source='Scholar')
        high = self.paper({'cited_by_count': 1}, work(4, {'2024': 4}))
        self.press_the_button(scope='all')
        self.assertEqual(self.stored(low), (OLD_YEARS, {'cited_by': {'value': 50}}))
        self.assertEqual(self.stored(high)[1], {'cited_by_count': 4})

    def test_the_button_pays_for_nothing_by_default(self):
        log = {'cited_by_count': 1, 'authors': 'S Harbiqui'}
        for source in ('Scholar', 'ORCID'):
            self.paper(log, None, years=None, source=source, has_doi=False)
            self.paper(log, None, years=None, source=source)
        before = self.everything()
        out = self.press_the_button()
        self.assertIn('Found 4 papers', out)
        self.assertEqual((self.searched, self.serp_searched, self.everything()), ([], [], before))
        self.assertNotIn('exhausted', out)
        self.assertNotIn('warn', out)
        self.assertIn('title search: OFF', out)
        self.press_the_button(openalex_search_budget=3)
        self.assertEqual(len(self.searched), 3)

    # -- the right paper --------------------------------------------------

    PAID = ('--openalex-search-budget', '9', '--serp-budget', '9')

    def test_a_doi_with_another_title_stops_there(self):
        log = {'cited_by_count': 2, 'authors': 'S Harbiqui'}
        other = 'Something else entirely about sand'
        pids, scholar = [], {}
        for source in ('Scholar', 'ORCID', 'Manual'):
            for total in (900, 0, None):
                pids.append(self.paper(log, work(total, title=other), source=source))
        untitled = self.paper(log, work(900, title=None), source='Scholar')
        for pid in (*pids, untitled):       # both searches would find the right paper
            title = f'An invented paper with a long title {pid}'
            self.search_results.append(found_work(title, 50))
            scholar[title] = 50
        before = self.everything()
        dry, dry_out = self.refresh(*self.PAID, mode='--dry-run', scholar=scholar)
        audit, out = self.refresh(*self.PAID, scholar=scholar)
        self.assertEqual((self.everything(), self.searched, self.serp_searched), (before, [], []))
        for pid in pids:
            row = self.rows(audit)[pid]
            self.assertEqual((row['status'], row['result'], row['accepted'], row['matched_title']),
                             ('doi_title_differs', 'not_found', 'no', other))
        self.assertEqual(self.rows(audit)[untitled]['status'], 'doi_title_differs')
        self.assertEqual((audit['totals']['not_found'], dry['totals'], dry['rows']), (10, audit['totals'], audit['rows']))
        for text in (out, dry_out):
            self.assertIn('DOI title differs     : 10', text)
            self.assertIn(f'paper {pids[0]}: An invented paper with a long title {pids[0]}\n', text)
            self.assertIn(f'found: {other}\n', text)
        # The button keeps the last 1500 characters only: the summary must fit.
        self.assertIn('DOI title differs     : 10', out[-1500:])

    def test_a_doi_with_the_same_title_is_used(self):
        pid = self.paper({'cited_by_count': 2}, work(9, {'2025': 9}, title='WSCCT: a tool for testing'), title='WSCCT')
        audit, out = self.refresh()
        self.assertEqual(self.stored(pid)[1], {'cited_by_count': 9})
        self.assertEqual(self.rows(audit)[pid]['matched_title'], 'WSCCT: a tool for testing')
        self.assertIn('DOI title differs     : 0', out)

    def test_latent_dirichlet_allocation(self):
        title = 'Latent dirichlet allocation'
        self.search_results = [found_work(title, 46256, ('David M. Blei', 'Andrew Y. Ng', 'Michael I. Jordan'), 2003)]
        scholar = {title: [scholar_result(title, 46256, 'DM Blei, AY Ng, MI Jordan - Journal of machine Learning '
                                                        'research, 2003 - jmlr.org')]}
        openalex, serp = ('--openalex-search-budget', '9'), ('--serp-budget', '9')
        for why, authors, year in (('no authors stored', None, 2003), ('other authors', 'S Harbiqui', 2003),
                                   ('another year', 'DM Blei, AY Ng, MI Jordan', 2019),
                                   ('the real one', 'DM Blei, AY Ng, MI Jordan', 2003)):
            for args in (openalex, serp, self.PAID):
                with self.subTest(why, args=args):
                    self.clean_papers()
                    pid = self.paper({'cited_by_count': 1, **({'authors': authors} if authors else {})}, None,
                                     source='Scholar', title=title, year=year, has_doi=False)
                    before = self.everything()
                    audit, _ = self.refresh(*args, scholar=scholar)
                    if why == 'the real one':
                        self.assertEqual(self.stored(pid)[1]['cited_by_count'], 46256)
                    else:
                        self.assertEqual((self.everything(), audit['totals']['not_found']), (before, 1))

    def test_the_title_search_has_the_same_rules_for_every_source(self):
        cases = [
            ('raised', {}),
            ('raised', {'year': 2020, 'authors': 'S Harbiqui, M Al-Ghanimi', 'found_authors': ('Sami Harbiqui', 'M. Al Ghanimi')}),
            ('raised', {'authors': 'S Harbiqui, L Li', 'found_authors': ('Sami Harbiqui', 'Lan Li')}),
            ('raised', {'authors': 'S M\u00fcller, ...', 'found_authors': ('Sara Muller',)}),
            ('not_found', {'authors': None}),
            ('not_found', {'authors': '...'}),
            ('not_found', {'found_authors': ('Omar Harbiquians',)}),                    # part of another word
            ('not_found', {'authors': 'S Harbiqui, L Li', 'found_authors': ('Sami Harbiqui', 'Lina Ali')}),
            ('not_found', {'authors': 'S Harbiqui, K Mali', 'found_authors': ('Sami Harbiqui', 'M Ali')}),
            ('not_found', {'authors': 'S Harbiqui, Z Omran', 'found_authors': ('Sami Harbiqui',)}),
            ('not_found', {'found_authors': ()}),
            ('not_found', {'year': None}),
            ('not_found', {'found_year': None}),
            ('not_found', {'year': 2021}),
            ('not_found', {'title': 'An invented paper about the long title'}),
            ('not_found', {'has_doi': True, 'doi': 'https://doi.org/10.9999/another'}),
            ('raised', {'has_doi': True, 'doi': None}),
        ]
        for source in ('Scholar', 'ORCID'):
            for want, case in cases:
                with self.subTest(source=source, **case):
                    case = dict(case)
                    found = {k: case.pop(f'found_{k}') for k in ('authors', 'year') if f'found_{k}' in case}
                    stored = {k: case.pop(k) for k in ('authors', 'year', 'has_doi') if k in case}
                    self.search_results = []
                    pid = self.paper({'cited_by_count': 1, 'authors': stored.pop('authors', 'S Harbiqui')}, None,
                                     source=source, **{'has_doi': False, **stored})
                    self.search_results = [found_work(**{'title': f'An invented paper with a long title {pid}',
                                                         'total': 30, **case, **found})]
                    audit, _ = self.refresh('--openalex-search-budget', '99')
                    self.assertEqual(self.rows(audit)[pid]['result'], want)
                    self.assertEqual(self.stored(pid)[1]['cited_by_count'], 30 if want == 'raised' else 1)
                    if want == 'raised':
                        self.assertEqual(self.rows(audit)[pid]['matched_title'], f'An invented paper with a long title {pid}')
                    self.clean_papers()

    def test_the_same_doi_written_in_another_way_is_not_another_doi(self):
        pid = self.paper({'cited_by_count': 1, 'authors': 'S Harbiqui'}, None)
        self.search_results = [found_work(f'An invented paper with a long title {pid}', 30,
                                          doi=f'HTTPS://DOI.ORG/10.9999/INVENTED.{pid}')]
        self.refresh('--openalex-search-budget', '9')
        self.assertEqual(self.stored(pid)[1]['cited_by_count'], 30)

    def clean_papers(self):
        self.cur.execute('DELETE FROM "Authors" WHERE "UserID" = %s', (USER,))
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" BETWEEN %s AND %s', (P1, P1 + 50))
        self.works, self.count = {}, 0

    def test_scholar_results_need_the_author_and_the_year(self):
        title = 'An invented paper with a long title 9907101'
        good = scholar_result(title, 30)
        cases = [
            ('OK', [good]),
            ('OK', [scholar_result(title, 30, 'S Someone\u2026 - Journal, 2018 - x.org', authors=[{'name': 'S Harbiqui'}])]),
            ('OK', [scholar_result(title, 30, 'S Harbiqui - 2020 - x.org')]),
            # the famous paper first, the right one below it with a less exact title
            ('OK', [scholar_result(title, 999, 'A Famous - Nature, 2003 - x.org'), scholar_result(title, 888, 'S Harbiqui - Nature, 2003 - x.org'),
                    scholar_result(title + ' b', 30)]),
            ('OK', [scholar_result(title, None), scholar_result(title + ' b', 30)]),
            ('AUTHOR_NOT_CONFIRMED', [scholar_result(title, 999, 'A Famous - Harbiqui Journal, 2019 - harbiqui.org')]),
            ('AUTHOR_NOT_CONFIRMED', [scholar_result(title, 999, 'O Harbiquians - Journal, 2019 - x.org')]),
            ('AUTHOR_NOT_CONFIRMED', [{'title': title, 'inline_links': {'cited_by': {'total': 999}}}]),
            ('YEAR_NOT_CONFIRMED', [scholar_result(title, 999, 'S Harbiqui - Journal, 2021 - x.org')]),
            ('YEAR_NOT_CONFIRMED', [scholar_result(title, 999, 'S Harbiqui - Journal - x.org')]),
            ('YEAR_NOT_CONFIRMED', [scholar_result(title, 999, 'S Harbiqui - arXiv preprint arXiv:2019.1234, 2024 - arxiv.org')]),
            ('LOW_CONFIDENCE_MATCH', [scholar_result('Sand', 999)]),
            ('NO_CITED_BY_FIELD', [scholar_result(title, None)]),
            ('NOT_FOUND_ON_SCHOLAR', []),
        ]
        for status, results in cases:
            with self.subTest(status=status, results=results):
                pid = self.paper({'cited_by_count': 1, 'authors': 'S Harbiqui'}, None, source='Scholar', has_doi=False)
                audit, _ = self.refresh('--serp-budget', '9', scholar={title: results})
                self.assertEqual(self.rows(audit)[pid]['status'], status)
                self.assertEqual(self.stored(pid)[1]['cited_by_count'], 30 if status == 'OK' else 1)
                self.clean_papers()

    def test_no_serpapi_credit_for_a_paper_that_cannot_be_confirmed(self):
        no_authors = self.paper({'cited_by_count': 1}, None, source='Scholar', has_doi=False)
        no_year = self.paper({'cited_by_count': 1, 'authors': 'S Harbiqui'}, None, source='Scholar', has_doi=False, year=None)
        last = self.paper({'cited_by_count': 1, 'authors': 'S Harbiqui'}, None, source='Scholar', has_doi=False)
        title = f'An invented paper with a long title {last}'
        audit, _ = self.refresh('--serp-budget', '1', scholar={title: 30})
        self.assertEqual(self.serp_searched, [title])
        self.assertEqual([self.rows(audit)[p]['status'] for p in (no_authors, no_year, last)],
                         ['NO_STORED_AUTHORS', 'NO_STORED_YEAR', 'OK'])

    def test_undo_after_the_searches(self):
        log = {'cited_by': {'value': 2}, 'authors': 'S Harbiqui'}
        by_title = self.paper(log, None, source='ORCID', has_doi=False)
        by_scholar = self.paper(log, None, source='Scholar', has_doi=False, years=None)
        before = self.everything()
        self.search_results = [found_work(f'An invented paper with a long title {by_title}', 30)]
        audit, _ = self.refresh(*self.PAID, scholar={f'An invented paper with a long title {by_scholar}': 40})
        self.assertEqual(audit['totals']['citations_after'], 70)
        self.script('--undo', str(self.audit_path))
        self.assertEqual(self.everything(), before)

    # -- summary ----------------------------------------------------------

    def one_of_each(self):
        self.paper({'cited_by_count': 10}, work(14, {'2025': 14}))      # raised
        self.paper({'cited_by_count': 5}, work(5, {'2025': 5}))         # same
        self.paper({'cited_by_count': 0}, work(0))                      # same, nothing to write
        self.paper({'cited_by_count': 40}, work(3, {'2025': 3}))        # lower
        self.paper({'cited_by_count': 6}, None)                         # not found

    def test_summary_and_dry_run_show_the_same_numbers(self):
        self.one_of_each()
        before = self.everything()
        dry, dry_out = self.refresh(mode='--dry-run')
        self.assertEqual(self.everything(), before)
        self.assertEqual((dry['written'], dry['undo'], list(self.audits.glob('*.jsonl'))), (0, [], []))
        audit, out = self.refresh()
        self.assertEqual(audit['totals'], {'raised': 1, 'same': 2, 'kept_lower': 1, 'not_found': 1, 'not_written': 0,
                                           'citations_before': 61, 'citations_after': 65})
        self.assertEqual(dry['totals'], audit['totals'])
        self.assertEqual([(r['accepted'], r['result']) for r in dry['rows']],
                         [(r['accepted'], r['result']) for r in audit['rows']])
        for line in ('Raised                : 1', 'Same                  : 2', 'Kept (result is lower): 1',
                     'Not found             : 1', 'Citations before      : 61', 'Citations after       : 65'):
            self.assertIn(line, out)
            self.assertIn(line, dry_out)
        self.cur.execute('SELECT sum(COALESCE(("RawData_Log"->>\'cited_by_count\')::int, 0)) FROM "ResearchPaper" '
                         'WHERE "PaperID" BETWEEN %s AND %s', (P1, P1 + 50))
        self.assertEqual(self.cur.fetchone()[0], 65)
        with open(self.audit_path.with_suffix('.csv'), encoding='utf-8-sig') as f:
            self.assertEqual(len(list(csv.DictReader(f))), 5)

    # -- audit and undo ---------------------------------------------------

    def every_shape(self):
        """Papers whose old values differ in what exists."""
        found = work(60, {'2025': 9})
        for log, years in (({'cited_by': {'value': 10, 'link': 'x'}, 'cited_by_count': 8, 'n': 1.50}, OLD_YEARS),
                           ({'cited_by': {'value': 10}}, None), ({'cited_by': {'link': 'x'}, 'a': 'b'}, {}),
                           ({'cited_by': None, 'cited_by_count': '7'}, OLD_YEARS), ({'cited_by_count': None}, None),
                           ({}, None), (None, None), ({'cited_by_count': 60}, OLD_YEARS)):
            self.paper(log, found, years=years)

    def test_the_audit_keeps_the_old_values(self):
        self.every_shape()
        audit, _ = self.refresh()
        old = {e['paper_id'] - P1: e['old'] for e in audit['undo']}
        self.assertEqual(old[0], {'CitationsByYear': OLD_YEARS, 'cited_by.value': 10, 'cited_by_count': 8})
        self.assertEqual(old[1], {'CitationsByYear': 'was missing', 'cited_by.value': 10, 'cited_by_count': 'was missing'})
        self.assertEqual(old[4], {'CitationsByYear': 'was missing', 'cited_by.value': 'was missing', 'cited_by_count': None})
        self.assertEqual(old[6]['RawData_Log'], 'was missing')
        self.assertEqual(len(old), 8)

    def test_undo_restores_every_shape_exactly(self):
        self.every_shape()
        before = self.everything()
        self.refresh()
        self.assertTrue(all(a != b for a, b in zip(self.everything(), before)))
        out = self.script('--undo', str(self.audit_path))
        self.assertEqual(self.everything(), before)
        self.assertIn('Restored : 8', out)

    def test_undo_skips_papers_changed_since(self):
        changed, gone, plain = (self.paper({'cited_by_count': 1}, work(5, {'2025': 5})) for _ in range(3))
        self.refresh()
        self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = \'{"cited_by_count": 6}\' WHERE "PaperID" = %s', (changed,))
        self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = %s', (gone,))
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = %s', (gone,))
        out = self.script('--undo', str(self.audit_path))
        self.assertEqual(self.stored(changed), ({'2025': 5}, {'cited_by_count': 6}))
        self.assertEqual(self.stored(plain), (OLD_YEARS, {'cited_by_count': 1}))
        self.assertIn('Restored : 1', out)
        self.assertIn(f'paper {changed}: the total is now 6, this run wrote 5', out)
        self.assertIn(f'paper {gone}: the paper no longer exists', out)
        self.assertIn('Restored : 0', self.script('--undo', str(self.audit_path)))      # a second undo does nothing

    def test_a_crash_in_the_middle_keeps_the_old_values(self):
        for n in (1, 2, 3):
            self.paper({'cited_by_count': n}, work(9, {'2025': 9}))
        before, real, calls = self.everything(), rh.write_paper, []

        def crash_on_the_third(*a):
            calls.append(a)
            if len(calls) == 3:
                raise RuntimeError('power cut')
            real(*a)

        with mock.patch.object(rh, 'write_paper', crash_on_the_third), self.assertRaises(RuntimeError):
            self.refresh()
        self.assertEqual(sum(a != b for a, b in zip(self.everything(), before)), 2)
        self.assertEqual(list(self.audits.glob('*.json')), [])
        partial, = self.audits.glob('*.partial.jsonl')
        with open(partial, 'a', encoding='utf-8') as f:
            f.write('{"paper_id": 99')         # a line cut off by the crash
        out = self.script('--undo', str(partial))
        self.assertEqual(self.everything(), before)
        self.assertIn('Restored : 2', out)

    def test_nothing_is_written_when_the_old_values_cannot_be_saved(self):
        self.paper({'cited_by_count': 1}, work(9, {'2025': 9}))
        before = self.everything()
        with mock.patch.object(rh.UndoLog, 'add', side_effect=OSError('disk full')), self.assertRaises(OSError):
            self.refresh()
        self.assertEqual(self.everything(), before)

    def test_a_lost_answer_after_the_commit_keeps_the_real_old_values(self):
        # The commit arrives, its answer does not: the retry reads the new values.
        self.paper({'cited_by_count': 1}, work(9, {'2025': 9}))
        before, lost = self.everything(), []

        class Conn(psycopg2.extensions.connection):
            def commit(self):
                super().commit()
                if not lost:
                    lost.append(1)
                    raise psycopg2.OperationalError('connection dropped')

        real = rh.UndoLog.add
        with mock.patch.object(rh.UndoLog, 'add', autospec=True, side_effect=real) as add, \
                mock.patch.object(psycopg2, 'connect', lambda dsn, _c=psycopg2.connect: _c(dsn, connection_factory=Conn)):
            audit, _ = self.refresh()
        self.assertEqual((add.call_count, audit['totals']['raised'], audit['undo'][0]['old']['cited_by_count']), (2, 1, 1))
        after = self.everything()
        self.script('--undo', str(self.audit_path))
        self.assertEqual(self.everything(), before)
        # The same from the database.
        self.cur.execute('UPDATE "ResearchPaper" SET "CitationsByYear" = \'{"2025": 9}\', "RawData_Log" = \'{"cited_by_count": 9}\' '
                         'WHERE "PaperID" = %s', (P1,))
        self.assertEqual(self.everything(), after)
        self.assertEqual([row[2:4] for row in self.undo_rows()], [(1, 9)])
        self.script('--undo-run', self.run_id())
        self.assertEqual(self.everything(), before)

    # -- undo from the database -------------------------------------------

    def undo_rows(self):
        self.cur.execute('SELECT "RunID", "PaperID", "OldTotal", "NewTotal", "Old", "UndoneAt" IS NOT NULL '
                         'FROM "CitationRefreshUndo" WHERE "PaperID" BETWEEN %s AND %s ORDER BY 1, 2', (P1, P1 + 50))
        return self.cur.fetchall()

    def run_id(self):
        run_id, = {row[0] for row in self.undo_rows()}
        return run_id

    def lose_the_files(self):
        for path in self.audits.iterdir():
            path.unlink()

    def test_undo_from_the_database_restores_every_shape_exactly(self):
        self.every_shape()
        before = self.everything()
        audit, _ = self.refresh()
        self.assertEqual(self.audit_path.name, f'refresh_hybrid_{self.run_id()}.json')
        self.assertEqual([row[1:] for row in self.undo_rows()],
                         [(e['paper_id'], e['old_total'], e['new_total'], e['old'], False) for e in audit['undo']])
        self.lose_the_files()
        self.assertTrue(all(a != b for a, b in zip(self.everything(), before)))
        out = self.script('--undo-run', self.run_id())
        self.assertEqual(self.everything(), before)
        self.assertIn('Restored : 8', out)
        self.assertIn('Skipped  : 0', out)
        self.assertTrue(all(row[5] for row in self.undo_rows()))

    def test_both_ways_to_undo_say_the_same(self):
        changed, gone, _ = (self.paper({'cited_by_count': 1}, work(5, {'2025': 5})) for _ in range(3))
        self.refresh('--write-citations-table')
        self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = \'{"cited_by_count": 6}\' WHERE "PaperID" = %s', (changed,))
        self.cur.execute('DELETE FROM "Citations" WHERE "PaperID" = %s', (gone,))
        self.cur.execute('DELETE FROM "CitationsHistory" WHERE "PaperID" = %s', (gone,))
        self.cur.execute('DELETE FROM "Authors" WHERE "PaperID" = %s', (gone,))
        self.cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = %s', (gone,))
        after_the_run = self.everything()
        by_run = self.script('--undo-run', self.run_id())
        by_run_rows = self.everything()
        self.assertNotEqual(by_run_rows, after_the_run)
        self.assertEqual([row[5] for row in self.undo_rows()], [False, False, True])
        # Put the run's values back, then the same undo from the file.
        self.cur.execute('UPDATE "ResearchPaper" SET "CitationsByYear" = \'{"2025": 5}\', "RawData_Log" = \'{"cited_by_count": 5}\' '
                         'WHERE "PaperID" = %s', (gone + 1,))
        self.assertEqual(self.everything(), after_the_run)
        by_file = self.script('--undo', str(self.audit_path))
        self.assertEqual(self.everything(), by_run_rows)
        self.assertEqual(by_run.splitlines()[2:], by_file.splitlines()[2:])
        for line in ('Restored : 1', 'Skipped  : 2', f'paper {changed}: the total is now 6, this run wrote 5',
                     f'paper {gone}: the paper no longer exists', '"CitationsHistory"'):
            self.assertIn(line, by_run)

    def test_a_second_undo_run_restores_nothing(self):
        # The same total before and after: only UndoneAt tells that it was undone.
        pid = self.paper({'cited_by_count': 5}, work(5, {'2025': 5}))
        self.refresh()
        self.assertNotIn('CitationsHistory', self.script('--undo-run', self.run_id()))
        self.cur.execute('UPDATE "ResearchPaper" SET "CitationsByYear" = \'{"2026": 5}\' WHERE "PaperID" = %s', (pid,))
        before = self.everything(), self.undo_rows()
        out = self.script('--undo-run', self.run_id())
        self.assertEqual((self.everything(), self.undo_rows()), before)
        self.assertIn('Restored : 0', out)
        self.assertIn(f'paper {pid}: already undone', out)

    def test_undo_run_is_all_or_nothing(self):
        for _ in range(2):
            self.paper({'cited_by_count': 1}, work(5, {'2025': 5}))
        self.refresh()
        before, real, calls = (self.everything(), self.undo_rows()), rh.restore_paper, []

        def crash_on_the_second(*a):
            calls.append(a)
            if len(calls) == 2:
                raise RuntimeError('power cut')
            real(*a)

        with mock.patch.object(rh, 'restore_paper', crash_on_the_second), self.assertRaises(RuntimeError):
            self.script('--undo-run', self.run_id())
        self.assertEqual((self.everything(), self.undo_rows()), before)

    def test_a_crash_in_the_middle_can_be_undone_from_the_database(self):
        for n in (1, 2, 3):
            self.paper({'cited_by_count': n}, work(9, {'2025': 9}))
        before, real, calls = self.everything(), rh.write_paper, []

        def crash_on_the_third(*a):
            calls.append(a)
            if len(calls) == 3:
                raise RuntimeError('power cut')
            real(*a)

        with mock.patch.object(rh, 'write_paper', crash_on_the_third), self.assertRaises(RuntimeError):
            self.refresh()
        self.lose_the_files()
        self.assertEqual(sum(a != b for a, b in zip(self.everything(), before)), 2)
        self.assertEqual([row[1] for row in self.undo_rows()], [P1, P1 + 1])    # together or not at all
        self.assertIn('Restored : 2', self.script('--undo-run', self.run_id()))
        self.assertEqual(self.everything(), before)

    def test_nothing_is_written_when_the_undo_row_cannot_be(self):
        self.paper({'cited_by_count': 1}, work(9, {'2025': 9}))
        before = self.everything()
        self.cur.execute('ALTER TABLE "CitationRefreshUndo" ADD CONSTRAINT test_refuses CHECK ("PaperID" <> %s) NOT VALID', (P1,))
        try:
            with self.assertRaises(psycopg2.errors.CheckViolation):
                self.refresh()
        finally:
            self.cur.execute('ALTER TABLE "CitationRefreshUndo" DROP CONSTRAINT test_refuses')
        self.assertEqual((self.everything(), self.undo_rows()), (before, []))

    def test_only_written_papers_have_an_undo_row(self):
        self.one_of_each()
        self.refresh(mode='--dry-run')
        self.assertEqual(self.undo_rows(), [])
        self.refresh()
        self.assertEqual([row[1:4] for row in self.undo_rows()], [(P1, 10, 14), (P1 + 1, 5, 5)])

    def test_without_the_table(self):
        self.paper({'cited_by_count': 1, 'authors': 'S Harbiqui'}, None, source='Scholar')
        before, asked = self.everything(), []
        self.cur.execute('ALTER TABLE "CitationRefreshUndo" RENAME TO "CitationRefreshUndo_away"')
        try:
            self.assertEqual(self.refresh(mode='--dry-run')[0]['totals']['not_found'], 1)
            real = self.works
            self.works = mock.Mock(get=lambda doi: asked.append(doi))
            for args in (('--apply', '--all', '--user', str(USER), *self.PAID), ('--undo-run', 'x'), ('--list-runs',)):
                with self.subTest(args), self.assertRaises(SystemExit) as stop:
                    self.script(*args)
                self.assertIn('ERROR: ', str(stop.exception))
                self.assertIn('backend/migrations/20270101_citation_refresh_undo.sql', str(stop.exception))
            self.works = real
        finally:
            self.cur.execute('ALTER TABLE "CitationRefreshUndo_away" RENAME TO "CitationRefreshUndo"')
        self.assertEqual((self.everything(), asked, self.searched, self.serp_searched), (before, [], [], []))
        self.assertEqual(list(self.audits.glob('*.jsonl')), [])

    def test_an_unknown_run_stops(self):
        with self.assertRaises(SystemExit) as stop:
            self.script('--undo-run', '20200101_000000_000000')
        self.assertIn('ERROR: no run 20200101_000000_000000', str(stop.exception))

    def test_list_runs(self):
        for _ in range(2):
            self.paper({'cited_by_count': 1}, work(5, {'2025': 5}))
        self.refresh()
        first = self.run_id()
        self.script('--undo-run', first)
        self.cur.execute('UPDATE "CitationRefreshUndo" SET "CreatedAt" = \'2026-03-04 05:06+00\' WHERE "RunID" = %s', (first,))
        self.refresh()
        second, = {row[0] for row in self.undo_rows()} - {first}
        before = self.undo_rows()
        lines = [line.split() for line in self.script('--list-runs').splitlines()]
        ours = [line for line in lines if line and line[0] in (first, second)]
        self.assertEqual([(line[0], *line[-2:]) for line in ours], [(second, '2', '0'), (first, '2', '2')])
        self.assertEqual(ours[1][1:4], ['2026-03-04', '05:06', 'UTC'])
        self.assertEqual(self.undo_rows(), before)

    def test_the_run_id_is_in_what_the_button_keeps(self):
        for n in range(20):
            self.paper({'cited_by_count': 1}, work(5, title=f'Something else entirely about sand {n}'))
        self.paper({'cited_by_count': 1}, work(5))
        _, out = self.refresh('--write-citations-table')
        self.assertIn(f'--undo-run {self.run_id()}', out[-1500:])
        self.assertIn('DOI title differs     : 20', out[-1500:])

    def test_the_migration_twice_and_its_rollback(self):
        """In a schema of its own, so that the real table stays."""
        def sql(suffix=''):
            self.cur.execute(MIGRATION.with_name(MIGRATION.stem + suffix + '.sql').read_text(encoding='utf-8'))

        self.cur.execute('CREATE SCHEMA citation_undo_test')
        try:
            self.cur.execute('SET search_path = citation_undo_test')
            sql()
            self.cur.execute('INSERT INTO "CitationRefreshUndo" VALUES (\'r\', 1, 2, 3, \'{}\')')
            sql()
            sql('_verify')
            columns, constraints, runs, papers = self.cur.fetchone()
            self.assertEqual(columns, 'RunID character varying(64) not null, PaperID integer not null, OldTotal integer not null, '
                                      'NewTotal integer not null, Old jsonb not null, CreatedAt timestamp with time zone not null, '
                                      'UndoneAt timestamp with time zone')
            self.assertEqual((constraints, runs, papers), ('PRIMARY KEY ("RunID", "PaperID")', 1, 1))
            sql('_rollback')
            sql('_rollback')
            self.cur.execute('SELECT to_regclass(\'"CitationRefreshUndo"\')')
            self.assertIsNone(self.cur.fetchone()[0])
        finally:
            self.cur.execute('RESET search_path')
            self.cur.execute('DROP SCHEMA citation_undo_test CASCADE')

    def test_undo_refuses_an_old_audit(self):
        path = self.audits / 'old.json'
        path.write_text('{"args": {}, "rows": []}', encoding='utf-8')
        with self.assertRaises(SystemExit) as stop:
            self.script('--undo', str(path))
        self.assertIn('no old values', str(stop.exception))


if __name__ == '__main__':
    unittest.main()
