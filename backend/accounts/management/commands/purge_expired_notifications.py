"""
Notifications Overhaul -- housekeeping: deletes "Notification" rows that
expired a while ago. Dry-run by default; nothing is deleted without --apply.

Usage:
    python manage.py purge_expired_notifications               # dry-run, tenant 1
    python manage.py purge_expired_notifications --apply
    python manage.py purge_expired_notifications --tenant-id 2 --apply
    python manage.py purge_expired_notifications --older-than-days 90 --apply

Deployment:
    NOT currently scheduled anywhere in this repo -- same situation as
    send_due_notifications.py (see that command's own docstring). To
    actually run on a schedule, add it as a Render Cron Job (a periodic
    one-shot invocation; do not use the Background Worker service type --
    that's for the long-running --loop process_paper_metadata_jobs
    process). Daily is plenty: rows only become purge-eligible 90 days
    after they already expired.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import connection
from django.utils import timezone


class Command(BaseCommand):
    help = 'Delete "Notification" rows that expired more than N days ago (default 90). Dry-run by default.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                             help='Actually delete. Without this flag, only reports what would be deleted.')
        parser.add_argument('--tenant-id', type=int, default=None,
                             help='Restrict to one tenant. Default: every tenant.')
        parser.add_argument('--older-than-days', type=int, default=90,
                             help='Purge rows whose ExpiresAt is more than this many days in the past (default 90).')

    def handle(self, *args, **opts):
        apply_ = opts['apply']
        tenant_id = opts['tenant_id']
        cutoff = timezone.now() - timedelta(days=opts['older_than_days'])

        where = ['"ExpiresAt" < %s']
        params = [cutoff]
        if tenant_id is not None:
            where.append('"TenantID" = %s')
            params.append(tenant_id)
        where_sql = ' AND '.join(where)

        with connection.cursor() as cur:
            cur.execute(
                f'SELECT COUNT(*), MIN("ExpiresAt"), MAX("ExpiresAt") '
                f'FROM "Notification" WHERE {where_sql}',
                params,
            )
            count, oldest, newest = cur.fetchone()

            if count == 0:
                self.stdout.write('[i] Nothing to purge.')
                return

            tag = '' if apply_ else '(dry-run) '
            self.stdout.write(
                f'{tag}{count} row(s) expired before {cutoff.isoformat()} '
                f'(oldest ExpiresAt={oldest}, newest ExpiresAt={newest})'
                + ('' if tenant_id is None else f' [TenantID={tenant_id}]')
            )

            if not apply_:
                self.stdout.write('[i] Re-run with --apply to actually delete these rows.')
                return

            cur.execute(f'DELETE FROM "Notification" WHERE {where_sql}', params)
            self.stdout.write(self.style.SUCCESS(f'[OK] Deleted {cur.rowcount} row(s).'))
