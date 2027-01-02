"""accounts/sync_views.py: a job that died with the server must not lock its button.

Real rows in the local test database, always rolled back. No thread, no script
and no network: threading and subprocess are replaced.

    cd backend && python accounts/test_sync_dead_jobs.py
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'
import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import django  # noqa: E402
django.setup()
from django.db import connection, transaction  # noqa: E402
from rest_framework.test import APIRequestFactory, force_authenticate  # noqa: E402

from accounts import sync_views  # noqa: E402

MESSAGE = 'Stopped: the server restarted during this job'
# The longest run of each source in minutes: the sum of its script timeouts.
LONGEST = {'citations': 60, 'scrape_new': 210, 'scholar': 10, 'orcid': 10, 'manual': 10}
BUTTONS = {'citations': sync_views.trigger_citation_refresh, 'scrape_new': sync_views.trigger_new_papers_scrape}


class DeadJobTest(unittest.TestCase):

    def setUp(self):
        undone = transaction.atomic()
        undone.__enter__()
        self.addCleanup(connection.close)
        self.addCleanup(undone.__exit__, None, None, None)
        self.addCleanup(transaction.set_rollback, True)
        self.cur = connection.cursor()
        self.cur.execute('DELETE FROM "SyncJob"')
        self.cur.execute('SELECT min("TenantID") FROM "Tenant"')
        self.tenant, = self.cur.fetchone()
        patcher = mock.patch.object(sync_views.threading, 'Thread')
        self.thread = patcher.start()
        self.addCleanup(patcher.stop)

    def job(self, source, minutes, status='running', queued_minutes=None):
        """A job that started (or, when queued, was created) this long ago."""
        started = None if status == 'queued' else minutes
        self.cur.execute('INSERT INTO "SyncJob" ("TenantID", "Source", "Status", "StartedAt", "CreatedAt") VALUES '
                         "(%s, %s, %s, now() - %s * interval '1 minute', now() - %s * interval '1 minute') RETURNING \"JobID\"",
                         (self.tenant, source, status, started, minutes if queued_minutes is None else queued_minutes))
        return self.cur.fetchone()[0]

    def row(self, job_id):
        self.cur.execute('SELECT "Status", "ErrorMessage", "FinishedAt" IS NOT NULL FROM "SyncJob" WHERE "JobID" = %s', (job_id,))
        return self.cur.fetchone()

    def call(self, view, body=None):
        factory = APIRequestFactory()
        request = factory.get('/') if body is None else factory.post('/', body, format='json')
        force_authenticate(request, SimpleNamespace(is_authenticated=True, tenant_id=self.tenant, user_id=None,
                                                    has_litrix_perm=lambda code: code == 'trigger_sync'))
        return view(request)

    def test_a_dead_job_does_not_lock_its_button(self):
        for source, view in BUTTONS.items():
            for status in ('running', 'queued'):
                with self.subTest(source=source, status=status):
                    self.cur.execute('DELETE FROM "SyncJob"')
                    self.thread.reset_mock()
                    dead = self.job(source, 60 * 24, status)
                    self.assertEqual(self.call(view, {}).status_code, 201)
                    self.assertEqual(self.row(dead), ('failed', MESSAGE, True))
                    self.thread.return_value.start.assert_called_once()

    def test_a_job_that_can_still_be_running_keeps_the_409(self):
        for source, view in BUTTONS.items():
            for status, minutes in (('running', 1), ('running', LONGEST[source]), ('queued', 1), ('queued', LONGEST[source])):
                with self.subTest(source=source, status=status, minutes=minutes):
                    self.cur.execute('DELETE FROM "SyncJob"')
                    job = self.job(source, minutes, status)
                    self.assertEqual(self.call(view, {}).status_code, 409)
                    self.assertEqual(self.row(job), (status, None, False))

    def test_a_running_job_is_timed_from_its_start(self):
        job = self.job('citations', 5, queued_minutes=60 * 24)
        self.assertEqual(self.call(sync_views.trigger_citation_refresh, {}).status_code, 409)
        self.assertEqual(self.row(job), ('running', None, False))

    def test_the_job_list_shows_a_dead_job_as_failed(self):
        dead = {source: self.job(source, 60 * 24) for source in LONGEST}
        fresh = {source: self.job(source, minutes) for source, minutes in LONGEST.items()}
        listed = {job['JobID']: job for job in self.call(sync_views.list_sync_jobs).data['jobs']}
        for source in LONGEST:
            with self.subTest(source):
                job = listed[dead[source]]
                self.assertEqual((job['Status'], job['ErrorMessage']), ('failed', MESSAGE))
                self.assertEqual(listed[fresh[source]]['Status'], 'running')

    def test_other_jobs_are_not_changed(self):
        day = 60 * 24
        kept = [self.job('citations', day, 'completed'), self.job('scrape_new', day, 'failed'),
                self.job('something_else', day)]      # its run time is not known
        before = [self.row(job) for job in kept]
        self.call(sync_views.list_sync_jobs)
        self.call(sync_views.trigger_citation_refresh, {})
        self.assertEqual([self.row(job) for job in kept], before)

    def test_each_source_has_its_own_limit(self):
        # 100 minutes: too long for a citation refresh, normal for a scrape.
        refresh, scrape = self.job('citations', 100), self.job('scrape_new', 100)
        self.call(sync_views.list_sync_jobs)
        self.assertEqual((self.row(refresh)[0], self.row(scrape)[0]), ('failed', 'running'))

    def test_a_job_that_finishes_late_still_saves_its_result(self):
        job = self.job('citations', 60 * 24)
        self.call(sync_views.list_sync_jobs)
        self.assertEqual(self.row(job)[0], 'failed')
        done = mock.Mock(returncode=0, stdout='all good', stderr='')
        with mock.patch.object(sync_views, 'connection', mock.Mock(cursor=connection.cursor)), \
                mock.patch.object(sync_views.subprocess, 'run', return_value=done):
            sync_views._run_citation_refresh(job, [])
        self.assertEqual(self.row(job), ('completed', None, True))

    def test_the_limits_follow_the_timeouts_of_the_scripts(self):
        """Every limit is longer than the timeouts the job really runs with."""
        runs = {'citations': lambda: sync_views._run_citation_refresh(1, []),
                'scrape_new': lambda: sync_views._run_new_papers_scrape(1, []),
                **{s: lambda s=s: sync_views._run_scraper(1, s, []) for s in ('scholar', 'orcid', 'manual')}}
        done = mock.Mock(returncode=0, stdout='', stderr='')
        for source, run in runs.items():
            with self.subTest(source), mock.patch.object(sync_views, 'connection', mock.MagicMock()), \
                    mock.patch.object(sync_views, '_maybe_verify_after_scrape', return_value={}), \
                    mock.patch.object(sync_views.subprocess, 'run', return_value=done) as script:
                run()
                longest = sum(call.kwargs['timeout'] for call in script.call_args_list)
                self.assertEqual(longest, LONGEST[source] * 60)
                self.assertGreater(sync_views.JOB_TIME_LIMITS[source], longest)
        self.assertEqual(set(sync_views.JOB_TIME_LIMITS), set(runs))


if __name__ == '__main__':
    unittest.main()
