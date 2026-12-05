"""
Notifications Overhaul -- real-DB tests against ::1:5433/litrix_mt_test for
the precision + expiry-on-transition rules that live outside
accounts/notifications.py itself (see accounts/test_notifications.py for the
central create_notification()/expire_*() helper tests):

  - accounts/management/commands/send_due_notifications.py's
    _resolve_audience(): campaign reminders exclude already-submitted
    researchers, and every branch excludes accounts that can't actually log
    in (IsActive + EmailVerified -- NOT "AccountStatus"; see
    accounts.notification_helpers.can_receive_where()).
  - analytics/campaign_views.py's campaign_close() and the archive endpoint
    (campaign_detail() DELETE -> _archive()): both expire that campaign's
    still-live campaign_* notifications.
  - analytics/my_reports_views.py's submit_submission(): expires ONLY the
    submitting researcher's own campaign_* notifications for that campaign,
    leaving a sibling researcher's reminder for the same still-open
    campaign untouched.

Same convention as the sibling Phase 3.x test files: plain psycopg2
fixtures/assertions, Django wired up only so the real view functions and
the real management command internals can be called directly. Never
discovered by Django's own test runner (every table here is managed=False)
-- run directly with `python`, not `manage.py test` or `pytest`.

Run: cd backend && python analytics/tests/test_notification_precision.py
"""
import os
import sys
import json
from datetime import datetime, timedelta, timezone as dt_timezone

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402

from accounts import notifications as notif  # noqa: E402
from accounts.management.commands.send_due_notifications import _resolve_audience  # noqa: E402
from analytics import campaign_views  # noqa: E402
from analytics import my_reports_views  # noqa: E402

MARKER = "[TEST-NOTIFPREC]"
TABLES = ["Notification", "ReportSubmission", "ReportCampaign", "Users"]


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def snapshot_counts(conn):
    cur = conn.cursor()
    out = {}
    for t in TABLES:
        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = cur.fetchone()[0]
    cur.close()
    return out


class FakeUser:
    def __init__(self, user_id, tenant_id, permissions=(), full_name="Test User", email="t@example.com"):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True
        self._permissions = set(permissions)
        self._full_name = full_name
        self.full_name_ar = None
        self.email = email

    def has_litrix_perm(self, perm):
        return perm in self._permissions

    def get_full_name(self):
        return self._full_name


def make_request(rf, url, user, method='post', body=None):
    fn = getattr(rf, method)
    req = fn(url, data=json.dumps(body or {}), content_type='application/json')
    req.user = user
    return req


def main():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("=== Row-count snapshot BEFORE ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_user_ids = []
    created_campaign_ids = []
    created_submission_ids = []
    results = {}
    _counter = [0]
    rf = RequestFactory()
    now = datetime.now(dt_timezone.utc)

    def create_user(account_status='Active', is_active=True, email_verified=True,
                     has_password=True, user_type='Researcher', tenant_id=1):
        # EmailVerified and PasswordHash default to FALSE/NULL at the schema
        # level -- set both here unless a test deliberately wants an
        # ineligible recipient (Test 2), since create_notification() now
        # no-ops for anyone who isn't IsActive+EmailVerified+has a password.
        _counter[0] += 1
        n = _counter[0]
        password_hash = 'x' * 60 if has_password else None
        cur.execute('''
            INSERT INTO "Users"
                ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID",
                 "IsActive", "EmailVerified", "AccountStatus", "PasswordHash")
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", user_type, f"Lit-NOTIFPREC{n:03d}", tenant_id,
              is_active, email_verified, account_status, password_hash))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def create_campaign(admin_id, status='active', closes_at=None):
        closes_at = closes_at or (now + timedelta(days=10))
        cur.execute('''
            INSERT INTO "ReportCampaign"
                ("TenantID", "Title", "TargetYears", "OpensAt", "ClosesAt", "Status", "CreatedByUserID")
            VALUES (1, %s, %s, NOW(), %s, %s, %s)
            RETURNING "CampaignID"
        ''', (f"{MARKER} Campaign", [2025], closes_at, status, admin_id))
        cid = cur.fetchone()[0]
        created_campaign_ids.append(cid)
        conn.commit()
        return cid

    def create_submission(campaign_id, user_id, sub_status='pending'):
        cur.execute(
            '''INSERT INTO "ReportSubmission" ("CampaignID", "UserID", "Status")
               VALUES (%s, %s, %s) RETURNING "SubmissionID"''',
            (campaign_id, user_id, sub_status),
        )
        sid = cur.fetchone()[0]
        created_submission_ids.append(sid)
        conn.commit()
        return sid

    def notif_row(user_id, ntype, campaign_id):
        cur.execute(
            '''SELECT "NotificationID", "ExpiresAt" FROM "Notification"
               WHERE "UserID" = %s AND "Type" = %s AND "Metadata"->>'campaign_id' = %s''',
            (user_id, ntype, str(campaign_id)),
        )
        return cur.fetchall()

    # ------------------------------------------------------------------
    # Test 1: _resolve_audience's campaign branch excludes a researcher
    # whose ReportSubmission.Status is already 'submitted'.
    # ------------------------------------------------------------------
    admin1 = create_user(user_type='Admin')
    r1_not_submitted = create_user()
    r1_submitted = create_user()
    camp1 = create_campaign(admin1)
    create_submission(camp1, r1_not_submitted, 'pending')
    create_submission(camp1, r1_submitted, 'submitted')

    recipients1 = _resolve_audience(cur, 1, {'campaign_id': camp1}, campaign_id=camp1)
    recipient_ids1 = {uid for uid, _ in recipients1}
    t1_pass = r1_not_submitted in recipient_ids1 and r1_submitted not in recipient_ids1
    results['1_resolve_audience_excludes_submitted_researcher'] = t1_pass
    print(f"\nTest 1 (excludes submitted): recipients={recipient_ids1} "
          f"not_submitted={r1_not_submitted} submitted={r1_submitted} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: eligibility is IsActive + EmailVerified + a set password --
    # exactly "can actually log in" -- NOT "AccountStatus".
    # accounts.views.login() never reads AccountStatus at all (confirmed by
    # reading it directly), and production (TenantID 1) has real,
    # log-in-capable accounts sitting at AccountStatus values other than
    # 'Active' (Pending=102, Active=4, PendingProfile=1, all IsActive=TRUE),
    # AND a real account with IsActive=TRUE, EmailVerified=TRUE but
    # PasswordHash IS NULL that can NOT log in. So a 'Pending'/
    # 'PendingProfile' user who IS active+verified+has a password must be
    # INCLUDED; an 'Active'-status user who is inactive, unverified, or has
    # no password at all, must be EXCLUDED despite the "nice" AccountStatus
    # value.
    # ------------------------------------------------------------------
    admin2 = create_user(user_type='Admin')
    r2_pending_eligible = create_user(account_status='Pending')
    r2_pending_profile_eligible = create_user(account_status='PendingProfile')
    r2_inactive = create_user(account_status='Active', is_active=False)
    r2_unverified = create_user(account_status='Active', email_verified=False)
    r2_no_password = create_user(account_status='Active', has_password=False)
    camp2 = create_campaign(admin2)
    create_submission(camp2, r2_pending_eligible, 'pending')
    create_submission(camp2, r2_pending_profile_eligible, 'pending')
    create_submission(camp2, r2_inactive, 'pending')
    create_submission(camp2, r2_unverified, 'pending')
    create_submission(camp2, r2_no_password, 'pending')

    recipients2 = _resolve_audience(cur, 1, {'campaign_id': camp2}, campaign_id=camp2)
    recipient_ids2 = {uid for uid, _ in recipients2}
    t2_pass = (
        r2_pending_eligible in recipient_ids2
        and r2_pending_profile_eligible in recipient_ids2
        and r2_inactive not in recipient_ids2
        and r2_unverified not in recipient_ids2
        and r2_no_password not in recipient_ids2
    )
    results['2_resolve_audience_gates_on_can_log_in_not_accountstatus'] = t2_pass
    print(f"\nTest 2 (eligibility ignores AccountStatus): recipients={recipient_ids2} "
          f"pending_eligible={r2_pending_eligible} pending_profile_eligible={r2_pending_profile_eligible} "
          f"inactive={r2_inactive} unverified={r2_unverified} no_password={r2_no_password} "
          f"-> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: campaign_close() expires that campaign's still-live
    # campaign_* notifications for every recipient.
    # ------------------------------------------------------------------
    admin3 = create_user(user_type='Admin')
    r3 = create_user()
    camp3 = create_campaign(admin3, status='active')
    notif.create_notification(cur, 1, r3, 'campaign_open', 'Open', 'msg', campaign_id=camp3)
    conn.commit()
    before3 = notif_row(r3, 'campaign_open', camp3)[0][1]

    req3 = make_request(rf, f'/api/campaigns/{camp3}/close/', FakeUser(admin3, 1, permissions=['manage_campaigns']))
    resp3 = campaign_views.campaign_close(req3, camp3)
    after3 = notif_row(r3, 'campaign_open', camp3)[0][1]

    t3_pass = resp3.status_code == 200 and before3 > now + timedelta(days=1) and after3 <= now + timedelta(seconds=5)
    results['3_campaign_close_expires_live_notifications'] = t3_pass
    print(f"\nTest 3 (campaign_close expires notifications): status={resp3.status_code} "
          f"before={before3} after={after3} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: archiving a campaign (campaign_detail DELETE -> _archive())
    # expires that campaign's still-live campaign_* notifications too.
    # Archive only accepts draft/closed campaigns, so this one starts closed.
    # ------------------------------------------------------------------
    admin4 = create_user(user_type='Admin')
    r4 = create_user()
    # Created 'active' so the notification gets a far-future (ClosesAt-based)
    # expiry; THEN flipped to 'closed' directly (bypassing
    # expire_campaign_notifications, simulating a campaign that was closed
    # through some other already-tested path) so _archive() is the only
    # thing under test that could have pulled ExpiresAt down to "now".
    camp4 = create_campaign(admin4, status='active')
    notif.create_notification(cur, 1, r4, 'campaign_reminder', 'Reminder', 'msg', campaign_id=camp4)
    cur.execute('UPDATE "ReportCampaign" SET "Status" = \'closed\' WHERE "CampaignID" = %s', (camp4,))
    conn.commit()
    before4 = notif_row(r4, 'campaign_reminder', camp4)[0][1]

    req4 = make_request(rf, f'/api/campaigns/{camp4}/', FakeUser(admin4, 1, permissions=['manage_campaigns']),
                         method='delete')
    resp4 = campaign_views.campaign_detail(req4, camp4)
    after4 = notif_row(r4, 'campaign_reminder', camp4)[0][1]

    t4_pass = resp4.status_code == 204 and before4 > now + timedelta(days=1) and after4 <= now + timedelta(seconds=5)
    results['4_campaign_archive_expires_live_notifications'] = t4_pass
    print(f"\nTest 4 (archive expires notifications): status={resp4.status_code} "
          f"before={before4} after={after4} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: submit_submission() expires ONLY the submitting researcher's
    # own campaign_* notifications for that campaign -- a sibling
    # researcher's reminder for the SAME still-active campaign is left
    # completely untouched.
    # ------------------------------------------------------------------
    admin5 = create_user(user_type='Admin')
    r5_submitter = create_user()
    r5_sibling = create_user()
    camp5 = create_campaign(admin5, status='active')
    sub5 = create_submission(camp5, r5_submitter, 'pending')
    create_submission(camp5, r5_sibling, 'pending')
    notif.create_notification(cur, 1, r5_submitter, 'campaign_open', 'Open', 'msg', campaign_id=camp5)
    notif.create_notification(cur, 1, r5_sibling, 'campaign_open', 'Open', 'msg', campaign_id=camp5)
    conn.commit()

    req5 = make_request(rf, f'/api/my-reports/{sub5}/submit/',
                         FakeUser(r5_submitter, 1, full_name="R5 Submitter"))
    resp5 = my_reports_views.submit_submission(req5, sub5)
    after5_submitter = notif_row(r5_submitter, 'campaign_open', camp5)[0][1]
    after5_sibling = notif_row(r5_sibling, 'campaign_open', camp5)[0][1]

    t5_pass = (
        resp5.status_code == 200
        and after5_submitter <= now + timedelta(seconds=5)
        and after5_sibling > now + timedelta(days=1)
    )
    results['5_submit_submission_expires_only_own_campaign_notifications'] = t5_pass
    print(f"\nTest 5 (submit expires only own notifications): status={resp5.status_code} "
          f"submitter_after={after5_submitter} sibling_after={after5_sibling} -> {'PASS' if t5_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup.
    # ------------------------------------------------------------------
    print("\n=== Cleanup ===")
    if created_user_ids:
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    if created_submission_ids:
        cur.execute('DELETE FROM "ReportSubmission" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids,))
    if created_campaign_ids:
        cur.execute('DELETE FROM "ReportSubmission" WHERE "CampaignID" = ANY(%s)', (created_campaign_ids,))
        cur.execute('DELETE FROM "ReportCampaign" WHERE "CampaignID" = ANY(%s)', (created_campaign_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()

    # Marker-based safety sweep.
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = [r[0] for r in cur.fetchall()]
    if leftover_users:
        print(f"Leftover-sweep found {len(leftover_users)} marker-matched orphan users: {leftover_users}")
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('SELECT "CampaignID" FROM "ReportSubmission" WHERE "UserID" = ANY(%s)', (leftover_users,))
        orphan_camps = [r[0] for r in cur.fetchall()]
        cur.execute('DELETE FROM "ReportSubmission" WHERE "UserID" = ANY(%s)', (leftover_users,))
        if orphan_camps:
            cur.execute('DELETE FROM "ReportSubmission" WHERE "CampaignID" = ANY(%s)', (orphan_camps,))
            cur.execute('DELETE FROM "ReportCampaign" WHERE "CampaignID" = ANY(%s)', (orphan_camps,))
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (leftover_users,))
    cur.execute('SELECT "CampaignID" FROM "ReportCampaign" WHERE "Title" LIKE %s', (f'{MARKER}%',))
    leftover_campaigns = [r[0] for r in cur.fetchall()]
    if leftover_campaigns:
        print(f"Leftover-sweep found {len(leftover_campaigns)} marker-matched orphan campaigns: {leftover_campaigns}")
        cur.execute('DELETE FROM "ReportSubmission" WHERE "CampaignID" = ANY(%s)', (leftover_campaigns,))
        cur.execute('DELETE FROM "ReportCampaign" WHERE "CampaignID" = ANY(%s)', (leftover_campaigns,))
    conn.commit()

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER cleanup ===")
    for t in TABLES:
        print(f"  {t}: {after[t]}")
    counts_match = (before == after)
    print(f"\nCounts identical to pre-run snapshot: {counts_match}")
    if not counts_match:
        for t in TABLES:
            if before[t] != after[t]:
                print(f"  MISMATCH: {t} before={before[t]} after={after[t]}")

    cur.close()
    conn.close()

    print(f"\n=== RESULTS ===\n{json.dumps(results, indent=2)}")
    all_pass = all(results.values()) and counts_match
    print(f"\nVERDICT: {'PASSED' if all_pass else 'FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
