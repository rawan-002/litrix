"""citations/refresh_hybrid.py: a citation count is never lowered, and every
write can be undone.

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
from contextlib import redirect_stdout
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

USER, P1 = 9907001, 9907101
OLD_YEARS = {'2020': 4, '2021': 6}


def work(total, years=None):
    return {'cited_by_count': total,
            'counts_by_year': [{'year': int(y), 'cited_by_count': n} for y, n in (years or {}).items()]}


class RefreshTest(unittest.TestCase):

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

    def clean(self):
        self.cur.execute('DELETE FROM "Authors" WHERE "UserID" = %s', (USER,))
        for table in ('CitationsHistory', 'Citations', 'ResearchPaper'):
            self.cur.execute(f'DELETE FROM "{table}" WHERE "PaperID" BETWEEN %s AND %s', (P1, P1 + 50))
        self.cur.execute('DELETE FROM "Users" WHERE "UserID" = %s', (USER,))

    def paper(self, log, found, years=OLD_YEARS, source='ORCID', year=2019):
        """A stored paper and what OpenAlex answers for its DOI."""
        pid = P1 + len(self.works)
        doi = f'10.9999/invented.{pid}'
        self.works[doi] = found
        self.cur.execute('INSERT INTO "ResearchPaper" ("PaperID", "Title", "DOI", "PubYear", "Source", "RawData_Log", '
                         '"CitationsByYear") VALUES (%s, %s, %s, %s, %s, %s, %s)',
                         (pid, f'An invented paper with a long title {pid}', doi, year, source,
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
        """Run the script's own main(). `scholar`: {title: total} of the SerpAPI search."""
        def by_doi(client, doi):
            return self.works.get(doi)

        def by_title(title, retries=5):
            total = (scholar or {}).get(title)
            return [] if total is None else [{'title': title, 'inline_links': {'cited_by': {'total': total}}}]

        def connect():
            opened.append(psycopg2.connect(DSN))
            return opened[-1]

        opened, out = [], io.StringIO()
        with mock.patch.object(sys, 'argv', ['refresh_hybrid.py', *args]), \
                mock.patch.object(rh, 'AUDIT_DIR', self.audits), mock.patch.object(rh, 'SERP_KEY', 'not-a-key'), \
                mock.patch.object(rh, 'db', connect), \
                mock.patch.object(rh.OpenAlexClient, 'lookup_by_doi', by_doi), \
                mock.patch.object(rh.OpenAlexClient, '_get', return_value=None), \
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
        low = self.paper({'cited_by': {'value': 10}}, None, source='Scholar')
        high = self.paper({'cited_by': {'value': 10}}, None, source='Scholar')
        titles = {f'An invented paper with a long title {low}': 9, f'An invented paper with a long title {high}': 15}
        dry, _ = self.refresh('--serp-budget', '5', mode='--dry-run', scholar=titles)
        audit, _ = self.refresh('--serp-budget', '5', scholar=titles)
        self.assertEqual(self.stored(low), (OLD_YEARS, {'cited_by': {'value': 10}}))
        self.assertEqual(self.stored(high)[1], {'cited_by': {'value': 15}, 'cited_by_count': 15})
        self.assertEqual(self.rows(audit)[low]['accepted'], 'no (lower than current)')
        self.assertEqual(dry['totals'], audit['totals'])

    def test_the_refresh_citations_button(self):
        """The arguments the button builds, given to the script itself."""
        import django
        django.setup()
        from django.db import connection, transaction
        from rest_framework.test import APIRequestFactory, force_authenticate
        from accounts import sync_views
        low = self.paper({'cited_by': {'value': 50}}, work(12, {'2024': 12}), source='Scholar')
        high = self.paper({'cited_by_count': 1}, work(4, {'2024': 4}))
        self.cur.execute('SELECT min("TenantID") FROM "Users"')
        user = mock.Mock(is_authenticated=True, tenant_id=self.cur.fetchone()[0], user_id=USER)
        user.has_litrix_perm.return_value = True
        request = APIRequestFactory().post('/', {'scope': 'all', 'user_id': USER}, format='json')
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
        self.script(*args)
        self.assertEqual(self.stored(low), (OLD_YEARS, {'cited_by': {'value': 50}}))
        self.assertEqual(self.stored(high)[1], {'cited_by_count': 4})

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
        self.script('--undo', str(self.audit_path))
        self.assertEqual(self.everything(), before)

    def test_undo_refuses_an_old_audit(self):
        path = self.audits / 'old.json'
        path.write_text('{"args": {}, "rows": []}', encoding='utf-8')
        with self.assertRaises(SystemExit) as stop:
            self.script('--undo', str(path))
        self.assertIn('no old values', str(stop.exception))


if __name__ == '__main__':
    unittest.main()
