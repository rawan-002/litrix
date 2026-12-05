# Phase 3.3 -- Backend Slice 4: in-app Notification writes for the Paper
# Submission & Approval workflow. Real-DB tests against
# ::1:5433/litrix_mt_test for paper_submission_notifications.py, wired
# through the real views (submissions_list_create / approve_submission /
# reject_submission) so transaction.on_commit()'s real timing is
# exercised, not simulated.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_paper_submission_notifications.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same
# Django bootstrap as the sibling Phase 3.2/3.3 test files.
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test` or
# `pytest`.
import os
import sys
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from analytics import paper_submission_views as views  # noqa: E402
from analytics import paper_submission_service as svc  # noqa: E402
from analytics import paper_submission_notifications as notifications  # noqa: E402

TABLES = ["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "PaperMetadataJob",
          "PaperSubmission", "PaperSubmissionReview", "Notification",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-NOTIF]"
MARKER_DOI_PREFIX = "10.9999/test-notif-"
PERM = "approve_paper_submissions"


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
    def __init__(self, user_id, tenant_id, permissions=()):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True
        self._permissions = set(permissions)

    def has_litrix_perm(self, perm):
        return perm in self._permissions


def make_request(rf, url, body, user, method='post'):
    fn = getattr(rf, method)
    req = fn(url, data=json.dumps(body), content_type='application/json')
    req.user = user
    return req


def main():
    conn = raw_conn()
    cur = conn.cursor()

    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 2')
    tenant_rows = cur.fetchall()
    if len(tenant_rows) < 2:
        print("FAIL: need >=2 Tenant rows")
        sys.exit(1)
    tenant_a, tenant_b = tenant_rows[0][0], tenant_rows[1][0]
    print(f"Using tenant_a={tenant_a}, tenant_b={tenant_b}")

    # approve_paper_submissions must already be granted to at least one
    # REAL role in tenant_a (Slice 1's migration granted it to
    # Admin/Dean/HoD on TenantID=1 -- confirmed earlier this session).
    # This test creates marker-prefixed USERS with that RoleID, never a
    # new Role/RolePermission row -- it reads this grant, never writes it.
    cur.execute(
        '''SELECT r."RoleID", r."Name" FROM "Role" r
           JOIN "RolePermission" rp ON rp."RoleID" = r."RoleID"
           JOIN "Permission" p ON p."PermissionID" = rp."PermissionID"
           WHERE r."TenantID" = %s AND p."Code" = %s
           ORDER BY r."RoleID" LIMIT 1''',
        (tenant_a, PERM),
    )
    holder_role_row = cur.fetchone()
    if not holder_role_row:
        print(f"FAIL: no role in tenant_a={tenant_a} holds {PERM} -- Slice 1's migration must be applied first")
        sys.exit(1)
    holder_role_id, holder_role_name = holder_role_row
    print(f"Using holder role: {holder_role_name} (RoleID={holder_role_id}) in tenant_a")

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_user_ids = []
    created_dept_ids = []
    created_job_ids = []
    created_submission_ids = []
    created_paper_ids = []
    created_run_ids = []
    results = {}
    _counter = [0]

    # ------------------------------------------------------------------
    # Fixture helpers (same conventions as the sibling Slice 1/2/3 files).
    # ------------------------------------------------------------------
    def create_user(tenant_id, role_id=None):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID", "RoleID",
                                  "IsActive", "EmailVerified", "PasswordHash")
            VALUES (%s, %s, 'Researcher', %s, %s, %s, TRUE, TRUE, 'x') RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-NOTIFTEST{n:03d}", tenant_id, role_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def make_holder(tenant_id):
        return create_user(tenant_id, role_id=holder_role_id)

    def make_researcher_reviewer_pair(tenant_id):
        researcher_id = create_user(tenant_id)
        reviewer_id = create_user(tenant_id)
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', (researcher_id,))
        cur.execute('''
            INSERT INTO "Department" ("DepartmentName", "TenantID", "HeadID")
            VALUES (%s, %s, %s) RETURNING "DepartmentID"
        ''', (f"{MARKER} Dept", tenant_id, reviewer_id))
        dept_id = cur.fetchone()[0]
        created_dept_ids.append(dept_id)
        cur.execute('''
            INSERT INTO "Works_In" ("UserID", "DepartmentID", "StartDate", "IsCurrentPosition")
            VALUES (%s, %s, '2024-01-01', TRUE)
        ''', (researcher_id, dept_id))
        conn.commit()
        return researcher_id, reviewer_id

    def make_payload(doi, title):
        return {
            "paper_title": title, "journal": None, "issn": None, "publisher": None,
            "year": 2024, "doi": doi, "type": "journal-article",
            "authors": [{"name": "A. Author", "orcid": None, "affiliation": None}],
            "abstract": "An abstract.",
            "field_sources": {"paper_title": "CrossRef", "year": "CrossRef", "doi": "CrossRef"},
            "source": "CrossRef",
        }

    def create_succeeded_job(tenant_id, user_id, raw_doi, title):
        normalized_doi = normalize_doi(raw_doi)
        cur.execute('''
            INSERT INTO "PaperMetadataJob"
                ("TenantID", "RequestedByUserID", "Doi", "Status", "MaxAttempts",
                 "ResultPayload", "ProviderUsed", "CompletedAt")
            VALUES (%s, %s, %s, 'SUCCEEDED', 3, %s::jsonb, 'CrossRef', NOW())
            RETURNING "JobID"
        ''', (tenant_id, user_id, normalized_doi, json.dumps(make_payload(raw_doi, title))))
        job_id = cur.fetchone()[0]
        created_job_ids.append(job_id)
        conn.commit()
        return job_id

    def submit(researcher_id, tenant_id, raw_doi, title):
        job_id = create_succeeded_job(tenant_id, researcher_id, raw_doi, title)
        req = make_request(rf, '/api/paper-submissions/', {"jobId": job_id}, FakeUser(researcher_id, tenant_id))
        resp = views.submissions_list_create(req)
        if resp.status_code == 201:
            created_submission_ids.append(resp.data["submissionId"])
        return resp

    def notifications_for(user_id, ntype=None):
        if ntype:
            cur.execute('SELECT "NotificationID", "Type", "Title", "Message", "Metadata" '
                        'FROM "Notification" WHERE "UserID" = %s AND "Type" = %s', (user_id, ntype))
        else:
            cur.execute('SELECT "NotificationID", "Type", "Title", "Message", "Metadata" '
                        'FROM "Notification" WHERE "UserID" = %s', (user_id,))
        return cur.fetchall()

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: on a successful NEW submission, exactly the resolved
    # reviewer + every tenant holder get notified -- NOT the submitter,
    # NOT another tenant's holder, and never duplicated (the submitter
    # here is ALSO made a holder, to prove self-exclusion specifically
    # beats "is a holder").
    # ------------------------------------------------------------------
    researcher1, reviewer1 = make_researcher_reviewer_pair(tenant_a)
    cur.execute('UPDATE "Users" SET "RoleID" = %s WHERE "UserID" = %s', (holder_role_id, researcher1))
    conn.commit()
    holder1a = make_holder(tenant_a)
    holder1b = make_holder(tenant_a)
    other_tenant_holder = make_holder(tenant_b)

    resp1 = submit(researcher1, tenant_a, f"{MARKER_DOI_PREFIX}t1", f"{MARKER} T1")
    sub1_id = resp1.data["submissionId"] if resp1.status_code == 201 else None

    notified1_reviewer = notifications_for(reviewer1, notifications.TYPE_SUBMISSION_CREATED)
    notified1_holder_a = notifications_for(holder1a, notifications.TYPE_SUBMISSION_CREATED)
    notified1_holder_b = notifications_for(holder1b, notifications.TYPE_SUBMISSION_CREATED)
    notified1_researcher = notifications_for(researcher1, notifications.TYPE_SUBMISSION_CREATED)
    notified1_other_tenant = notifications_for(other_tenant_holder, notifications.TYPE_SUBMISSION_CREATED)

    t1_pass = (
        resp1.status_code == 201
        and len(notified1_reviewer) == 1 and len(notified1_holder_a) == 1 and len(notified1_holder_b) == 1
        and len(notified1_researcher) == 0  # never notifies the submitter, even though they're also a holder
        and len(notified1_other_tenant) == 0  # never another tenant
    )
    results['1_new_submission_notifies_reviewer_and_holders_not_submitter_not_other_tenant'] = t1_pass
    print(f"\nTest 1 (recipients correct): reviewer={len(notified1_reviewer)} holder_a={len(notified1_holder_a)} "
          f"holder_b={len(notified1_holder_b)} researcher={len(notified1_researcher)} "
          f"other_tenant={len(notified1_other_tenant)} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: REVIEWER_UNASSIGNED (no resolvable reviewer) -> holders
    # only, nothing crashes from a None reviewer_id.
    # ------------------------------------------------------------------
    researcher2 = create_user(tenant_a)  # no department at all -> REVIEWER_UNASSIGNED
    resp2 = submit(researcher2, tenant_a, f"{MARKER_DOI_PREFIX}t2", f"{MARKER} T2")
    sub2_id = resp2.data["submissionId"] if resp2.status_code == 201 else None
    notified2_holder_a = notifications_for(holder1a, notifications.TYPE_SUBMISSION_CREATED)
    notified2_holder_b = notifications_for(holder1b, notifications.TYPE_SUBMISSION_CREATED)

    t2_pass = (
        resp2.status_code == 201 and resp2.data.get("status") == svc.STATUS_REVIEWER_UNASSIGNED
        and len(notified2_holder_a) == 2 and len(notified2_holder_b) == 2  # one more each, from Test 1 + Test 2
    )
    results['2_reviewer_unassigned_notifies_holders_only'] = t2_pass
    print(f"\nTest 2 (REVIEWER_UNASSIGNED -> holders only): sub_status={resp2.data.get('status')} "
          f"holder_a_total={len(notified2_holder_a)} holder_b_total={len(notified2_holder_b)} "
          f"-> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: approving a submission notifies ONLY the researcher
    # (never the reviewer, never the holders) -- link/metadata present,
    # no reviewer identity anywhere in it.
    # ------------------------------------------------------------------
    researcher3, reviewer3 = make_researcher_reviewer_pair(tenant_a)
    resp3_sub = submit(researcher3, tenant_a, f"{MARKER_DOI_PREFIX}t3", f"{MARKER} T3")
    sub3_id = resp3_sub.data["submissionId"]
    req = make_request(rf, f'/api/paper-submissions/{sub3_id}/approve/', {}, FakeUser(reviewer3, tenant_a))
    # Phase 3.6, Slice 2: approve_submission() now also schedules a
    # background affiliation-verify subprocess on_commit -- patched out
    # here (this file is about notifications, not that trigger, which
    # has its own dedicated tests) so this run never spawns a real
    # subprocess against a fake test DOI.
    with patch.object(views, 'affiliation_auto_verify'):
        resp3 = views.approve_submission(req, sub3_id)
    paper3_id = resp3.data.get("createdPaperId")
    if paper3_id:
        created_paper_ids.append(paper3_id)

    notified3_researcher = notifications_for(researcher3, notifications.TYPE_SUBMISSION_APPROVED)
    notified3_reviewer = notifications_for(reviewer3, notifications.TYPE_SUBMISSION_APPROVED)
    metadata3 = notified3_researcher[0][4] if notified3_researcher else {}
    if isinstance(metadata3, str):
        metadata3 = json.loads(metadata3)

    t3_pass = (
        resp3.status_code == 200
        and len(notified3_researcher) == 1 and len(notified3_reviewer) == 0
        and metadata3.get("paperId") == paper3_id
        and str(reviewer3) not in json.dumps(notified3_researcher[0][2]) + json.dumps(notified3_researcher[0][3])
    )
    results['3_approval_notifies_only_researcher_no_reviewer_identity'] = t3_pass
    print(f"\nTest 3 (approve notifies only researcher): researcher_notifs={len(notified3_researcher)} "
          f"reviewer_notifs={len(notified3_reviewer)} metadata={metadata3} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: rejecting a submission notifies ONLY the researcher, with
    # the reason included.
    # ------------------------------------------------------------------
    researcher4, reviewer4 = make_researcher_reviewer_pair(tenant_a)
    resp4_sub = submit(researcher4, tenant_a, f"{MARKER_DOI_PREFIX}t4", f"{MARKER} T4")
    sub4_id = resp4_sub.data["submissionId"]
    reject_reason = "Wrong venue, please resubmit to the correct journal."
    req = make_request(rf, f'/api/paper-submissions/{sub4_id}/reject/', {"reason": reject_reason},
                        FakeUser(reviewer4, tenant_a))
    resp4 = views.reject_submission(req, sub4_id)

    notified4_researcher = notifications_for(researcher4, notifications.TYPE_SUBMISSION_REJECTED)
    notified4_reviewer = notifications_for(reviewer4, notifications.TYPE_SUBMISSION_REJECTED)
    message4 = notified4_researcher[0][3] if notified4_researcher else ""
    metadata4 = notified4_researcher[0][4] if notified4_researcher else {}
    if isinstance(metadata4, str):
        metadata4 = json.loads(metadata4)

    t4_pass = (
        resp4.status_code == 200
        and len(notified4_researcher) == 1 and len(notified4_reviewer) == 0
        and reject_reason in message4
        and metadata4.get("reason") == reject_reason
    )
    results['4_rejection_notifies_only_researcher_with_reason'] = t4_pass
    print(f"\nTest 4 (reject notifies only researcher, with reason): message={message4!r} "
          f"-> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: a notification INSERT failure never fails the submission
    # itself -- the whole point of transaction.on_commit() + this
    # module's own internal try/except. Simulated by patching
    # notifications.create_notification() (the Notifications Overhaul's
    # shared write path that replaced this module's own
    # now-removed _insert_notification()) to raise.
    # ------------------------------------------------------------------
    researcher5, reviewer5 = make_researcher_reviewer_pair(tenant_a)
    with patch.object(notifications, 'create_notification', side_effect=RuntimeError("DB is on fire")):
        resp5 = submit(researcher5, tenant_a, f"{MARKER_DOI_PREFIX}t5", f"{MARKER} T5")
    cur.execute('SELECT "SubmissionID" FROM "PaperSubmission" WHERE "SubmissionID" = %s',
                (resp5.data.get("submissionId"),))
    sub5_still_exists = cur.fetchone() is not None
    notified5_reviewer = notifications_for(reviewer5, notifications.TYPE_SUBMISSION_CREATED)

    t5_pass = (
        resp5.status_code == 201  # the HTTP response is UNAFFECTED by the notification failure
        and sub5_still_exists  # the submission really did commit
        and len(notified5_reviewer) == 0  # the failed notification attempt wrote nothing (its own txn rolled back)
    )
    results['5_notification_insert_failure_never_fails_the_submission'] = t5_pass
    print(f"\nTest 5 (notification failure simulated): status={resp5.status_code} "
          f"submission_exists={sub5_still_exists} reviewer_notified={len(notified5_reviewer)} "
          f"-> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: a submission attempt that ROLLS BACK (e.g. a validation
    # failure before any write) writes NO notification at all --
    # transaction.on_commit() is only ever registered on the SUCCESS
    # path, inside the same atomic block as the real write.
    # ------------------------------------------------------------------
    researcher6, reviewer6 = make_researcher_reviewer_pair(tenant_a)
    bogus_job_id = 99_999_999  # does not exist -> job_not_found, raised before any PaperSubmission write
    req = make_request(rf, '/api/paper-submissions/', {"jobId": bogus_job_id}, FakeUser(researcher6, tenant_a))
    resp6 = views.submissions_list_create(req)
    notified6_reviewer = notifications_for(reviewer6, notifications.TYPE_SUBMISSION_CREATED)

    t6_pass = resp6.status_code == 404 and resp6.data.get("error") == "job_not_found" and len(notified6_reviewer) == 0
    results['6_rolled_back_submission_writes_no_notification'] = t6_pass
    print(f"\nTest 6 (rollback -> no notification): status={resp6.status_code} "
          f"error={resp6.data.get('error')} reviewer_notified={len(notified6_reviewer)} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7 (Notifications Overhaul): approving a submission expires the
    # TYPE_SUBMISSION_CREATED "needs review" notice(s) that went out to the
    # reviewer/holders at submission time -- it's no longer actionable once
    # decided. Reuses Test 1's already-approved-equivalent fixtures isn't
    # possible (Test 1 never decides), so this drives its own submit+approve.
    # ------------------------------------------------------------------
    researcher7, reviewer7 = make_researcher_reviewer_pair(tenant_a)
    resp7_sub = submit(researcher7, tenant_a, f"{MARKER_DOI_PREFIX}t7", f"{MARKER} T7")
    sub7_id = resp7_sub.data["submissionId"]

    cur.execute(
        'SELECT "ExpiresAt" FROM "Notification" WHERE "UserID" = %s AND "Type" = %s',
        (reviewer7, notifications.TYPE_SUBMISSION_CREATED),
    )
    expires_before_decision = [r[0] for r in cur.fetchall()]

    req = make_request(rf, f'/api/paper-submissions/{sub7_id}/approve/', {}, FakeUser(reviewer7, tenant_a))
    with patch.object(views, 'affiliation_auto_verify'):
        resp7 = views.approve_submission(req, sub7_id)
    paper7_id = resp7.data.get("createdPaperId")
    if paper7_id:
        created_paper_ids.append(paper7_id)

    cur.execute(
        'SELECT "ExpiresAt" FROM "Notification" WHERE "UserID" = %s AND "Type" = %s',
        (reviewer7, notifications.TYPE_SUBMISSION_CREATED),
    )
    expires_after_decision = [r[0] for r in cur.fetchall()]

    t7_pass = (
        resp7.status_code == 200
        and len(expires_before_decision) == 1
        and len(expires_after_decision) == 1
        # Before the decision, the default 30-day expiry -- clearly in the
        # future and clearly NOT "now". After, it must have been pulled
        # forward to (approximately) now.
        and expires_after_decision[0] < expires_before_decision[0]
        and expires_after_decision[0] <= datetime.now(timezone.utc) + timedelta(seconds=5)
    )
    results['7_approved_decision_expires_the_reviewer_needs_review_notice'] = t7_pass
    print(f"\nTest 7 (approve expires reviewer's created-notice): before={expires_before_decision} "
          f"after={expires_after_decision} -> {'PASS' if t7_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order) -- same pattern as the
    # sibling Slice 1/2/3 test files, plus "Notification" rows for every
    # captured user.
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    created_submission_ids_unique = list(dict.fromkeys(created_submission_ids))
    if created_submission_ids_unique:
        cur.execute(
            '''SELECT "ImportRunID" FROM "ImportRun"
               WHERE "ConfigurationSnapshot"->>'submission_id' IN %s''',
            (tuple(str(s) for s in created_submission_ids_unique),),
        )
        created_run_ids.extend(r[0] for r in cur.fetchall())
    if created_user_ids:
        cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s)', (created_user_ids,))
        created_run_ids.extend(r[0] for r in cur.fetchall())
    created_run_ids_unique = list(dict.fromkeys(created_run_ids))

    if created_user_ids:
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    if created_run_ids_unique:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (created_run_ids_unique,))
    if created_paper_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids_unique:
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (created_run_ids_unique,))
    if created_submission_ids_unique:
        cur.execute('DELETE FROM "PaperSubmissionReview" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids_unique,))
        cur.execute('DELETE FROM "PaperSubmission" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids_unique,))
    if created_paper_ids:
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_job_ids:
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "JobID" = ANY(%s)', (created_job_ids,))
    if created_run_ids_unique:
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (created_run_ids_unique,))
    if created_user_ids:
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    if created_dept_ids:
        cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', (created_dept_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "AuditLog" WHERE "Action" LIKE \'paper_submission.%%\' '
                    'AND "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids_unique)} import runs, "
          f"{len(created_submission_ids_unique)} submissions, {len(created_job_ids)} jobs, "
          f"{len(created_user_ids)} users, {len(created_dept_ids)} departments.")

    # Marker-based safety sweep.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s OR "DOI" LIKE %s',
                (f'{MARKER}%', f'{MARKER_DOI_PREFIX}%'))
    leftover_papers = [r[0] for r in cur.fetchall()]
    if leftover_papers:
        print(f"Leftover-sweep found {len(leftover_papers)} marker-matched orphan papers: {leftover_papers}")
        cur.execute(
            'SELECT "SubmissionID" FROM "PaperSubmission" '
            'WHERE "CreatedPaperID" = ANY(%s) OR "ExistingPaperID" = ANY(%s)',
            (leftover_papers, leftover_papers),
        )
        orphan_subs = [r[0] for r in cur.fetchall()]
        if orphan_subs:
            cur.execute('DELETE FROM "PaperSubmissionReview" WHERE "SubmissionID" = ANY(%s)', (orphan_subs,))
            cur.execute('DELETE FROM "PaperSubmission" WHERE "SubmissionID" = ANY(%s)', (orphan_subs,))
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = [r[0] for r in cur.fetchall()]
    if leftover_users:
        print(f"Leftover-sweep found {len(leftover_users)} marker-matched orphan users: {leftover_users}")
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('SELECT "SubmissionID" FROM "PaperSubmission" WHERE "ResearcherUserID" = ANY(%s) '
                    'OR "ReviewerUserID" = ANY(%s)', (leftover_users, leftover_users))
        leftover_subs = [r[0] for r in cur.fetchall()]
        if leftover_subs:
            cur.execute('DELETE FROM "PaperSubmissionReview" WHERE "SubmissionID" = ANY(%s)', (leftover_subs,))
            cur.execute('DELETE FROM "PaperSubmission" WHERE "SubmissionID" = ANY(%s)', (leftover_subs,))
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "RequestedByUserID" = ANY(%s)', (leftover_users,))
        cur.execute(
            'DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" IN '
            '(SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s))',
            (leftover_users,),
        )
        cur.execute(
            'DELETE FROM "PaperImportRecord" WHERE "ImportRunID" IN '
            '(SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s))',
            (leftover_users,),
        )
        cur.execute('DELETE FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Department" WHERE "HeadID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (leftover_users,))
    conn.commit()

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER cleanup (all tables) ===")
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
    print(f"\nVERDICT: {'SLICE 4 PASSED' if all_pass else 'SLICE 4 FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
