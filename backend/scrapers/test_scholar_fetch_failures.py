"""A Scholar profile that could not be read is never "up to date" and never a
successful sync.

    cd backend
    python scrapers/test_scholar_fetch_failures.py

Only on ::1:5433/litrix_mt_test, rolled back after every test. SerpAPI is a dict:
GoogleSearch and requests.get are replaced, so nothing reaches the network.
"""
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import test_author_linking as base  # noqa: E402  (pins the test database, disables .env)

import requests  # noqa: E402
import serpapi_client  # noqa: E402
from accounts import sync_views  # noqa: E402

scholar, new_papers = base.scholar, base.scholar_new_papers
KEY = 'secret-key-1234567890'
NO_SEARCHES = {'error': 'Your account has run out of searches.'}
NOTHING = {'error': "Google hasn't returned any results for this query."}
DOWN = requests.ConnectionError(f'Max retries exceeded with url: /search?api_key={KEY}')


def article(n, year=2026):
    return {'title': f'A Scholar article that is long enough {n}', 'authors': 'S Harbi', 'year': str(year),
            'cites_id': f'c{n}', 'cited_by': {'value': 1}}


def page(*articles, graph=None):
    return {'author': {'name': 'x'}, 'articles': list(articles), 'cited_by': {'graph': graph or []}}


class FakeSerp:
    """`answers`: {(author_id, start): answer or exception}."""

    def __init__(self, answers, left=50):
        self.answers, self.left, self.calls = answers, left, []

    def search(self, params, timeout=None):
        self.timeout = timeout
        assert params['api_key'] == KEY
        key = (params['author_id'], params['start'])
        self.calls.append(key)

        def get_dict():
            answer = self.answers[key]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return SimpleNamespace(get_dict=get_dict)

    def account(self, url, params=None, timeout=None):
        assert url == 'https://serpapi.com/account.json' and params == {'api_key': KEY}
        if isinstance(self.left, Exception):
            raise self.left
        return MagicMock(json=lambda: {'api_key': KEY, 'account_email': 'x@example.com',
                                       'total_searches_left': self.left})


class FetchTest(base.DbTest):
    def setUp(self):
        super().setUp()
        for target, name, value in ((scholar._serp_client, 'api_key', KEY), (scholar, 'SERP_KEY', KEY),
                                    (scholar, 'time', SimpleNamespace(sleep=lambda s: None)),
                                    (new_papers, 'time', SimpleNamespace(sleep=lambda s: None)),
                                    (scholar._oa_client, 'search_by_title', lambda *a, **k: None)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL')

    def member(self, scholar_id, papers=1):
        uid = self.user('Sami Harbi')
        self.cur.execute('UPDATE "Users" SET "Scholar_ID" = %s WHERE "UserID" = %s', [scholar_id, uid])
        for _ in range(papers):
            paper = self.paper()
            self.cur.execute('UPDATE "ResearchPaper" SET "PubYear" = 2020 WHERE "PaperID" = %s', [paper])
            self.author(paper, uid)
        return uid

    def run_main(self, module, argv, answers, left=50):
        """(exit code, stdout, stderr); the key is in neither."""
        self.serp = FakeSerp(answers, left)
        shared, out, err, code = base.SharedConnection(), io.StringIO(), io.StringIO(), 0
        with patch.object(serpapi_client, 'GoogleSearch', self.serp.search), \
                patch.object(serpapi_client.requests, 'get', self.serp.account), \
                patch.object(module, 'db', lambda: shared), patch.object(sys, 'argv', ['x', *map(str, argv)]), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                module.main()
            except SystemExit as e:
                code = e.code or 0
        for text in (out.getvalue(), err.getvalue()):
            self.assertNotIn(KEY, text)
            self.assertNotIn('Traceback', text)
        self.assertEqual(self.one('SELECT COUNT(*) FROM "ImportRun" t WHERE t::text LIKE %s', f'%{KEY}%'), 0)
        return code, out.getvalue(), err.getvalue()

    def last_run(self):
        return self.one('SELECT "Status", COALESCE("ErrorSummary", \'\') FROM "ImportRun" ORDER BY "ImportRunID" DESC LIMIT 1')

    def stored(self, n):
        return self.one('SELECT COUNT(*) FROM "ResearchPaper" WHERE "Title" = %s', article(n)['title'])


class PageTests(FetchTest):
    def ask(self, answer):
        with patch.object(serpapi_client, 'GoogleSearch', FakeSerp({('s', 0): answer}).search):
            return scholar.serp_page('s', 0)

    def test_three_results(self):
        self.assertEqual(len(self.ask(page(article(1)))[0]), 1)
        for empty in (page(), {'author': {'name': 'x'}}, NOTHING):
            self.assertEqual(self.ask(empty)[0], [])
        for bad in (NO_SEARCHES, {'error': 'Something else'}, DOWN, {}):
            with self.assertRaises(scholar.ScholarFetchError) as e:
                self.ask(bad)
            self.assertNotIn(KEY, str(e.exception))
            self.assertIsNone(e.exception.__context__)

    def test_which_reasons_stop_everyone(self):
        for message, everyone in (
                ('Your account has run out of searches.', True), ('Your searches for the month are exhausted.', True),
                ('Invalid API key. Your API key should be here: https://serpapi.com/manage-api-key', True),
                ('Missing API key.', True), ('Your account has been disabled.', True),
                ('You are exceeding the hourly throughput limit.', True),
                ('Unsupported `start` parameter.', False), ('We could not get results. Please try again later.', False)):
            with self.subTest(message=message), self.assertRaises(scholar.ScholarFetchError) as e:
                self.ask({'error': message})
            self.assertEqual(e.exception.for_everyone, everyone, message)

    def test_the_timeout_reaches_requests_in_seconds(self):
        serp = FakeSerp({('s', 0): page()})
        with patch.object(serpapi_client, 'GoogleSearch', serp.search):
            scholar.serp_page('s', 0)
        self.assertEqual(serp.timeout, 60)


class NewPapersTests(FetchTest):
    def test_no_searches_during_the_run_stops_it(self):
        a, b, c = (self.member(s) for s in 'abc')
        code, out, err = self.run_main(new_papers, ['--apply'], {('a', 0): page(article(1)), ('b', 0): NO_SEARCHES})
        self.assertEqual((code, self.serp.calls), (3, [('a', 0), ('b', 0)]))
        self.assertNotIn('up to date', out)
        for text in ('SerpAPI searches left: 50', f'(UID {b}) — Scholar profile not read: SerpAPI: Your account has run out',
                     'Researchers not processed: 2', f'To continue: --after {a}'):
            self.assertIn(text, out)
        self.assertRegex(err, r'^ERROR: The run stopped: SerpAPI: Your account has run out of searches')
        status, summary = self.last_run()
        self.assertEqual((status, self.stored(1)), ('PARTIALLY_COMPLETED', 1))
        self.assertIn('2 not processed', summary)

        code, out, _ = self.run_main(new_papers, ['--apply', '--after', a], {('b', 0): page(article(2)), ('c', 0): page()})
        self.assertEqual((code, self.serp.calls, self.stored(2)), (0, [('b', 0), ('c', 0)], 1))
        self.assertIn('[empty] ', out)
        self.assertNotIn('up to date', out)
        self.assertEqual(self.last_run(), ('COMPLETED', ''))

    def test_zero_searches_before_the_first_paid_call(self):
        self.member('a')
        for mode in ('--dry-run', '--apply'):
            code, out, _ = self.run_main(new_papers, [mode, '--after', 7], {}, left=0)
            self.assertEqual((code, self.serp.calls), (3, []))
            self.assertIn('SerpAPI searches left: 0', out)
            self.assertIn('--after 7', out)
        self.assertEqual(self.last_run()[0], 'FAILED')

    def test_a_failed_account_check_only_warns(self):
        self.member('a')
        code, out, _ = self.run_main(new_papers, ['--apply'], {('a', 0): page(article(1, 2018))}, left=DOWN)
        self.assertEqual(code, 0)
        self.assertIn('[warning] Could not read the remaining SerpAPI searches (ConnectionError)', out)
        self.assertIn('up to date', out)

    def test_one_unreadable_profile_does_not_stop_the_others(self):
        a, b = self.member('a'), self.member('b')
        code, out, err = self.run_main(new_papers, ['--apply'], {('a', 0): DOWN, ('b', 0): page(article(1))})
        self.assertEqual((code, self.stored(1), len(self.serp.calls)), (3, 1, 6))      # 5 attempts, then b
        self.assertRegex(out, rf'\[error\] .*UID {a}\) — Scholar profile not read: SerpAPI did not answer after 5')
        self.assertRegex(out, r'Profiles not read    : 1')
        self.assertIn(f'UserIDs to run again : {a}', out)
        self.assertIn('Some Scholar profiles were not read', err)
        status, summary = self.last_run()
        self.assertEqual(status, 'PARTIALLY_COMPLETED')
        self.assertIn(f'UID {a}: not read', summary)

    def test_a_later_page_fails(self):
        for answer, stops in (({'error': 'Please try again later.'}, False), (NO_SEARCHES, True)):
            with self.subTest(stops=stops):
                self.cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL')
                a, b = self.member('a'), self.member('b')
                offset = 1000 if stops else 0
                first = page(*(article(offset + n) for n in range(100)))
                code, out, _ = self.run_main(new_papers, ['--apply'], {
                    ('a', 0): first, ('a', 100): answer, ('b', 0): page(article(500))})
                self.assertEqual((code, self.stored(offset), self.stored(offset + 99)), (3, 1, 1))
                self.assertIn('INCOMPLETE, a later page failed', out)
                self.assertRegex(out, r'Profiles incomplete  : 1')
                self.assertEqual(('b', 0) in self.serp.calls, not stops)
                self.assertEqual(f'--after {a}' in out, stops)
                self.assertIn(f'UID {a}: incomplete', self.last_run()[1])

    def test_the_end_of_the_list_is_not_a_failure(self):
        self.member('a')
        code, out, _ = self.run_main(new_papers, ['--dry-run'], {
            ('a', 0): page(*(article(n) for n in range(100))), ('a', 100): NOTHING})
        self.assertEqual(code, 0)
        self.assertNotIn('[error]', out)

    def newest(self, uid, year):
        self.cur.execute('UPDATE "ResearchPaper" SET "PubYear" = %s WHERE "PaperID" IN '
                         '(SELECT "PaperID" FROM "Authors" WHERE "UserID" = %s)', [year, uid])

    def test_the_walk_stops_one_year_before_the_newest_stored_paper(self):
        this_year = date.today().year
        for name, newest, taken, too_old in (('next year', this_year + 1, this_year - 1, this_year - 2),
                                             ('this year', this_year, this_year - 1, this_year - 2),
                                             ('earlier', 2020, 2019, 2018)):
            with self.subTest(name):
                self.cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL')
                self.newest(self.member('a'), newest)
                n = newest * 10
                code, out, _ = self.run_main(new_papers, ['--apply'], {('a', 0): page(
                    article(n, taken), article(n + 1, too_old), article(n + 2, this_year))})
                # The last one is behind the article that stops the walk.
                self.assertEqual((code, self.stored(n), self.stored(n + 1), self.stored(n + 2)), (0, 1, 0, 0))

    def test_stored_2027_a_late_2026_article_is_taken(self):
        self.newest(self.member('a'), 2027)
        self.run_main(new_papers, ['--apply'], {('a', 0): page(article(1, 2026), article(2, 2024))})
        self.assertEqual((self.stored(1), self.stored(2)), (1, 0))

    def test_budget_says_where_to_continue(self):
        a, _ = self.member('a'), self.member('b')
        code, out, _ = self.run_main(new_papers, ['--dry-run', '--budget', 1], {('a', 0): page()})
        self.assertEqual(code, 0)
        self.assertIn(f'--after {a}', out)


class FullSyncTests(FetchTest):
    def sync(self, answers, left=50):
        uid = self.member('a', papers=0)
        self.cur.execute('INSERT INTO "Researcher" ("UserID", "CitationsByYear") VALUES (%s, %s) ON CONFLICT ("UserID") '
                         'DO UPDATE SET "CitationsByYear" = EXCLUDED."CitationsByYear"', [uid, json.dumps({'2025': 9})])
        runs = self.one('SELECT COUNT(*) FROM "ImportRun"')
        code, out, err = self.run_main(scholar, ['a', uid], answers, left)
        synced, graph = self.one('SELECT "LastSyncedAt", "CitationsByYear" FROM "Researcher" WHERE "UserID" = %s', uid)
        graph = json.loads(graph) if isinstance(graph, str) else graph
        return code, out, err, synced, graph, self.one('SELECT COUNT(*) FROM "ImportRun"') - runs

    def test_failed_or_partial_fetch_changes_nothing(self):
        full = page(*(article(n) for n in range(100)), graph=[{'year': 2026, 'citations': 1}])
        for answers, left in (({('a', 0): NO_SEARCHES}, 50), ({('a', 0): DOWN}, 50), ({}, 0),
                              ({('a', 0): full, ('a', 100): NO_SEARCHES}, 50)):
            with self.subTest(answers=list(answers), left=left):
                self.cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL')
                code, _, err, synced, graph, runs = self.sync(answers, left)
                self.assertEqual((code, synced, graph, runs, self.stored(0)), (1, None, {'2025': 9}, 0, 0))
                self.assertRegex(err, r'^ERROR: Google Scholar could not be read, so nothing was changed\. ')

    def test_empty_profile_has_its_own_message(self):
        code, _, err, synced, _, _ = self.sync({('a', 0): NOTHING})
        self.assertEqual((code, synced, len(self.serp.calls)), (1, None, 3))    # one call for each sort order
        self.assertIn('has no articles', err)

    def test_a_missing_graph_keeps_the_stored_one(self):
        code, _, _, synced, graph, runs = self.sync({('a', 0): page(article(1))})
        self.assertEqual((code, graph, runs, self.stored(1)), (0, {'2025': 9}, 1, 1))
        self.assertIsNotNone(synced)


class WebsiteTests(unittest.TestCase):
    """What the job stores for the Sync page."""

    def job(self, call, *results):
        cur = MagicMock()
        cur.__enter__.return_value = cur
        with patch.object(sync_views, 'connection', MagicMock(cursor=lambda: cur)), \
                patch.object(sync_views, '_maybe_verify_after_scrape', return_value={}), \
                patch.object(sync_views.subprocess, 'run', side_effect=[
                    SimpleNamespace(returncode=c, stdout='', stderr=e) for c, e in results]) as run:
            call()
        final = [c.args[1] for c in cur.execute.call_args_list if '"ErrorMessage"' in c.args[0]][-1]
        return final[0], final[1], run.call_count

    def test_full_sync_shows_the_message(self):
        sync = lambda: sync_views._run_scraper(1, 'scholar', ['a', '1'])  # noqa: E731
        self.assertEqual(self.job(sync, (1, 'some warning\nERROR: Google Scholar could not be read.\n')),
                         ('failed', 'Google Scholar could not be read.', 1))
        self.assertEqual(self.job(sync, (1, '')), ('failed', 'The script stopped with exit code 1.', 1))
        self.assertEqual(self.job(sync, (0, 'noise'))[:2], ('completed', None))

    SCHOLAR, ALBAHA_1, MEMBERS, UNIVERSITY, ALBAHA_2 = STEPS = (
        'scrape-new-papers', 'affiliation-verify', 'scrape-new-papers-openalex',
        'scrape-new-papers-openalex-institution', 'affiliation-verify-openalex')
    UNREAD = ' Google Scholar was not read completely. The next steps search OpenAlex and do not need it.'

    def new_papers_job(self, user_id=None, **results):
        """(status, message, [(script, arguments, timeout)]). results: what a step
        does when it does not succeed: (exit code, stderr) or an exception."""
        cur, ran = MagicMock(), []
        cur.__enter__.return_value = cur
        steps = [s for s in self.STEPS if not (user_id and s == self.UNIVERSITY)]
        bad = {getattr(self, name): result for name, result in results.items()}

        def run(cmd, timeout=None, **kw):
            ran.append((os.path.basename(cmd[1]), cmd[2:], timeout))
            result = bad.get(steps[len(ran) - 1], (0, ''))
            if isinstance(result, Exception):
                raise result
            return SimpleNamespace(returncode=result[0], stdout='', stderr=result[1])
        with patch.object(sync_views, 'connection', MagicMock(cursor=lambda: cur)), \
                patch.object(sync_views.subprocess, 'run', side_effect=run):
            sync_views._run_new_papers_scrape(1, ['--apply', '--budget', '9'], user_id)
        final = [c.args[1] for c in cur.execute.call_args_list if '"ErrorMessage"' in c.args[0]][-1]
        return final[0], final[1], ran

    def test_the_steps_in_their_order(self):
        script, flag = 'openalex_new_papers.py', '--include-scholar-members'
        status, message, ran = self.new_papers_job()
        self.assertEqual((status, message, len(ran)), ('completed', None, 5))
        self.assertEqual(ran[0], ('scholar_new_papers.py', ['--apply', '--budget', '9'], 3600))
        self.assertEqual(ran[1][1:], (['--apply', '--source', 'Scholar'], 1800))
        self.assertEqual(ran[2:4], [(script, ['--apply', flag], 3600), (script, ['--apply', '--institution'], 1800)])
        self.assertEqual(ran[4][1:], (['--apply', '--source', 'OpenAlex'], 1800))

    def test_one_researcher_skips_the_university_step(self):
        status, message, ran = self.new_papers_job(user_id=106)
        self.assertEqual((status, message, len(ran)), ('completed', None, 4))
        self.assertEqual(ran[2][1], ['--apply', '--include-scholar-members', '--user', '106'])
        self.assertFalse([1 for _, args, _ in ran if '--institution' in args])
        self.assertEqual(ran[3][1], ['--apply', '--source', 'OpenAlex'])

    def test_no_searches_left_still_runs_the_openalex_steps(self):
        reason = 'The run stopped: No SerpAPI searches are left on the account. Not read: 0.'
        status, message, ran = self.new_papers_job(SCHOLAR=(3, f'ERROR: {reason}'))
        self.assertEqual((status, message, len(ran)), ('failed', f'[scrape-new-papers] {reason}{self.UNREAD}', 5))

    def test_a_failed_university_step_does_not_stop_the_affiliation_check(self):
        label = f'[{self.UNIVERSITY}]'
        for result, text in (((3, 'ERROR: Not all works.'), 'Not all works.'), ((1, 'boom'), 'boom'),
                             (subprocess.TimeoutExpired('x', 1800), 'Timeout (30min)'), (OSError('no python'), 'no python')):
            with self.subTest(text):
                status, message, ran = self.new_papers_job(UNIVERSITY=result)
                self.assertEqual((status, message, len(ran)), ('failed', f'{label} {text}', 5))
                self.assertEqual(ran[4][1], ['--apply', '--source', 'OpenAlex'])

    def test_other_failures_still_stop_the_job(self):
        for step, result, count in (('SCHOLAR', (1, 'boom'), 1), ('ALBAHA_1', (3, 'x'), 2), ('MEMBERS', (3, 'x'), 3),
                                    ('MEMBERS', subprocess.TimeoutExpired('x', 3600), 3)):
            with self.subTest(step=step, result=result):
                status, message, ran = self.new_papers_job(**{step: result})
                self.assertEqual((status, len(ran)), ('failed', count))
                self.assertNotIn(self.UNREAD, message)


if __name__ == '__main__':
    unittest.main()
