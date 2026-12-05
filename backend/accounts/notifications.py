"""
Notifications Overhaul -- the ONE write path for "Notification" rows, plus
the expiry-rule engine.

Before this module existed, every one of the 6 call sites in this project
(accounts/views.py x2, analytics/my_reports_views.py,
accounts/management/commands/send_due_notifications.py,
analytics/affiliation_review_notifications.py,
analytics/paper_submission_notifications.py) did its own raw
INSERT INTO "Notification" -- confirmed by direct read of all 6 files. That
meant an expiry/dedupe rule could only be bolted on 6 separate times (or
forgotten on one of them). Every one of those 6 is migrated to call
create_notification() below.

Expiry rules (see the 20261205_notification_expiry.sql migration for the
matching one-time backfill of pre-existing rows):
  - campaign_open / campaign_reminder / campaign_final:
        ExpiresAt = the campaign's own close/archive time if it already has
        one, else a 30-day holding value that expire_campaign_notifications()
        (called from campaign_views.py on close/archive) overwrites the
        moment the campaign actually closes.
  - everything else: CreatedAt + DEFAULT_EXPIRY (30 days).
Two further rules fire OUT OF BAND, expiring an already-written row early:
  - expire_user_campaign_notifications(): a researcher's own campaign_* rows
    for one campaign, the moment THEY submit (my_reports_views.submit_submission).
  - expire_actionable_notification(): a "needs action" notification, the
    moment the underlying item is decided. Today the only such pair that
    exists in this codebase is paper_submission.created -> decided (approved/
    rejected) -- see paper_submission_notifications.notify_decision(). The
    affiliation-review module has no "needs action" notification type to
    expire this way: both of its existing types (reviewer_direct_decided,
    attestation_superseded) are themselves POST-decision notices, not
    pending-action ones, so they just get the default 30-day rule like any
    other informational notification.

Dedupe: campaign_open/reminder/final rows are deduped per
(UserID, Type, campaign_id). The migration's uniq_notif_campaign_dedupe
partial unique index is the atomic backstop WHEN it exists -- but the
migration deliberately SKIPS creating it if legacy duplicate data would
violate it (see its DO block), so create_notification() can never assume
the index is there. It therefore does its own pre-insert existence check
first (the only protection when the index is absent -- race-prone in that
case, same as any check-then-insert, but strictly better than no dedupe at
all), then INSERTs with a target-less ON CONFLICT DO NOTHING, which is
valid and harmless whether or not the index exists: it only catches an
actual constraint violation, and the pre-check already filtered the common
case. An inference-target ON CONFLICT (one naming the index) would instead
raise "no unique or exclusion constraint matching" on every campaign
INSERT whenever the index was skipped -- that was caught in review before
this shipped.

Recipient eligibility: before writing ANY notification, create_notification()
checks accounts.notification_helpers.can_receive_notifications() for the
recipient and silently no-ops if it's False. This is defense in depth --
send_due_notifications.py's _resolve_audience() already filters its
candidate list the same way via can_receive_where() -- so a caller that
forgot to filter upstream still can't write a notification for someone who
isn't actually able to log in and see it.
"""
import json
from datetime import timedelta

from django.utils import timezone

from accounts.notification_helpers import can_receive_notifications

DEFAULT_EXPIRY = timedelta(days=30)
CAMPAIGN_TYPES = ('campaign_open', 'campaign_reminder', 'campaign_final')


def _campaign_expires_at(cur, campaign_id):
    """The ExpiresAt a campaign_* notification for this campaign should get
    RIGHT NOW. If the campaign is already closed/archived, its own close/
    archive time (so a reminder scheduled before an early close still gets
    created already-expired rather than lingering past it). Otherwise a
    30-day holding value -- expire_campaign_notifications() overwrites this
    with the real close time once the campaign actually closes."""
    cur.execute(
        'SELECT "Status", "ClosedAt", "ArchivedAt", "ClosesAt" '
        'FROM "ReportCampaign" WHERE "CampaignID" = %s',
        (campaign_id,),
    )
    row = cur.fetchone()
    if row is None:
        return timezone.now() + DEFAULT_EXPIRY
    status, closed_at, archived_at, closes_at = row
    if status not in ('active', 'draft'):
        return closed_at or archived_at or timezone.now()
    return closes_at or (timezone.now() + DEFAULT_EXPIRY)


def create_notification(cur, tenant_id, user_id, ntype, title, message,
                         metadata=None, campaign_id=None, target_url=None):
    """The ONE write path for "Notification". `cur` is the CALLER's own
    cursor -- this never opens its own transaction or connection, matching
    every existing call site's convention of writing inside an
    already-open `transaction.atomic()` block (send_due_notifications.py's
    own worker transaction included).

    campaign_id is required for the 3 campaign_* types (used for both the
    expiry lookup and the dedupe key) and ignored for every other type.

    target_url, if given, must be an internal relative path (starts with
    "/", not "//") -- stored directly in Metadata['target_url'] and read
    back verbatim by the frontend, which re-validates the same shape before
    ever navigating to it (defense in depth: a malformed value here is
    simply never followed, not trusted blindly on the strength of having
    come from this helper).
    """
    if target_url is not None:
        if not target_url.startswith('/') or target_url.startswith('//'):
            raise ValueError(f'target_url must be an internal relative path, got {target_url!r}')

    if not can_receive_notifications(cur, user_id):
        return

    metadata = dict(metadata or {})
    if campaign_id is not None:
        metadata.setdefault('campaign_id', campaign_id)
    if target_url is not None:
        metadata['target_url'] = target_url

    if ntype in CAMPAIGN_TYPES:
        expires_at = _campaign_expires_at(cur, campaign_id)
        # Pre-insert check: the only dedupe protection when the migration's
        # uniq_notif_campaign_dedupe index was skipped (see module docstring).
        cur.execute(
            '''SELECT 1 FROM "Notification"
               WHERE "UserID" = %s AND "Type" = %s AND "Metadata"->>'campaign_id' = %s
               LIMIT 1''',
            (user_id, ntype, str(campaign_id)),
        )
        if cur.fetchone() is not None:
            return
        cur.execute(
            '''INSERT INTO "Notification"
                   ("TenantID", "UserID", "Type", "Title", "Message", "Metadata", "ExpiresAt")
               VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
               ON CONFLICT DO NOTHING''',
            (tenant_id, user_id, ntype, title, message, json.dumps(metadata), expires_at),
        )
    else:
        expires_at = timezone.now() + DEFAULT_EXPIRY
        cur.execute(
            '''INSERT INTO "Notification"
                   ("TenantID", "UserID", "Type", "Title", "Message", "Metadata", "ExpiresAt")
               VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)''',
            (tenant_id, user_id, ntype, title, message, json.dumps(metadata), expires_at),
        )


def expire_campaign_notifications(cur, campaign_id, now=None):
    """Expire every still-live campaign_* notification for this campaign,
    for every recipient -- called from campaign_views.py right after a
    campaign's Status flips to 'closed' or 'archived'."""
    now = now or timezone.now()
    cur.execute(
        '''UPDATE "Notification"
           SET "ExpiresAt" = %s
           WHERE "Type" IN ('campaign_open','campaign_reminder','campaign_final')
             AND "Metadata" ? 'campaign_id'
             AND ("Metadata"->>'campaign_id')::int = %s
             AND ("ExpiresAt" IS NULL OR "ExpiresAt" > %s)''',
        (now, campaign_id, now),
    )


def expire_user_campaign_notifications(cur, user_id, campaign_id, now=None):
    """Same, scoped to the ONE researcher who just submitted -- other
    researchers' reminders for the same still-active campaign are
    unaffected. Called from my_reports_views.submit_submission()."""
    now = now or timezone.now()
    cur.execute(
        '''UPDATE "Notification"
           SET "ExpiresAt" = %s
           WHERE "UserID" = %s
             AND "Type" IN ('campaign_open','campaign_reminder','campaign_final')
             AND "Metadata" ? 'campaign_id'
             AND ("Metadata"->>'campaign_id')::int = %s
             AND ("ExpiresAt" IS NULL OR "ExpiresAt" > %s)''',
        (now, user_id, campaign_id, now),
    )


def expire_actionable_notification(cur, ntype, metadata_key, metadata_value, now=None):
    """Expire every still-live notification of `ntype` whose
    Metadata[metadata_key] equals metadata_value -- e.g. the
    paper_submission.created row(s) for a submission that was just
    approved/rejected. Scoped by Type + metadata key only, never by UserID:
    paper_submission.created already fans out to multiple recipients
    (resolved reviewer + every approve_paper_submissions holder), all of
    whom should stop seeing "needs review" the instant it's decided."""
    now = now or timezone.now()
    cur.execute(
        '''UPDATE "Notification"
           SET "ExpiresAt" = %s
           WHERE "Type" = %s
             AND "Metadata"->>%s = %s
             AND ("ExpiresAt" IS NULL OR "ExpiresAt" > %s)''',
        (now, ntype, metadata_key, str(metadata_value), now),
    )
