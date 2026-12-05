"""
Periodic worker — turns due ScheduledNotification rows into per-user
Notification rows that the inbox endpoint already knows how to render.

Usage:
    python manage.py send_due_notifications
    python manage.py send_due_notifications --dry-run   # report, don't write
    python manage.py send_due_notifications --limit 10  # process at most N rows

Deployment:
    NOT currently scheduled anywhere in this repo (confirmed: no mention in
    render.yaml or backend/Procfile, no cron, no worker service) -- it only
    runs when someone invokes it by hand. To actually deliver campaign_open/
    reminder/final notifications on schedule, add it (and
    purge_expired_notifications, see that command's own docstring) as a
    Render Cron Job -- a periodic one-shot invocation, distinct from the
    Background Worker type render.yaml's draft already uses for the
    long-running --loop process_paper_metadata_jobs process. Run every
    1–5 minutes. The query uses FOR UPDATE SKIP LOCKED so two concurrent
    runs cannot double-deliver — whichever process gets a row first sends it.

TargetAudience JSON spec (any combination):
    {"all_researchers": true}      → every active Researcher in tenant
    {"user_type":   "Researcher"}  → every active user of that type
    {"role":        "HoD"}         → every user with that role NAME
    {"department_ids": [1, 2]}     → researchers in those departments
    {"user_ids":   [12, 34]}       → explicit user list (still filtered
                                     by tenant + IsActive)

If the resolver can't translate the spec, the row is marked FAILED with
the error logged in ErrorMessage — admins can fix and retry by editing
the row + flipping Status back to 'pending'.
"""
import json
import logging

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from accounts.notifications import create_notification
from accounts.notification_helpers import can_receive_where

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Send any ScheduledNotification rows whose SendAt has passed.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true',
                            help='Report what would be sent without writing.')
        parser.add_argument('--limit', type=int, default=50,
                            help='Max rows to process per invocation (default 50).')

    def handle(self, *args, **opts):
        dry_run = opts['dry_run']
        limit   = opts['limit']

        with transaction.atomic():
            with connection.cursor() as cur:
                # Claim a batch of due rows. SKIP LOCKED lets parallel
                # workers coexist without serializing.
                cur.execute(
                    '''SELECT "ScheduleID", "TenantID", "Title", "Body",
                              "NotificationType", "TargetAudience",
                              "RelatedCampaignID"
                       FROM "ScheduledNotification"
                       WHERE "Status" = 'pending'
                         AND "SendAt" <= NOW()
                       ORDER BY "SendAt" ASC
                       FOR UPDATE SKIP LOCKED
                       LIMIT %s''',
                    [limit],
                )
                rows = cur.fetchall()

                if not rows:
                    self.stdout.write('[i] No due notifications.')
                    return

                self.stdout.write(f'[>] Processing {len(rows)} due rows...')

                # In dry-run we just report and DON'T flip status. Rolling
                # back the transaction at the end keeps the rows pending.
                if not dry_run:
                    # Mark as 'processing' so other workers skip them
                    # even after we release the row lock at commit.
                    ids = [r[0] for r in rows]
                    cur.execute(
                        '''UPDATE "ScheduledNotification"
                           SET "Status" = 'processing'
                           WHERE "ScheduleID" = ANY(%s)''',
                        [ids],
                    )

                results = []
                for r in rows:
                    schedule_id, tenant_id, title, body, ntype, audience, campaign_id = r
                    try:
                        recipients = _resolve_audience(
                            cur, tenant_id, audience, campaign_id,
                        )
                        if dry_run:
                            results.append((schedule_id, len(recipients), None))
                            continue

                        if recipients:
                            _fan_out(cur, tenant_id, recipients, title, body,
                                     ntype, campaign_id)

                        cur.execute(
                            '''UPDATE "ScheduledNotification"
                               SET "Status" = 'sent',
                                   "SentAt" = NOW(),
                                   "RecipientCount" = %s
                               WHERE "ScheduleID" = %s''',
                            [len(recipients), schedule_id],
                        )
                        results.append((schedule_id, len(recipients), None))
                    except Exception as e:
                        logger.exception(
                            'send_due_notifications: row %s failed', schedule_id,
                        )
                        if not dry_run:
                            cur.execute(
                                '''UPDATE "ScheduledNotification"
                                   SET "Status" = 'failed',
                                       "ErrorMessage" = %s
                                   WHERE "ScheduleID" = %s''',
                                [str(e)[:1000], schedule_id],
                            )
                        results.append((schedule_id, 0, str(e)))

                if dry_run:
                    # Roll back everything in dry-run mode.
                    transaction.set_rollback(True)

        # Report outside the transaction
        for sid, count, err in results:
            if err:
                self.stdout.write(self.style.ERROR(
                    f'  [X] #{sid}: {err}'
                ))
            else:
                tag = '(dry-run) ' if dry_run else ''
                self.stdout.write(self.style.SUCCESS(
                    f'  [OK] {tag}#{sid} → {count} recipients'
                ))


# ----------------------------------------------------------------------
# Audience resolver
# ----------------------------------------------------------------------
def _resolve_audience(cur, tenant_id, audience, campaign_id=None):
    """
    Translate a TargetAudience JSON spec into a list of
    (UserID, SubmissionID) tuples. SubmissionID is populated ONLY by the
    campaign-scoped branch (used by _fan_out() to build a precise
    /my-reports/<id> deep link) and is None from every other branch.

    The spec is intentionally permissive — multiple keys can coexist
    (e.g. {"user_type": "Researcher", "department_ids": [3]} = active
    researchers in dept 3). Order of precedence:
        1. user_ids → explicit list, used as-is (still tenant-filtered)
        2. campaign_id → if RelatedCampaignID is set on the notification,
           we resolve to that campaign's exact submissions list.
           This ensures reminders go to the SAME people who got the
           original campaign-open notification -- MINUS anyone who has
           already submitted (Status = 'submitted'): a "you haven't
           submitted" reminder is wrong once they have.
        3. department_ids / department_id / user_type / role / all_researchers

    Every branch also excludes accounts that can't actually log in --
    see accounts.notification_helpers.can_receive_where() for exactly what
    that means and why it's IsActive + EmailVerified, NOT "AccountStatus"
    (which login() never checks at all -- production has real,
    log-in-capable accounts sitting at non-'Active' AccountStatus values).
    """
    if audience is None:
        audience = {}
    elif isinstance(audience, str):
        # In case Postgres returned a raw JSON string (driver edge case)
        try:
            audience = json.loads(audience)
        except Exception:
            audience = {}

    # ---- 1. Explicit user list ----------------------------------------
    explicit = audience.get('user_ids')
    if explicit:
        cur.execute(
            f'''SELECT "UserID" FROM "Users"
                WHERE "TenantID" = %s AND {can_receive_where()}
                  AND "UserID" = ANY(%s)''',
            [tenant_id, explicit],
        )
        return [(r[0], None) for r in cur.fetchall()]

    # ---- 2. Campaign-scoped (mirrors the audience that opened it) -----
    if campaign_id:
        cur.execute(
            f'''SELECT s."UserID", s."SubmissionID" FROM "ReportSubmission" s
                JOIN "Users" u ON u."UserID" = s."UserID"
                WHERE s."CampaignID" = %s
                  AND s."Status"     != 'submitted'
                  AND {can_receive_where('u.')}
                  AND u."TenantID"   = %s''',
            [campaign_id, tenant_id],
        )
        return [(r[0], r[1]) for r in cur.fetchall()]

    # ---- 3. Generic filters -------------------------------------------
    where  = ['u."TenantID" = %s', can_receive_where('u.')]
    params = [tenant_id]

    if audience.get('all_researchers') or audience.get('user_type') == 'Researcher':
        where.append("u.\"UserType\" = 'Researcher'")
    elif audience.get('user_type'):
        where.append('u."UserType" = %s')
        params.append(audience['user_type'])

    if audience.get('role'):
        where.append('r."Name" = %s')
        params.append(audience['role'])

    dept_ids = (audience.get('department_ids')
                or ([audience['department_id']] if audience.get('department_id') else None))
    if dept_ids:
        where.append('w."DepartmentID" = ANY(%s)')
        params.append(dept_ids)

    cur.execute(
        f'''SELECT DISTINCT u."UserID"
            FROM "Users" u
            LEFT JOIN "Role"     r ON r."RoleID"     = u."RoleID"
            LEFT JOIN "Works_In" w ON w."UserID"     = u."UserID"
                                  AND w."IsCurrentPosition" = TRUE
            WHERE {' AND '.join(where)}''',
        params,
    )
    return [(r[0], None) for r in cur.fetchall()]


# ----------------------------------------------------------------------
# Fan-out
# ----------------------------------------------------------------------
def _fan_out(cur, tenant_id, recipients, title, body, ntype, campaign_id):
    """
    One create_notification() call per recipient -- see
    accounts/notifications.py for why every "Notification" write in this
    project, this one included, goes through that single helper: expiry
    and dedupe rules only exist in ONE place, not duplicated into a second,
    bulk-insert-shaped code path. `recipients` is a list of
    (UserID, SubmissionID) tuples from _resolve_audience() -- SubmissionID
    builds a precise /my-reports/<id> deep link when present (the
    campaign-scoped branch), and target_url is left unset otherwise.

    This project's audiences are tenant-scoped (at most a few hundred
    researchers), so a per-row call here trades a small amount of raw
    insert throughput for having exactly one write path.
    """
    for user_id, submission_id in recipients:
        target_url = f'/my-reports/{submission_id}' if submission_id is not None else None
        create_notification(
            cur, tenant_id, user_id, ntype, title, body,
            metadata={'source': 'scheduled_notification'},
            campaign_id=campaign_id, target_url=target_url,
        )
