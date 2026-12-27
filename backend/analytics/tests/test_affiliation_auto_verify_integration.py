# Phase 3.6, Slice 2 -- real-DB integration tests proving the auto-verify
# trigger (affiliation_auto_verify.trigger_verify_for_paper(), wired into
# manual_paper_views.create_paper() and paper_submission_views.
# approve_submission() via transaction.on_commit()) actually fires -- or
# does NOT fire -- at the right moments, exercised through the REAL views
# against ::1:5433/litrix_mt_test, not simulated.
#
# trigger_verify_for_paper() itself is patched out at the leaf (it would
# otherwise spawn a real daemon thread + subprocess calling
# affiliation_verifier.py, which is unnecessary here -- the subprocess/
# thread shape is already covered by test_affiliation_auto_verify_trigger.py's
# pure unit tests). What THIS file proves is real: that on_commit() really
# only fires after a real commit, with the real paper_id, on the real
# success paths, and never on a rollback/permission-denied path.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_affiliation_auto_verify_integration.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same
# Django bootstrap as the sibling Phase 3.2/3.3/3.5 test files.
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test` or
# `pytest`.
import os
import sys
import json
from unittest.mock import patch

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from analytics import manual_paper_views  # noqa: E402
from analytics import paper_submission_views as sub_views  # noqa: E402
from analytics import paper_submission_service as svc  # noqa: E402
from analytics import affiliation_auto_verify  # noqa: E402
manual_paper_views.crossref_dates.issue_year = lambda doi: None     # never the network

TABLES = ["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "PaperMetadataJob",
          "PaperSubmission", "PaperSubmissionReview", "Notification",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-AUTOVERIFY]"
MARKER_DOI_PREFIX = "10.9999/test-autoverify-"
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

    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 1')
    tenant_row = cur.fetchone()
    if not tenant_row:
        print("FAIL: need >=1 Tenant row")
        sys.exit(1)
    tenant_a = tenant_row[0]
    print(f"Using tenant_a={tenant_a}")

    cur.execute(
        '''SELECT r."RoleID" FROM "Role" r
           JOIN "RolePermission" rp ON rp."RoleID" = r."RoleID"
           JOIN "Permission" p ON p."PermissionID" = rp."PermissionID"
           WHERE r."TenantID" = %s AND p."Code" = %s
           ORDER BY r."RoleID" LIMIT 1''',
        (tenant_a, PERM),
    )
    holder_role_row = cur.fetchone()
    if not holder_role_row:
        print(f"FAIL: no role in tenant_a={tenant_a} holds {PERM}")
        sys.exit(1)
    holder_role_id = holder_role_row[0]
    print(f"Using holder role RoleID={holder_role_id} in tenant_a")

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_user_ids = []
    created_dept_ids = []
    created_job_ids = []
    created_submission_ids = []
    created_paper_ids = []
    results = {}
    _counter = [0]

    def create_user(tid, role_id=None):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID", "RoleID",
                                  "IsActive")
            VALUES (%s, %s, 'Researcher', %s, %s, %s, TRUE) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-AUTOVERIFY{n:03d}", tid, role_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def make_holder(tid):
        return create_user(tid, role_id=holder_role_id)

    def make_researcher_reviewer_pair(tid):
        researcher_id = create_user(tid)
        reviewer_id = create_user(tid)
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', (researcher_id,))
        cur.execute('''
            INSERT INTO "Department" ("DepartmentName", "TenantID", "HeadID")
            VALUES (%s, %s, %s) RETURNING "DepartmentID"
        ''', (f"{MARKER} Dept", tid, reviewer_id))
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

    def create_succeeded_job(tid, user_id, raw_doi, title):
        normalized_doi = normalize_doi(raw_doi)
        cur.execute('''
            INSERT INTO "PaperMetadataJob"
                ("TenantID", "RequestedByUserID", "Doi", "Status", "MaxAttempts",
                 "ResultPayload", "ProviderUsed", "CompletedAt")
            VALUES (%s, %s, %s, 'SUCCEEDED', 3, %s::jsonb, 'CrossRef', NOW())
            RETURNING "JobID"
        ''', (tid, user_id, normalized_doi, json.dumps(make_payload(raw_doi, title))))
        job_id = cur.fetchone()[0]
        created_job_ids.append(job_id)
        conn.commit()
        return job_id

    def create_existing_paper(tid, raw_doi, title):
        normalized_doi = normalize_doi(raw_doi)
        cur.execute('''
            INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "DOI", "Source",
                                          "ScrapedAt", "IsVerified")
            VALUES (%s, %s, %s, %s, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
        ''', (tid, title, title.lower(), normalized_doi))
        paper_id = cur.fetchone()[0]
        created_paper_ids.append(paper_id)
        conn.commit()
        return paper_id, normalized_doi

    def submit(researcher_id, tid, raw_doi, title, *, submission_type="NEW", existing_paper_id=None):
        job_id = create_succeeded_job(tid, researcher_id, raw_doi, title)
        body = {"jobId": job_id, "submissionType": submission_type}
        if existing_paper_id is not None:
            body["existingPaperId"] = existing_paper_id
        req = make_request(rf, '/api/paper-submissions/', body, FakeUser(researcher_id, tid))
        resp = sub_views.submissions_list_create(req)
        if resp.status_code == 201:
            created_submission_ids.append(resp.data["submissionId"])
        return resp

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: approving a NEW-type submission triggers auto-verify with
    # the newly-CREATED paper's ID, exactly once.
    # ------------------------------------------------------------------
    researcher1, reviewer1 = make_researcher_reviewer_pair(tenant_a)
    resp1_sub = submit(researcher1, tenant_a, f"{MARKER_DOI_PREFIX}t1", f"{MARKER} T1")
    sub1_id = resp1_sub.data["submissionId"]
    with patch.object(affiliation_auto_verify, 'trigger_verify_for_paper') as mock_verify1:
        req = make_request(rf, f'/api/paper-submissions/{sub1_id}/approve/', {}, FakeUser(reviewer1, tenant_a))
        resp1 = sub_views.approve_submission(req, sub1_id)
    paper1_id = resp1.data.get("createdPaperId")
    if paper1_id:
        created_paper_ids.append(paper1_id)

    t1_pass = (
        resp1.status_code == 200
        and paper1_id is not None
        and mock_verify1.call_count == 1
        and mock_verify1.call_args[0] == (paper1_id,)
    )
    results['1_new_submission_approval_triggers_auto_verify_with_created_paper_id'] = t1_pass
    print(f"\nTest 1 (NEW approval -> trigger fired once with created paper_id): "
          f"status={resp1.status_code} paper_id={paper1_id} calls={mock_verify1.call_args_list} "
          f"-> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: approving a CLAIM-type submission triggers auto-verify with
    # the EXISTING paper's ID (never a new one -- CLAIM creates no
    # ResearchPaper row at all).
    # ------------------------------------------------------------------
    researcher2, reviewer2 = make_researcher_reviewer_pair(tenant_a)
    existing_paper2_id, _ = create_existing_paper(tenant_a, f"{MARKER_DOI_PREFIX}t2", f"{MARKER} T2 Existing")
    resp2_sub = submit(researcher2, tenant_a, f"{MARKER_DOI_PREFIX}t2", f"{MARKER} T2",
                        submission_type="CLAIM", existing_paper_id=existing_paper2_id)
    sub2_id = resp2_sub.data["submissionId"]
    with patch.object(affiliation_auto_verify, 'trigger_verify_for_paper') as mock_verify2:
        req = make_request(rf, f'/api/paper-submissions/{sub2_id}/approve/', {}, FakeUser(reviewer2, tenant_a))
        resp2 = sub_views.approve_submission(req, sub2_id)

    t2_pass = (
        resp2.status_code == 200
        and resp2.data.get("createdPaperId") == existing_paper2_id
        and mock_verify2.call_count == 1
        and mock_verify2.call_args[0] == (existing_paper2_id,)
    )
    results['2_claim_submission_approval_triggers_auto_verify_with_existing_paper_id'] = t2_pass
    print(f"\nTest 2 (CLAIM approval -> trigger fired once with existing paper_id): "
          f"status={resp2.status_code} paper_id={resp2.data.get('createdPaperId')} "
          f"calls={mock_verify2.call_args_list} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: rejecting a submission never triggers auto-verify (no
    # ResearchPaper write happens on this path at all).
    # ------------------------------------------------------------------
    researcher3, reviewer3 = make_researcher_reviewer_pair(tenant_a)
    resp3_sub = submit(researcher3, tenant_a, f"{MARKER_DOI_PREFIX}t3", f"{MARKER} T3")
    sub3_id = resp3_sub.data["submissionId"]
    with patch.object(affiliation_auto_verify, 'trigger_verify_for_paper') as mock_verify3:
        req = make_request(rf, f'/api/paper-submissions/{sub3_id}/reject/',
                            {"reason": "Not relevant."}, FakeUser(reviewer3, tenant_a))
        resp3 = sub_views.reject_submission(req, sub3_id)

    t3_pass = resp3.status_code == 200 and mock_verify3.call_count == 0
    results['3_rejection_never_triggers_auto_verify'] = t3_pass
    print(f"\nTest 3 (reject -> no trigger): status={resp3.status_code} "
          f"calls={mock_verify3.call_count} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: an approval attempt that is rejected on PERMISSION grounds
    # (illegal approver, transaction rolls back) never triggers
    # auto-verify either.
    # ------------------------------------------------------------------
    researcher4, reviewer4 = make_researcher_reviewer_pair(tenant_a)
    resp4_sub = submit(researcher4, tenant_a, f"{MARKER_DOI_PREFIX}t4", f"{MARKER} T4")
    sub4_id = resp4_sub.data["submissionId"]
    stranger4 = create_user(tenant_a)  # not the resolved reviewer, not a permission holder
    with patch.object(affiliation_auto_verify, 'trigger_verify_for_paper') as mock_verify4:
        req = make_request(rf, f'/api/paper-submissions/{sub4_id}/approve/', {}, FakeUser(stranger4, tenant_a))
        resp4 = sub_views.approve_submission(req, sub4_id)

    t4_pass = (
        resp4.status_code == 403 and resp4.data.get("error") == "permission_denied"
        and mock_verify4.call_count == 0
    )
    results['4_permission_denied_approval_never_triggers_auto_verify'] = t4_pass
    print(f"\nTest 4 (permission-denied approve -> no trigger): status={resp4.status_code} "
          f"error={resp4.data.get('error')} calls={mock_verify4.call_count} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: a successful Manual Entry create_paper() triggers
    # auto-verify with the new paper's ID.
    # ------------------------------------------------------------------
    manual_entry_user5 = create_user(tenant_a)
    with patch.object(affiliation_auto_verify, 'trigger_verify_for_paper') as mock_verify5:
        req = make_request(rf, '/api/manual-papers/', {
            "title": f"{MARKER} T5 Manual Entry Paper",
            "pub_year": 2025,
        }, FakeUser(manual_entry_user5, tenant_a, permissions=('trigger_sync',)))
        resp5 = manual_paper_views.create_paper(req)
    paper5_id = resp5.data.get("paperId")
    if paper5_id:
        created_paper_ids.append(paper5_id)

    t5_pass = (
        resp5.status_code == 201
        and paper5_id is not None
        and mock_verify5.call_count == 1
        and mock_verify5.call_args[0] == (paper5_id,)
    )
    results['5_manual_entry_success_triggers_auto_verify_with_new_paper_id'] = t5_pass
    print(f"\nTest 5 (manual entry success -> trigger fired once): status={resp5.status_code} "
          f"paper_id={paper5_id} calls={mock_verify5.call_args_list} -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: a Manual Entry DOI conflict (no ResearchPaper write) never
    # triggers auto-verify.
    # ------------------------------------------------------------------
    manual_entry_user6 = create_user(tenant_a)
    existing_paper6_id, existing_doi6 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t6", f"{MARKER} T6 Existing")
    with patch.object(affiliation_auto_verify, 'trigger_verify_for_paper') as mock_verify6:
        req = make_request(rf, '/api/manual-papers/', {
            "title": f"{MARKER} T6 Different Title Entirely Here",
            "doi": existing_doi6,
        }, FakeUser(manual_entry_user6, tenant_a, permissions=('trigger_sync',)))
        resp6 = manual_paper_views.create_paper(req)

    t6_pass = (
        resp6.status_code == 409 and resp6.data.get("error") == "doi_conflict"
        and mock_verify6.call_count == 0
    )
    results['6_manual_entry_doi_conflict_never_triggers_auto_verify'] = t6_pass
    print(f"\nTest 6 (manual entry doi_conflict -> no trigger): status={resp6.status_code} "
          f"error={resp6.data.get('error')} calls={mock_verify6.call_count} -> {'PASS' if t6_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order) -- same pattern as the
    # sibling Phase 3.3/3.5 test files.
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    sub_ids_unique = list(dict.fromkeys(created_submission_ids))
    if sub_ids_unique:
        cur.execute('DELETE FROM "PaperSubmissionReview" WHERE "SubmissionID" = ANY(%s)', (sub_ids_unique,))
        cur.execute('DELETE FROM "PaperSubmission" WHERE "SubmissionID" = ANY(%s)', (sub_ids_unique,))
    paper_ids_unique = list(dict.fromkeys(created_paper_ids))
    user_ids_unique = list(dict.fromkeys(created_user_ids))
    # ImportRun rows this run created (by InitiatedByUserID) -- fetched
    # explicitly rather than assumed, since a PENDING submission that was
    # never approved (Test 3/4) still created an ImportRun +
    # PaperImportRecord pair with PaperID NULL, which the paper_ids-based
    # deletes below never touch.
    import_run_ids = []
    if user_ids_unique:
        cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s)',
                    (user_ids_unique,))
        import_run_ids = [r[0] for r in cur.fetchall()]
    if import_run_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (import_run_ids,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (import_run_ids,))
    if paper_ids_unique:
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (paper_ids_unique,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (paper_ids_unique,))
    job_ids_unique = list(dict.fromkeys(created_job_ids))
    if job_ids_unique:
        cur.execute('DELETE FROM "PaperMetadataJob" WHERE "JobID" = ANY(%s)', (job_ids_unique,))
    if import_run_ids:
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (import_run_ids,))
    if user_ids_unique:
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (user_ids_unique,))
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (user_ids_unique,))
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', (user_ids_unique,))
    dept_ids_unique = list(dict.fromkeys(created_dept_ids))
    if dept_ids_unique:
        cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', (dept_ids_unique,))
    if user_ids_unique:
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (user_ids_unique,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (user_ids_unique,))
    conn.commit()

    # Leftover sweep by marker, in case anything above missed an ID.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s', (f"{MARKER}%",))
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
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = [r[0] for r in cur.fetchall()]
    if leftover_users:
        print(f"Leftover-sweep found {len(leftover_users)} marker-matched orphan users: {leftover_users}")
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (leftover_users,))
    cur.execute('DELETE FROM "ImportRun" WHERE "ErrorSummary" LIKE %s OR "ImportRunID" IN '
                '(SELECT "ImportRunID" FROM "PaperImportRecord" WHERE "PaperID" = ANY(%s))',
                (f"%{MARKER}%", leftover_papers or [-1]))
    conn.commit()

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER cleanup (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {after[t]}")
    identical = before == after
    print(f"\nCounts identical to pre-run snapshot: {identical}")

    print("\n=== RESULTS ===")
    print(json.dumps(results, indent=2))

    cur.close()
    conn.close()

    if all(results.values()) and identical:
        print("\nVERDICT: SLICE 2 (AUTO-VERIFY TRIGGER) PASSED")
        sys.exit(0)
    else:
        print("\nVERDICT: SLICE 2 (AUTO-VERIFY TRIGGER) FAILED")
        sys.exit(1)


if __name__ == '__main__':
    main()
