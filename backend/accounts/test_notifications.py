"""
Notifications Overhaul -- real-DB tests against ::1:5433/litrix_mt_test for
accounts/notifications.py (the central create_notification() write path +
expiry helpers), accounts/notification_views.py's ExpiresAt filtering, and
accounts/management/commands/purge_expired_notifications.py.

Same convention as the sibling Phase 3.x test files: plain psycopg2 fixtures/
assertions, Django wired up only so the real view functions and the real
management Command can be called directly. Never discovered by Django's own
test runner (every table here is managed=False) -- run directly with
`python`, not `manage.py test` or `pytest`.

Run: cd backend && python accounts/test_notifications.py
"""
import os
import sys
import json
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402
from django.core.management import call_command  # noqa: E402

from accounts import notifications as notif  # noqa: E402
from accounts import notification_views as views  # noqa: E402
from accounts.notification_helpers import can_receive_notifications  # noqa: E402

MARKER = "[TEST-NOTIF2]"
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
    def __init__(self, user_id, tenant_id):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True


def make_request(rf, url, user, params=None):
    req = rf.get(url, data=params or {})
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
    results = {}
    _counter = [0]

    def create_user(tenant_id=1, is_active=True, email_verified=True, account_status=None,
                     has_password=True):
        # EmailVerified defaults to FALSE and PasswordHash defaults to NULL at
        # the schema level -- every test in this file needs real recipients,
        # so this fixture sets both unless a test deliberately wants an
        # ineligible user (Test 11).
        _counter[0] += 1
        n = _counter[0]
        password_hash = 'x' * 60 if has_password else None
        cur.execute('''
            INSERT INTO "Users"
                ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID",
                 "IsActive", "EmailVerified", "AccountStatus", "PasswordHash")
            VALUES (%s, %s, 'Researcher', %s, %s, %s, %s, %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-NOTIF2TEST{n:03d}", tenant_id,
              is_active, email_verified, account_status, password_hash))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def create_campaign(status='active', closes_at=None, closed_at=None, archived_at=None):
        closes_at = closes_at or (datetime.now(dt_timezone.utc) + timedelta(days=10))
        cur.execute('''
            INSERT INTO "ReportCampaign"
                ("TenantID", "Title", "TargetYears", "OpensAt", "ClosesAt", "Status", "ClosedAt", "ArchivedAt")
            VALUES (1, %s, %s, NOW(), %s, %s, %s, %s)
            RETURNING "CampaignID"
        ''', (f"{MARKER} Campaign", [2025], closes_at, status, closed_at, archived_at))
        cid = cur.fetchone()[0]
        created_campaign_ids.append(cid)
        conn.commit()
        return cid

    def notif_row(user_id, ntype, campaign_id=None):
        if campaign_id is not None:
            cur.execute(
                '''SELECT "NotificationID", "ExpiresAt", "Metadata" FROM "Notification"
                   WHERE "UserID" = %s AND "Type" = %s AND "Metadata"->>'campaign_id' = %s''',
                (user_id, ntype, str(campaign_id)),
            )
        else:
            cur.execute(
                'SELECT "NotificationID", "ExpiresAt", "Metadata" FROM "Notification" '
                'WHERE "UserID" = %s AND "Type" = %s',
                (user_id, ntype),
            )
        return cur.fetchall()

    now = datetime.now(dt_timezone.utc)

    # ------------------------------------------------------------------
    # Test 1: non-campaign type gets the default 30-day expiry.
    # ------------------------------------------------------------------
    u1 = create_user()
    notif.create_notification(cur, 1, u1, 'invitation_accepted', 'Welcome', 'msg')
    conn.commit()
    rows1 = notif_row(u1, 'invitation_accepted')
    expected1 = now + timedelta(days=30)
    t1_pass = (
        len(rows1) == 1
        and abs((rows1[0][1] - expected1).total_seconds()) < 30
    )
    results['1_default_30_day_expiry'] = t1_pass
    print(f"\nTest 1 (default 30d expiry): expires_at={rows1[0][1] if rows1 else None} "
          f"expected~={expected1} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: campaign_* type for a still-active campaign -> ExpiresAt ==
    # the campaign's own ClosesAt (not the 30-day default).
    # ------------------------------------------------------------------
    u2 = create_user()
    closes_at2 = now + timedelta(days=5)
    camp2 = create_campaign(status='active', closes_at=closes_at2)
    notif.create_notification(cur, 1, u2, 'campaign_open', 'Open', 'msg', campaign_id=camp2)
    conn.commit()
    rows2 = notif_row(u2, 'campaign_open', camp2)
    t2_pass = len(rows2) == 1 and abs((rows2[0][1] - closes_at2).total_seconds()) < 5
    results['2_active_campaign_expiry_is_closes_at'] = t2_pass
    print(f"\nTest 2 (active campaign -> ClosesAt): expires_at={rows2[0][1] if rows2 else None} "
          f"closes_at={closes_at2} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: campaign_* type for an ALREADY-CLOSED campaign -> ExpiresAt
    # == the campaign's ClosedAt, not 30 days out, not ClosesAt either
    # (ClosesAt gets overwritten to NOW() by campaign_close() in real
    # usage, but this fixture sets them to deliberately different values
    # to prove ClosedAt, not ClosesAt, wins).
    # ------------------------------------------------------------------
    u3 = create_user()
    closed_at3 = now - timedelta(days=2)
    stale_closes_at3 = now + timedelta(days=99)  # deliberately far off, must NOT be used
    camp3 = create_campaign(status='closed', closes_at=stale_closes_at3, closed_at=closed_at3)
    notif.create_notification(cur, 1, u3, 'campaign_reminder', 'Reminder', 'msg', campaign_id=camp3)
    conn.commit()
    rows3 = notif_row(u3, 'campaign_reminder', camp3)
    t3_pass = len(rows3) == 1 and abs((rows3[0][1] - closed_at3).total_seconds()) < 5
    results['3_closed_campaign_expiry_is_closed_at'] = t3_pass
    print(f"\nTest 3 (closed campaign -> ClosedAt): expires_at={rows3[0][1] if rows3 else None} "
          f"closed_at={closed_at3} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: dedupe -- two create_notification() calls for the same
    # (UserID, Type, campaign_id) insert exactly one row.
    # ------------------------------------------------------------------
    u4 = create_user()
    camp4 = create_campaign(status='active')
    notif.create_notification(cur, 1, u4, 'campaign_final', 'Final', 'msg1', campaign_id=camp4)
    notif.create_notification(cur, 1, u4, 'campaign_final', 'Final (dup)', 'msg2', campaign_id=camp4)
    conn.commit()
    rows4 = notif_row(u4, 'campaign_final', camp4)
    t4_pass = len(rows4) == 1
    results['4_dedupe_same_user_type_campaign_inserts_once'] = t4_pass
    print(f"\nTest 4 (dedupe): row_count={len(rows4)} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: expire_campaign_notifications() expires EVERY recipient's
    # live campaign_* rows for that campaign, leaves other campaigns alone.
    # ------------------------------------------------------------------
    u5a, u5b = create_user(), create_user()
    camp5 = create_campaign(status='active')
    other_camp5 = create_campaign(status='active')
    notif.create_notification(cur, 1, u5a, 'campaign_open', 'Open', 'msg', campaign_id=camp5)
    notif.create_notification(cur, 1, u5b, 'campaign_open', 'Open', 'msg', campaign_id=camp5)
    notif.create_notification(cur, 1, u5a, 'campaign_open', 'Open', 'msg', campaign_id=other_camp5)
    conn.commit()
    notif.expire_campaign_notifications(cur, camp5)
    conn.commit()
    r5a = notif_row(u5a, 'campaign_open', camp5)[0]
    r5b = notif_row(u5b, 'campaign_open', camp5)[0]
    r5_other = notif_row(u5a, 'campaign_open', other_camp5)[0]
    t5_pass = (
        r5a[1] <= now + timedelta(seconds=5) and r5b[1] <= now + timedelta(seconds=5)
        and r5_other[1] > now + timedelta(days=1)  # untouched, still far in the future
    )
    results['5_expire_campaign_notifications_scopes_to_campaign_all_recipients'] = t5_pass
    print(f"\nTest 5 (expire_campaign_notifications): a={r5a[1]} b={r5b[1]} other={r5_other[1]} "
          f"-> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: expire_user_campaign_notifications() scopes to ONE user --
    # a sibling recipient of the same still-active campaign is untouched.
    # ------------------------------------------------------------------
    u6a, u6b = create_user(), create_user()
    camp6 = create_campaign(status='active')
    notif.create_notification(cur, 1, u6a, 'campaign_reminder', 'Reminder', 'msg', campaign_id=camp6)
    notif.create_notification(cur, 1, u6b, 'campaign_reminder', 'Reminder', 'msg', campaign_id=camp6)
    conn.commit()
    notif.expire_user_campaign_notifications(cur, u6a, camp6)
    conn.commit()
    r6a = notif_row(u6a, 'campaign_reminder', camp6)[0]
    r6b = notif_row(u6b, 'campaign_reminder', camp6)[0]
    t6_pass = r6a[1] <= now + timedelta(seconds=5) and r6b[1] > now + timedelta(days=1)
    results['6_expire_user_campaign_notifications_scopes_to_one_user'] = t6_pass
    print(f"\nTest 6 (expire_user_campaign_notifications): a={r6a[1]} b={r6b[1]} -> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: expire_actionable_notification() expires every row of the
    # given Type whose Metadata[key] matches, regardless of recipient --
    # mirrors paper_submission.created fanning out to multiple holders.
    # ------------------------------------------------------------------
    u7a, u7b = create_user(), create_user()
    notif.create_notification(cur, 1, u7a, 'paper_submission.created', 'New', 'msg',
                               metadata={'submissionId': 424242})
    notif.create_notification(cur, 1, u7b, 'paper_submission.created', 'New', 'msg',
                               metadata={'submissionId': 424242})
    notif.create_notification(cur, 1, u7a, 'paper_submission.created', 'New', 'msg',
                               metadata={'submissionId': 999999})  # different submission, must survive
    conn.commit()
    notif.expire_actionable_notification(cur, 'paper_submission.created', 'submissionId', 424242)
    conn.commit()
    def _meta(r):
        m = r[2]
        return json.loads(m) if isinstance(m, str) else m

    r7a = notif_row(u7a, 'paper_submission.created')
    r7a_this = next(r for r in r7a if _meta(r).get('submissionId') == 424242)
    r7a_other = next(r for r in r7a if _meta(r).get('submissionId') == 999999)
    r7b = notif_row(u7b, 'paper_submission.created')[0]
    t7_pass = (
        r7a_this[1] <= now + timedelta(seconds=5)
        and r7b[1] <= now + timedelta(seconds=5)
        and r7a_other[1] > now + timedelta(days=1)
    )
    results['7_expire_actionable_notification_matches_by_metadata_key_all_recipients'] = t7_pass
    print(f"\nTest 7 (expire_actionable_notification): matched_a={r7a_this[1]} matched_b={r7b[1]} "
          f"unrelated={r7a_other[1]} -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: target_url validation -- rejects a non-leading-slash path
    # and a protocol-relative "//" path; accepts a real internal path.
    # ------------------------------------------------------------------
    u8 = create_user()
    t8_rejected_bare = False
    t8_rejected_protocol_relative = False
    try:
        notif.create_notification(cur, 1, u8, 'invitation_accepted', 't', 'm', target_url='me')
    except ValueError:
        t8_rejected_bare = True
    try:
        notif.create_notification(cur, 1, u8, 'invitation_accepted', 't', 'm', target_url='//evil.example.com')
    except ValueError:
        t8_rejected_protocol_relative = True
    notif.create_notification(cur, 1, u8, 'invitation_accepted', 't', 'm', target_url='/me')
    conn.commit()
    cur.execute('SELECT "Metadata" FROM "Notification" WHERE "UserID" = %s AND "Type" = %s '
                'ORDER BY "NotificationID" DESC LIMIT 1', (u8, 'invitation_accepted'))
    meta8 = cur.fetchone()[0]
    meta8 = json.loads(meta8) if isinstance(meta8, str) else meta8
    t8_pass = t8_rejected_bare and t8_rejected_protocol_relative and meta8.get('target_url') == '/me'
    results['8_target_url_validation'] = t8_pass
    print(f"\nTest 8 (target_url validation): rejected_bare={t8_rejected_bare} "
          f"rejected_protocol_relative={t8_rejected_protocol_relative} accepted_meta={meta8} "
          f"-> {'PASS' if t8_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Test 9: list_notifications excludes expired rows (ExpiresAt in the
    # past) and includes a NULL-ExpiresAt row and a future one; unread
    # count matches the same filter.
    # ------------------------------------------------------------------
    u9 = create_user()
    notif.create_notification(cur, 1, u9, 'invitation_accepted', 'Future', 'msg')  # ~30d out
    cur.execute(
        'INSERT INTO "Notification" ("TenantID","UserID","Type","Title","Message","ExpiresAt") '
        "VALUES (1, %s, 'custom', 'NullExpiry', 'msg', NULL)", (u9,),
    )
    cur.execute(
        'INSERT INTO "Notification" ("TenantID","UserID","Type","Title","Message","ExpiresAt") '
        "VALUES (1, %s, 'custom', 'Expired', 'msg', NOW() - INTERVAL '1 day')", (u9,),
    )
    conn.commit()

    rf = RequestFactory()
    req9 = make_request(rf, '/api/auth/notifications/', FakeUser(u9, 1))
    resp9 = views.list_notifications(req9)
    titles9 = {n['Title'] for n in resp9.data['notifications']}
    t9_pass = (
        'Future' in titles9 and 'NullExpiry' in titles9 and 'Expired' not in titles9
        and resp9.data['unread_count'] == 2
    )
    results['9_list_notifications_excludes_expired'] = t9_pass
    print(f"\nTest 9 (list_notifications expiry filter): titles={titles9} "
          f"unread_count={resp9.data['unread_count']} -> {'PASS' if t9_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 10: purge_expired_notifications -- dry-run deletes nothing;
    # --apply deletes only rows expired more than --older-than-days ago,
    # scoped by --tenant-id, leaving a not-yet-90-days-expired row intact.
    # ------------------------------------------------------------------
    u10 = create_user()
    cur.execute(
        'INSERT INTO "Notification" ("TenantID","UserID","Type","Title","Message","ExpiresAt") '
        "VALUES (1, %s, 'custom', 'OldExpired', 'msg', NOW() - INTERVAL '100 days') RETURNING \"NotificationID\"",
        (u10,),
    )
    old_id = cur.fetchone()[0]
    cur.execute(
        'INSERT INTO "Notification" ("TenantID","UserID","Type","Title","Message","ExpiresAt") '
        "VALUES (1, %s, 'custom', 'RecentlyExpired', 'msg', NOW() - INTERVAL '10 days') RETURNING \"NotificationID\"",
        (u10,),
    )
    recent_id = cur.fetchone()[0]
    conn.commit()

    out_dry = StringIO()
    call_command('purge_expired_notifications', '--tenant-id', '1', stdout=out_dry)
    cur.execute('SELECT 1 FROM "Notification" WHERE "NotificationID" = %s', (old_id,))
    survives_dry_run = cur.fetchone() is not None

    out_apply = StringIO()
    call_command('purge_expired_notifications', '--tenant-id', '1', '--apply', stdout=out_apply)
    cur.execute('SELECT "NotificationID" FROM "Notification" WHERE "NotificationID" IN (%s, %s)',
                (old_id, recent_id))
    remaining = {r[0] for r in cur.fetchall()}

    t10_pass = (
        survives_dry_run
        and old_id not in remaining      # >90 days expired -> purged
        and recent_id in remaining       # only 10 days expired -> kept
    )
    results['10_purge_expired_notifications_dry_run_then_apply'] = t10_pass
    print(f"\nTest 10 (purge dry-run then apply): survives_dry_run={survives_dry_run} "
          f"remaining={remaining} (old_id={old_id} should be gone, recent_id={recent_id} should remain) "
          f"-> {'PASS' if t10_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Test 11: recipient eligibility is IsActive + EmailVerified + a set
    # password -- exactly "can actually log in" per accounts.views.login()
    # (confirmed by reading it: it checks user.password/check_password(),
    # is_active, email_verified, and nothing else -- no other AllowAny view
    # issues a JWT, so there's no passwordless/SSO path to account for) --
    # and NEVER "AccountStatus", which login() never reads at all.
    # Production (TenantID 1) has real log-in-capable accounts at
    # AccountStatus values other than 'Active' (confirmed distribution:
    # Pending=102, Active=4, PendingProfile=1, all IsActive=TRUE), AND a
    # real account with IsActive=TRUE, EmailVerified=TRUE but
    # PasswordHash IS NULL that can NOT log in (e.g. invited but never
    # finished setting a password). Exercise all of it: the three
    # AccountStatus values, IsActive/EmailVerified combinations that
    # should and shouldn't qualify, AND the PasswordHash-NULL case, to
    # prove AccountStatus has zero effect and PasswordHash IS NOT NULL is
    # a hard requirement on both can_receive_notifications() and
    # create_notification()'s own guard.
    # ------------------------------------------------------------------
    u11_pending = create_user(account_status='Pending')                       # IsActive+Verified+pw -> True
    u11_active = create_user(account_status='Active')                        # IsActive+Verified+pw -> True
    u11_pending_profile = create_user(account_status='PendingProfile')       # IsActive+Verified+pw -> True
    u11_inactive = create_user(account_status='Active', is_active=False)      # gated by IsActive
    u11_unverified = create_user(account_status='Active', email_verified=False)  # gated by EmailVerified
    u11_no_password = create_user(account_status='Active', has_password=False)   # gated by PasswordHash
    conn.commit()

    eligible_checks = {
        'pending_status_eligible': can_receive_notifications(cur, u11_pending) is True,
        'active_status_eligible': can_receive_notifications(cur, u11_active) is True,
        'pending_profile_status_eligible': can_receive_notifications(cur, u11_pending_profile) is True,
        'inactive_ineligible_despite_active_status': can_receive_notifications(cur, u11_inactive) is False,
        'unverified_ineligible_despite_active_status': can_receive_notifications(cur, u11_unverified) is False,
        'no_password_ineligible_despite_active_and_verified': (
            can_receive_notifications(cur, u11_no_password) is False
        ),
    }

    # create_notification() must mirror the same guard: a write for an
    # ineligible user is a silent no-op, never an exception.
    notif.create_notification(cur, 1, u11_pending_profile, 'invitation_accepted', 't', 'm')
    notif.create_notification(cur, 1, u11_inactive, 'invitation_accepted', 't', 'm')
    notif.create_notification(cur, 1, u11_no_password, 'invitation_accepted', 't', 'm')
    conn.commit()
    eligible_checks['create_notification_writes_for_pending_profile'] = (
        len(notif_row(u11_pending_profile, 'invitation_accepted')) == 1
    )
    eligible_checks['create_notification_noops_for_inactive'] = (
        len(notif_row(u11_inactive, 'invitation_accepted')) == 0
    )
    eligible_checks['create_notification_noops_for_no_password'] = (
        len(notif_row(u11_no_password, 'invitation_accepted')) == 0
    )

    t11_pass = all(eligible_checks.values())
    results['11_recipient_eligibility_is_isactive_emailverified_and_password_not_accountstatus'] = t11_pass
    print(f"\nTest 11 (eligibility ignores AccountStatus): {eligible_checks} -> {'PASS' if t11_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 12: create_notification() must still work -- and still dedupe,
    # via its own pre-insert check -- when uniq_notif_campaign_dedupe is
    # ABSENT (the migration skips creating it on legacy-duplicate data; see
    # that file's DO block). An inference-target ON CONFLICT would raise
    # "no unique or exclusion constraint matching" here; the target-less
    # ON CONFLICT DO NOTHING must not.
    # ------------------------------------------------------------------
    cur.execute('DROP INDEX IF EXISTS uniq_notif_campaign_dedupe')
    conn.commit()
    t12_pass = False
    t12_error = None
    try:
        u12 = create_user()
        camp12 = create_campaign(status='active')
        notif.create_notification(cur, 1, u12, 'campaign_open', 'Open', 'msg1', campaign_id=camp12)
        notif.create_notification(cur, 1, u12, 'campaign_open', 'Open (dup)', 'msg2', campaign_id=camp12)
        conn.commit()
        rows12 = notif_row(u12, 'campaign_open', camp12)
        t12_pass = len(rows12) == 1
    except Exception as exc:
        conn.rollback()
        t12_error = repr(exc)
    finally:
        # Restore the index exactly as the migration defines it, so later
        # runs of this file (and other test files) see it present again.
        cur.execute('''
            CREATE UNIQUE INDEX IF NOT EXISTS uniq_notif_campaign_dedupe
                ON "Notification" ("UserID", "Type", (("Metadata"->>'campaign_id')::int))
                WHERE "Type" IN ('campaign_open', 'campaign_reminder', 'campaign_final')
        ''')
        conn.commit()
    results['12_create_notification_works_and_dedupes_without_the_unique_index'] = t12_pass
    print(f"\nTest 12 (dedupe index absent): row_count_matches=1 -> {'PASS' if t12_pass else 'FAIL'} "
          f"error={t12_error}")

    # ------------------------------------------------------------------
    # Test 13 (regression -- raw-cursor jsonb-as-str footgun,
    # json_utils.as_json()): list_notifications()'s "Metadata" field must
    # be a real dict in the actual DRF response, not a JSON-encoded
    # string -- the exact bug that silently broke the target_url deep
    # link (notifications.component.ts's `n.Metadata?.target_url` is
    # always undefined on a string).
    # ------------------------------------------------------------------
    u13 = create_user()
    notif.create_notification(cur, 1, u13, 'invitation_accepted', 'Deep link', 'msg', target_url='/me')
    conn.commit()
    req13 = make_request(rf, '/api/auth/notifications/', FakeUser(u13, 1))
    resp13 = views.list_notifications(req13)
    row13 = next((n for n in resp13.data['notifications'] if n['Title'] == 'Deep link'), None)
    t13_pass = (
        row13 is not None and isinstance(row13['Metadata'], dict)
        and row13['Metadata'].get('target_url') == '/me'
    )
    results['13_list_notifications_metadata_is_a_real_dict'] = t13_pass
    print(f"\nTest 13 (list_notifications Metadata is a real dict): "
          f"metadata={row13['Metadata'] if row13 else None!r} -> {'PASS' if t13_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Cleanup.
    # ------------------------------------------------------------------
    print("\n=== Cleanup ===")
    if created_user_ids:
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    if created_campaign_ids:
        cur.execute('DELETE FROM "ReportSubmission" WHERE "CampaignID" = ANY(%s)', (created_campaign_ids,))
        cur.execute('DELETE FROM "ReportCampaign" WHERE "CampaignID" = ANY(%s)', (created_campaign_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()

    # Marker-based safety sweep.
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = [r[0] for r in cur.fetchall()]
    if leftover_users:
        print(f"Leftover-sweep found {len(leftover_users)} marker-matched orphan users: {leftover_users}")
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (leftover_users,))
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
