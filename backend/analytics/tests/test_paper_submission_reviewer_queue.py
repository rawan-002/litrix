# Phase 3.3 -- Backend Slice 3, Section B: reviewer queue + researcher
# view. Real-DB tests against ::1:5433/litrix_mt_test for
# paper_submission_views.py's submissions_list_create()/get_submission()
# + paper_submission_service.py's list_submissions_for_reviewer()/
# get_submission_for_user()/get_decision_info().
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_paper_submission_reviewer_queue.py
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
from analytics import affiliation_auto_verify  # noqa: E402

# Phase 3.6, Slice 2: approve_submission() now also schedules a background
# affiliation-verify subprocess on_commit for every approval. Disabled for
# this whole script's run (same reasoning as the sibling Phase 3.3 test
# files' own identical monkeypatch) -- this file is about the reviewer
# queue, not that trigger.
affiliation_auto_verify.trigger_verify_for_paper = lambda paper_id: None

TABLES =["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "PaperMetadataJob",
          "PaperSubmission", "PaperSubmissionReview",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-RQ]"
MARKER_DOI_PREFIX = "10.9999/test-rq-"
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


def make_get_request(rf, url, params, user):
    req = rf.get(url, params)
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
    # Fixture helpers (same conventions as the sibling Slice 1/2 files).
    # ------------------------------------------------------------------
    def create_user(tenant_id, permissions=()):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-RQTEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        return uid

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

    def list_reviewer(user, status=None, limit=50, offset=0):
        params = {}
        if status:
            params['status'] = status
        if limit != 50:
            params['limit'] = str(limit)
        if offset:
            params['offset'] = str(offset)
        params['role'] = 'reviewer'
        req = make_get_request(rf, '/api/paper-submissions/', params, user)
        return views.submissions_list_create(req)

    def get_detail(submission_id, user):
        req = make_get_request(rf, f'/api/paper-submissions/{submission_id}/', {}, user)
        return views.get_submission(req, submission_id)

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: a holder of approve_paper_submissions sees ALL active
    # submissions (PENDING_REVIEW + REVIEWER_UNASSIGNED) in their own
    # tenant -- including ones where they are NOT the resolved reviewer,
    # and REVIEWER_UNASSIGNED rows that have no resolved reviewer at
    # all -- oldest first, with no duplicates, and NEVER another
    # tenant's rows.
    # ------------------------------------------------------------------
    holder1 = create_user(tenant_a, permissions=(PERM,))
    researcher1a, reviewer1a = make_researcher_reviewer_pair(tenant_a)   # holder is NOT this reviewer
    resp1a = submit(researcher1a, tenant_a, f"{MARKER_DOI_PREFIX}t1a", f"{MARKER} T1a")
    # A researcher with no department at all -> REVIEWER_UNASSIGNED, no resolved reviewer.
    researcher1b = create_user(tenant_a)
    resp1b = submit(researcher1b, tenant_a, f"{MARKER_DOI_PREFIX}t1b", f"{MARKER} T1b")
    # A submission in the OTHER tenant -- must never appear for holder1.
    researcher1c, reviewer1c = make_researcher_reviewer_pair(tenant_b)
    submit(researcher1c, tenant_b, f"{MARKER_DOI_PREFIX}t1c", f"{MARKER} T1c")

    resp_q1 = list_reviewer(FakeUser(holder1, tenant_a, permissions=(PERM,)))
    q1_ids = [r['submissionId'] for r in resp_q1.data['results']]
    q1_statuses = {r['submissionId']: r['status'] for r in resp_q1.data['results']}
    sub1a_id = resp1a.data['submissionId']
    sub1b_id = resp1b.data['submissionId']

    t1_pass = (
        resp_q1.status_code == 200
        and sub1a_id in q1_ids and sub1b_id in q1_ids
        and q1_statuses.get(sub1b_id) == svc.STATUS_REVIEWER_UNASSIGNED
        and len(q1_ids) == len(set(q1_ids))  # no duplicates
        and q1_ids.index(sub1a_id) < q1_ids.index(sub1b_id)  # oldest (sub1a, created first) first
    )
    results['1_holder_sees_all_active_in_tenant_oldest_first_no_dupes'] = t1_pass
    print(f"\nTest 1 (holder sees all active, tenant-wide, oldest first): status={resp_q1.status_code} "
          f"ids={q1_ids} statuses={q1_statuses} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: a NON-holder (plain resolved reviewer) sees ONLY their own
    # resolved-reviewer rows -- unchanged pre-Slice-3 behavior -- never
    # another reviewer's rows, never the REVIEWER_UNASSIGNED row they
    # are not resolved for.
    # ------------------------------------------------------------------
    resp_q2 = list_reviewer(FakeUser(reviewer1a, tenant_a))
    q2_ids = [r['submissionId'] for r in resp_q2.data['results']]

    t2_pass = (
        resp_q2.status_code == 200
        and sub1a_id in q2_ids  # reviewer1a IS resolved for this one
        and sub1b_id not in q2_ids  # reviewer1a is NOT resolved for this one (REVIEWER_UNASSIGNED)
    )
    results['2_non_holder_sees_only_own_resolved_rows'] = t2_pass
    print(f"\nTest 2 (non-holder sees only own resolved rows): status={resp_q2.status_code} "
          f"ids={q2_ids} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: pagination is stable for the holder's tenant-wide query --
    # limit=1 returns exactly 1, and offset=1 returns the NEXT row, not
    # a repeat of the first.
    # ------------------------------------------------------------------
    resp_q3_page1 = list_reviewer(FakeUser(holder1, tenant_a, permissions=(PERM,)), limit=1, offset=0)
    resp_q3_page2 = list_reviewer(FakeUser(holder1, tenant_a, permissions=(PERM,)), limit=1, offset=1)
    page1_ids = [r['submissionId'] for r in resp_q3_page1.data['results']]
    page2_ids = [r['submissionId'] for r in resp_q3_page2.data['results']]

    t3_pass = (
        len(page1_ids) == 1 and len(page2_ids) == 1 and page1_ids != page2_ids
        and page1_ids[0] == sub1a_id  # oldest first, same order as Test 1
    )
    results['3_pagination_stable_for_tenant_wide_queue'] = t3_pass
    print(f"\nTest 3 (pagination): page1={page1_ids} page2={page2_ids} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: ?status= filters to decided history, for both roles, on
    # top of the same tenant-wide-vs-own-resolved visibility rule.
    # ------------------------------------------------------------------
    req = make_request(rf, f'/api/paper-submissions/{sub1a_id}/approve/', {}, FakeUser(reviewer1a, tenant_a))
    resp_approve4 = views.approve_submission(req, sub1a_id)
    paper4_id = resp_approve4.data.get('createdPaperId')
    if paper4_id:
        created_paper_ids.append(paper4_id)

    resp_q4_holder = list_reviewer(FakeUser(holder1, tenant_a, permissions=(PERM,)), status='APPROVED')
    resp_q4_nonholder = list_reviewer(FakeUser(reviewer1a, tenant_a), status='APPROVED')
    q4_holder_ids = [r['submissionId'] for r in resp_q4_holder.data['results']]
    q4_nonholder_ids = [r['submissionId'] for r in resp_q4_nonholder.data['results']]

    t4_pass = (
        resp_approve4.status_code == 200
        and sub1a_id in q4_holder_ids and sub1b_id not in q4_holder_ids  # still PENDING/UNASSIGNED, excluded
        and sub1a_id in q4_nonholder_ids
    )
    results['4_status_filter_decided_history_both_roles'] = t4_pass
    print(f"\nTest 4 (?status= decided history): holder_ids={q4_holder_ids} "
          f"nonholder_ids={q4_nonholder_ids} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: an invalid ?status= value is rejected, not silently ignored.
    # ------------------------------------------------------------------
    resp5 = list_reviewer(FakeUser(holder1, tenant_a, permissions=(PERM,)), status='NOT_A_REAL_STATUS')
    t5_pass = resp5.status_code == 400 and resp5.data.get('error') == 'invalid_status'
    results['5_invalid_status_value_rejected'] = t5_pass
    print(f"\nTest 5 (invalid ?status=): status={resp5.status_code} error={resp5.data.get('error')} "
          f"-> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: decision info appears in the detail response only AFTER
    # approve/reject -- None before, populated after -- and NEVER
    # exposes the reviewer's identity to the submitting researcher,
    # while the reviewer-side viewer (resolved reviewer OR a permission
    # holder) DOES see the resolved reviewerUserId.
    # ------------------------------------------------------------------
    # sub1a was approved above (Test 4) -- check its detail now.
    detail6_researcher = get_detail(sub1a_id, FakeUser(researcher1a, tenant_a))
    detail6_reviewer = get_detail(sub1a_id, FakeUser(reviewer1a, tenant_a))
    detail6_holder = get_detail(sub1a_id, FakeUser(holder1, tenant_a, permissions=(PERM,)))

    t6_pass = (
        detail6_researcher.status_code == 200
        and detail6_researcher.data.get('reviewerUserId') is None  # hidden from the researcher
        and detail6_researcher.data.get('decision', {}).get('decision') == 'APPROVED'
        and detail6_researcher.data.get('decision', {}).get('decisionCapacity') == 'REVIEWER'
        and detail6_reviewer.data.get('reviewerUserId') == reviewer1a  # visible to the reviewer-side viewer
        and detail6_holder.data.get('reviewerUserId') == reviewer1a  # visible to a permission holder too
    )
    results['6_decision_info_appears_after_decision_reviewer_identity_hidden_from_researcher'] = t6_pass
    print(f"\nTest 6 (decision info + reviewer-identity hiding): "
          f"researcher_sees_reviewerUserId={detail6_researcher.data.get('reviewerUserId')} "
          f"researcher_decision={detail6_researcher.data.get('decision')} "
          f"reviewer_sees_reviewerUserId={detail6_reviewer.data.get('reviewerUserId')} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")

    # Before any decision (sub1b, still REVIEWER_UNASSIGNED) -- decision must be None.
    detail6b = get_detail(sub1b_id, FakeUser(holder1, tenant_a, permissions=(PERM,)))
    t6b_pass = detail6b.status_code == 200 and detail6b.data.get('decision') is None
    results['6b_decision_info_is_none_before_any_decision'] = t6b_pass
    print(f"Test 6b (no decision yet): decision={detail6b.data.get('decision')} -> {'PASS' if t6b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: get_submission_for_user() lets a permission holder open
    # the detail of ANY submission in their tenant, even one they are
    # NOT the resolved reviewer for -- the gap this phase's own queue
    # feature would otherwise introduce (visible in the LIST, 404 on
    # OPEN). Checked on sub1b (REVIEWER_UNASSIGNED, holder1 never
    # resolved for it).
    # ------------------------------------------------------------------
    detail7 = get_detail(sub1b_id, FakeUser(holder1, tenant_a, permissions=(PERM,)))
    t7_pass = detail7.status_code == 200 and detail7.data.get('submissionId') == sub1b_id
    results['7_permission_holder_can_open_any_tenant_submission_detail'] = t7_pass
    print(f"\nTest 7 (holder opens a submission they are not resolved for): "
          f"status={detail7.status_code} -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: cross-tenant isolation holds for BOTH the queue list and
    # the detail view -- a tenant_a holder can never see or open a
    # tenant_b submission.
    # ------------------------------------------------------------------
    researcher8, reviewer8 = make_researcher_reviewer_pair(tenant_b)
    resp8_sub = submit(researcher8, tenant_b, f"{MARKER_DOI_PREFIX}t8", f"{MARKER} T8")
    sub8_id = resp8_sub.data['submissionId']
    resp_q8 = list_reviewer(FakeUser(holder1, tenant_a, permissions=(PERM,)))
    q8_ids = [r['submissionId'] for r in resp_q8.data['results']]
    detail8 = get_detail(sub8_id, FakeUser(holder1, tenant_a, permissions=(PERM,)))

    t8_pass = sub8_id not in q8_ids and detail8.status_code == 404
    results['8_cross_tenant_isolation_holds_for_queue_and_detail'] = t8_pass
    print(f"\nTest 8 (cross-tenant holder never sees/opens tenant_b submission): "
          f"in_queue={sub8_id in q8_ids} detail_status={detail8.status_code} -> {'PASS' if t8_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 9 (Section B.3): a NEW submission whose approval returned
    # paper_now_exists stays PENDING_REVIEW (the approval transaction
    # rolled back completely) -- the resolved reviewer must still be
    # able to REJECT it, e.g. with a reason pointing the researcher at
    # resubmitting as a CLAIM.
    # ------------------------------------------------------------------
    researcher9, reviewer9 = make_researcher_reviewer_pair(tenant_a)
    resp9_sub = submit(researcher9, tenant_a, f"{MARKER_DOI_PREFIX}t9", f"{MARKER} T9")
    sub9_id = resp9_sub.data['submissionId']
    # Someone else creates a real paper for this DOI before approval.
    race9_title = f"{MARKER} T9 raced-in paper"
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "DOI", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, %s, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, race9_title, race9_title.lower(), normalize_doi(f"{MARKER_DOI_PREFIX}t9")))
    race9_paper_id = cur.fetchone()[0]
    created_paper_ids.append(race9_paper_id)
    conn.commit()

    req = make_request(rf, f'/api/paper-submissions/{sub9_id}/approve/', {}, FakeUser(reviewer9, tenant_a))
    resp9_approve = views.approve_submission(req, sub9_id)
    cur.execute('SELECT "Status" FROM "PaperSubmission" WHERE "SubmissionID" = %s', (sub9_id,))
    status9_after_failed_approve = cur.fetchone()[0]

    req = make_request(rf, f'/api/paper-submissions/{sub9_id}/reject/', {"reason": "now exists, resubmit as claim"},
                        FakeUser(reviewer9, tenant_a))
    resp9_reject = views.reject_submission(req, sub9_id)
    cur.execute('SELECT "Status" FROM "PaperSubmission" WHERE "SubmissionID" = %s', (sub9_id,))
    status9_after_reject = cur.fetchone()[0]

    t9_pass = (
        resp9_approve.status_code == 409 and resp9_approve.data.get('error') == 'paper_now_exists'
        and status9_after_failed_approve == svc.STATUS_PENDING_REVIEW
        and resp9_reject.status_code == 200
        and status9_after_reject == svc.STATUS_REJECTED
    )
    results['9_reject_still_works_after_paper_now_exists_approval_failure'] = t9_pass
    print(f"\nTest 9 (reject after paper_now_exists): approve_status={resp9_approve.status_code} "
          f"status_after_failed_approve={status9_after_failed_approve} reject_status={resp9_reject.status_code} "
          f"status_after_reject={status9_after_reject} -> {'PASS' if t9_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order) -- same pattern as the
    # sibling Slice 1/2 test files.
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
    print(f"\nVERDICT: {'SLICE 3 SECTION B PASSED' if all_pass else 'SLICE 3 SECTION B FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
