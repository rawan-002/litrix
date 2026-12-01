# Phase 3.3 -- approve_paper_submissions permission, REVIEWER_UNASSIGNED
# bypass, and PaperSubmissionReview.DecisionCapacity (Backend Slice 1).
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_approve_paper_submissions_permission.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same Django
# bootstrap as test_import_provenance_doi_submission.py: DJANGO_SETTINGS_MODULE
# is forced to litrix_backend.settings_local_test BEFORE importing django,
# and that settings module hard-guards the actual DB connection.
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test` or
# `pytest`.
#
# Same raw-SQL fixture + explicit-cleanup-by-captured-IDs style as
# test_import_provenance_doi_submission.py, reusing its exact
# make_researcher_reviewer_pair/create_succeeded_job/make_payload shapes so
# the two files stay easy to compare side by side.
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
from analytics import affiliation_auto_verify  # noqa: E402

# Phase 3.6, Slice 2: approve_submission() now also schedules a background
# affiliation-verify subprocess on_commit for every approval. Disabled for
# this whole script's run (same reasoning as test_paper_submission_claim_
# and_author_position.py's own identical monkeypatch) -- this file is
# about permission resolution, not that trigger.
affiliation_auto_verify.trigger_verify_for_paper = lambda paper_id: None

TABLES =["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals",
          "PaperMetadataJob", "PaperSubmission", "PaperSubmissionReview",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-APPROVE-PERM]"
MARKER_DOI_PREFIX = "10.9999/test-approveperm-"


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
    """Same duck-typed stand-in as test_import_provenance_doi_submission.py's
    own FakeUser, except has_litrix_perm is driven by a real, configurable
    set rather than an unconditional True -- this file's whole point is
    exercising BOTH branches of that check."""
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

    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 1')
    tenant_row = cur.fetchone()
    if not tenant_row:
        print("FAIL: need >=1 Tenant row")
        sys.exit(1)
    tenant_a = tenant_row[0]
    print(f"Using tenant_a={tenant_a}")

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
    # Fixture helpers (same shape as test_import_provenance_doi_submission.py)
    # ------------------------------------------------------------------
    def create_user(tenant_id):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-APPRTEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        return uid

    def make_researcher_reviewer_pair(tenant_id):
        """Researcher + reviewer + a Department(HeadID=reviewer) + a current
        Works_In row for the researcher -- a normally-resolvable reviewer."""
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

    def make_researcher_without_department(tenant_id):
        """A researcher with NO Works_In row at all -> resolve_reviewer()
        returns NO_CURRENT_DEPARTMENT -> the submission is created as
        REVIEWER_UNASSIGNED (ReviewerUserID NULL) -- the case this Slice's
        permission-holder bypass exists for."""
        researcher_id = create_user(tenant_id)
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', (researcher_id,))
        conn.commit()
        return researcher_id

    def make_payload(doi, title):
        return {
            "paper_title": title, "journal": None, "issn": None, "publisher": None,
            "year": 2024, "doi": doi, "type": "journal-article",
            "authors": [{"name": "A. Author", "orcid": None, "affiliation": None}],
            "abstract": "An abstract.",
            "field_sources": {"paper_title": "CrossRef", "year": "CrossRef", "doi": "CrossRef"},
            "source": "CrossRef",
        }

    def create_succeeded_job(tenant_id, user_id, raw_doi, payload):
        normalized_doi = normalize_doi(raw_doi)
        cur.execute('''
            INSERT INTO "PaperMetadataJob"
                ("TenantID", "RequestedByUserID", "Doi", "Status", "MaxAttempts",
                 "ResultPayload", "ProviderUsed", "CompletedAt")
            VALUES (%s, %s, %s, 'SUCCEEDED', 3, %s::jsonb, 'CrossRef', NOW())
            RETURNING "JobID"
        ''', (tenant_id, user_id, normalized_doi, json.dumps(payload)))
        job_id = cur.fetchone()[0]
        created_job_ids.append(job_id)
        conn.commit()
        return job_id, normalized_doi

    def submit(researcher_id, tenant_id, raw_doi, title):
        job_id, _ = create_succeeded_job(tenant_id, researcher_id, raw_doi, make_payload(raw_doi, title))
        req = make_request(rf, '/api/paper-submissions/', {"jobId": job_id},
                            FakeUser(researcher_id, tenant_id))
        resp = views.submissions_list_create(req)
        assert resp.status_code == 201, f"submission creation failed: {resp.status_code} {resp.data}"
        sub_id = resp.data["submissionId"]
        created_submission_ids.append(sub_id)
        return sub_id, resp.data["status"]

    def decision_capacity_for(submission_id):
        cur.execute(
            'SELECT "DecisionCapacity", "Decision" FROM "PaperSubmissionReview" '
            'WHERE "SubmissionID" = %s ORDER BY "ReviewID" DESC LIMIT 1',
            (submission_id,),
        )
        return cur.fetchone()

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: a permission holder who is NOT the resolved reviewer can
    # approve a normal PENDING_REVIEW submission. DecisionCapacity=PERMISSION.
    # ------------------------------------------------------------------
    researcher1, reviewer1 = make_researcher_reviewer_pair(tenant_a)
    permission_holder1 = create_user(tenant_a)
    sub1_id, status1 = submit(researcher1, tenant_a, f"{MARKER_DOI_PREFIX}t1", f"{MARKER} T1")

    req = make_request(rf, f'/api/paper-submissions/{sub1_id}/approve/', {},
                        FakeUser(permission_holder1, tenant_a, permissions=['approve_paper_submissions']))
    resp1 = views.approve_submission(req, sub1_id)
    paper1_id = resp1.data.get("createdPaperId") if resp1.status_code == 200 else None
    if paper1_id:
        created_paper_ids.append(paper1_id)
    cap1 = decision_capacity_for(sub1_id)

    t1_pass = (
        status1 == 'PENDING_REVIEW'
        and resp1.status_code == 200 and paper1_id is not None
        and cap1 == ('PERMISSION', 'APPROVED')
    )
    results['1_permission_holder_approves_not_resolved_reviewer'] = t1_pass
    print(f"\nTest 1 (permission holder approves, not the resolved reviewer): "
          f"status={resp1.status_code} paper_id={paper1_id} decision_capacity={cap1} "
          f"-> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: a user with NEITHER the permission NOR the reviewer role is
    # denied.
    # ------------------------------------------------------------------
    researcher2, reviewer2 = make_researcher_reviewer_pair(tenant_a)
    random_user2 = create_user(tenant_a)
    sub2_id, status2 = submit(researcher2, tenant_a, f"{MARKER_DOI_PREFIX}t2", f"{MARKER} T2")

    req = make_request(rf, f'/api/paper-submissions/{sub2_id}/approve/', {},
                        FakeUser(random_user2, tenant_a, permissions=[]))
    resp2 = views.approve_submission(req, sub2_id)

    t2_pass = (
        status2 == 'PENDING_REVIEW'
        and resp2.status_code == 403 and resp2.data.get("error") == "permission_denied"
    )
    results['2_non_permission_non_reviewer_denied'] = t2_pass
    print(f"\nTest 2 (no permission, not the reviewer): status={resp2.status_code} "
          f"error={resp2.data.get('error')} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: self-approval is blocked EVEN for a permission holder.
    # ------------------------------------------------------------------
    researcher3, reviewer3 = make_researcher_reviewer_pair(tenant_a)
    sub3_id, status3 = submit(researcher3, tenant_a, f"{MARKER_DOI_PREFIX}t3", f"{MARKER} T3")

    req = make_request(rf, f'/api/paper-submissions/{sub3_id}/approve/', {},
                        FakeUser(researcher3, tenant_a, permissions=['approve_paper_submissions']))
    resp3 = views.approve_submission(req, sub3_id)

    t3_pass = (
        status3 == 'PENDING_REVIEW'
        and resp3.status_code == 403 and resp3.data.get("error") == "self_approval_rejected"
    )
    results['3_self_approval_blocked_even_for_permission_holder'] = t3_pass
    print(f"\nTest 3 (self-approval, even WITH the permission): status={resp3.status_code} "
          f"error={resp3.data.get('error')} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: REVIEWER_UNASSIGNED is approvable by a permission holder.
    # ------------------------------------------------------------------
    researcher4 = make_researcher_without_department(tenant_a)
    permission_holder4 = create_user(tenant_a)
    sub4_id, status4 = submit(researcher4, tenant_a, f"{MARKER_DOI_PREFIX}t4", f"{MARKER} T4")

    req = make_request(rf, f'/api/paper-submissions/{sub4_id}/approve/', {},
                        FakeUser(permission_holder4, tenant_a, permissions=['approve_paper_submissions']))
    resp4 = views.approve_submission(req, sub4_id)
    paper4_id = resp4.data.get("createdPaperId") if resp4.status_code == 200 else None
    if paper4_id:
        created_paper_ids.append(paper4_id)
    cap4 = decision_capacity_for(sub4_id)

    t4_pass = (
        status4 == 'REVIEWER_UNASSIGNED'
        and resp4.status_code == 200 and paper4_id is not None
        and cap4 == ('PERMISSION', 'APPROVED')
    )
    results['4_reviewer_unassigned_approvable_by_permission_holder'] = t4_pass
    print(f"\nTest 4 (REVIEWER_UNASSIGNED, approved by permission holder): "
          f"initial_status={status4} resp_status={resp4.status_code} paper_id={paper4_id} "
          f"decision_capacity={cap4} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: REVIEWER_UNASSIGNED is NOT approvable by a non-permission
    # user (there is no reviewer to match either, since ReviewerUserID
    # is NULL in this status).
    # ------------------------------------------------------------------
    researcher5 = make_researcher_without_department(tenant_a)
    random_user5 = create_user(tenant_a)
    sub5_id, status5 = submit(researcher5, tenant_a, f"{MARKER_DOI_PREFIX}t5", f"{MARKER} T5")

    req = make_request(rf, f'/api/paper-submissions/{sub5_id}/approve/', {},
                        FakeUser(random_user5, tenant_a, permissions=[]))
    resp5 = views.approve_submission(req, sub5_id)

    t5_pass = (
        status5 == 'REVIEWER_UNASSIGNED'
        and resp5.status_code == 403 and resp5.data.get("error") == "permission_denied"
    )
    results['5_reviewer_unassigned_denied_for_non_permission_holder'] = t5_pass
    print(f"\nTest 5 (REVIEWER_UNASSIGNED, denied without the permission): "
          f"initial_status={status5} resp_status={resp5.status_code} error={resp5.data.get('error')} "
          f"-> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: baseline regression -- the actually-resolved reviewer still
    # approves normally, and DecisionCapacity is recorded as REVIEWER (not
    # PERMISSION), even though has_litrix_perm would also return False here
    # (the reviewer in this test holds no permission at all).
    # ------------------------------------------------------------------
    researcher6, reviewer6 = make_researcher_reviewer_pair(tenant_a)
    sub6_id, status6 = submit(researcher6, tenant_a, f"{MARKER_DOI_PREFIX}t6", f"{MARKER} T6")

    req = make_request(rf, f'/api/paper-submissions/{sub6_id}/approve/', {},
                        FakeUser(reviewer6, tenant_a, permissions=[]))
    resp6 = views.approve_submission(req, sub6_id)
    paper6_id = resp6.data.get("createdPaperId") if resp6.status_code == 200 else None
    if paper6_id:
        created_paper_ids.append(paper6_id)
    cap6 = decision_capacity_for(sub6_id)

    t6_pass = (
        status6 == 'PENDING_REVIEW'
        and resp6.status_code == 200 and paper6_id is not None
        and cap6 == ('REVIEWER', 'APPROVED')
    )
    results['6_resolved_reviewer_unchanged_decision_capacity_reviewer'] = t6_pass
    print(f"\nTest 6 (resolved reviewer, no permission needed, baseline unchanged): "
          f"status={resp6.status_code} paper_id={paper6_id} decision_capacity={cap6} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: REVIEWER_UNASSIGNED is REJECTABLE by a permission holder too.
    # ------------------------------------------------------------------
    researcher7 = make_researcher_without_department(tenant_a)
    permission_holder7 = create_user(tenant_a)
    sub7_id, status7 = submit(researcher7, tenant_a, f"{MARKER_DOI_PREFIX}t7", f"{MARKER} T7")

    req = make_request(rf, f'/api/paper-submissions/{sub7_id}/reject/',
                        {"reason": "Rejected by a permission holder."},
                        FakeUser(permission_holder7, tenant_a, permissions=['approve_paper_submissions']))
    resp7 = views.reject_submission(req, sub7_id)
    cap7 = decision_capacity_for(sub7_id)

    t7_pass = (
        status7 == 'REVIEWER_UNASSIGNED'
        and resp7.status_code == 200
        and cap7 == ('PERMISSION', 'REJECTED')
    )
    results['7_reviewer_unassigned_rejectable_by_permission_holder'] = t7_pass
    print(f"\nTest 7 (REVIEWER_UNASSIGNED, rejected by permission holder): "
          f"initial_status={status7} resp_status={resp7.status_code} decision_capacity={cap7} "
          f"-> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: baseline regression -- a resolved reviewer's rejection still
    # records DecisionCapacity=REVIEWER.
    # ------------------------------------------------------------------
    researcher8, reviewer8 = make_researcher_reviewer_pair(tenant_a)
    sub8_id, status8 = submit(researcher8, tenant_a, f"{MARKER_DOI_PREFIX}t8", f"{MARKER} T8")

    req = make_request(rf, f'/api/paper-submissions/{sub8_id}/reject/',
                        {"reason": "Rejected by the resolved reviewer."},
                        FakeUser(reviewer8, tenant_a, permissions=[]))
    resp8 = views.reject_submission(req, sub8_id)
    cap8 = decision_capacity_for(sub8_id)

    t8_pass = (
        status8 == 'PENDING_REVIEW'
        and resp8.status_code == 200
        and cap8 == ('REVIEWER', 'REJECTED')
    )
    results['8_resolved_reviewer_reject_decision_capacity_reviewer'] = t8_pass
    print(f"\nTest 8 (resolved reviewer reject, baseline unchanged): "
          f"status={resp8.status_code} decision_capacity={cap8} -> {'PASS' if t8_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 9: self-rejection is blocked unconditionally too, even for a
    # permission-holding researcher -- same reasoning and placement as
    # approve_submission()'s self-approval check (a self-rejection would
    # otherwise be recorded as DecisionCapacity='PERMISSION', misrepresenting
    # a withdrawal as a review decision). No PaperSubmissionReview row is
    # written; the submission stays REVIEWER_UNASSIGNED.
    # ------------------------------------------------------------------
    researcher9 = make_researcher_without_department(tenant_a)  # REVIEWER_UNASSIGNED -> reviewer_id is None
    sub9_id, status9 = submit(researcher9, tenant_a, f"{MARKER_DOI_PREFIX}t9", f"{MARKER} T9")

    req = make_request(rf, f'/api/paper-submissions/{sub9_id}/reject/',
                        {"reason": "Withdrawing my own submission."},
                        FakeUser(researcher9, tenant_a, permissions=['approve_paper_submissions']))
    resp9 = views.reject_submission(req, sub9_id)
    cap9 = decision_capacity_for(sub9_id)

    t9_pass = (
        status9 == 'REVIEWER_UNASSIGNED'
        and resp9.status_code == 403 and resp9.data.get("error") == "self_approval_rejected"
        and cap9 is None
    )
    results['9_self_rejection_blocked_even_for_permission_holder'] = t9_pass
    print(f"\nTest 9 (self-rejection blocked, even WITH the permission): "
          f"status={resp9.status_code} error={resp9.data.get('error')} decision_capacity={cap9} "
          f"-> {'PASS' if t9_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order -- same shape as
    # test_import_provenance_doi_submission.py).
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    # Collect every ImportRun created by the submit()/approve/reject calls
    # above (one per submission, via the view layer) so cleanup matches
    # the sibling test file's completeness.
    if created_submission_ids:
        cur.execute(
            '''SELECT "ImportRunID" FROM "ImportRun"
               WHERE "ConfigurationSnapshot"->>'submission_id' IN %s''',
            (tuple(str(s) for s in created_submission_ids),),
        ) if created_submission_ids else None
        created_run_ids.extend(r[0] for r in cur.fetchall())

    if created_paper_ids or created_run_ids:
        if created_paper_ids:
            cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        if created_run_ids:
            cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
        if created_paper_ids:
            cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    if created_submission_ids:
        cur.execute('DELETE FROM "PaperSubmissionReview" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids,))
        cur.execute('DELETE FROM "PaperSubmission" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids,))
    if created_paper_ids:
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_job_ids:
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "JobID" = ANY(%s)', (created_job_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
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
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs, "
          f"{len(created_submission_ids)} submissions, {len(created_job_ids)} jobs, "
          f"{len(created_user_ids)} users, {len(created_dept_ids)} departments.")

    # Marker-based safety sweep.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s OR "DOI" LIKE %s',
                (f'{MARKER}%', f'{MARKER_DOI_PREFIX}%'))
    leftover_papers = [r[0] for r in cur.fetchall()]
    if leftover_papers:
        print(f"Leftover-sweep found {len(leftover_papers)} marker-matched orphan papers: {leftover_papers}")
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('UPDATE "PaperSubmission" SET "CreatedPaperID" = NULL WHERE "CreatedPaperID" = ANY(%s)',
                    (leftover_papers,))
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
    print(f"\nVERDICT: {'SLICE 1 PASSED' if all_pass else 'SLICE 1 FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
