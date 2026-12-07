# Phase 3.3 frontend -- smoke test for the two backend touches made to
# support the new Angular UI (researcher-profile "Add paper by DOI" +
# the /admin/paper-submissions reviewer queue/detail pages), confirmed
# against real endpoints on ::1:5433/litrix_mt_test:
#
#   1. paper_submission_views.py's _list_submissions()/get_submission()
#      now batch-enrich every result with researcherUserId/researcherName
#      (unconditionally, for every viewer/role -- a submitter's own name
#      was never sensitive, unlike reviewerUserID; see
#      _hide_reviewer_identity's own, narrower, reviewer-only gating).
#   2. paper_submission_notifications.py's notify_new_submission() now
#      sets target_url=f"/admin/paper-submissions/{submission_id}" on the
#      "paper_submission.created" notification (previously left
#      unset -- there was no route to point at).
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_paper_submission_frontend_contract.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same
# Django bootstrap as the sibling Phase 3.3 test files.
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
from analytics import paper_submission_notifications as notifications  # noqa: E402
from analytics import affiliation_auto_verify  # noqa: E402

# Phase 3.6, Slice 2: approve_submission() also schedules a background
# affiliation-verify subprocess on_commit for every approval. Disabled
# for this whole script's run, same as the sibling Phase 3.3 test
# files' own identical monkeypatch -- this file is not about that trigger.
affiliation_auto_verify.trigger_verify_for_paper = lambda paper_id: None

TABLES = ["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "PaperMetadataJob",
          "PaperSubmission", "PaperSubmissionReview", "Notification",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-FE-CONTRACT]"
MARKER_DOI_PREFIX = "10.9999/test-fe-contract-"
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
    # Fixture helpers (same conventions as the sibling Slice 1/2/3/4
    # files). IsActive/EmailVerified/PasswordHash are set explicitly --
    # unlike the Slice 3 queue test's own helper -- because this file
    # DOES need notify_new_submission()'s create_notification() calls to
    # actually land a row (can_receive_notifications() requires all 3).
    # ------------------------------------------------------------------
    def create_user(tenant_id, first_name=MARKER):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID",
                                  "IsActive", "EmailVerified", "PasswordHash")
            VALUES (%s, %s, 'Researcher', %s, %s, TRUE, TRUE, 'x') RETURNING "UserID"
        ''', (first_name, f"User{n}", f"Lit-FECTEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def make_researcher_reviewer_pair(tenant_id, researcher_first_name=MARKER):
        researcher_id = create_user(tenant_id, first_name=researcher_first_name)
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

    def list_submissions(user, role, status=None):
        params = {'role': role}
        if status:
            params['status'] = status
        req = make_get_request(rf, '/api/paper-submissions/', params, user)
        return views.submissions_list_create(req)

    def get_detail(submission_id, user):
        req = make_get_request(rf, f'/api/paper-submissions/{submission_id}/', {}, user)
        return views.get_submission(req, submission_id)

    def notifications_for(user_id, ntype=None):
        if ntype:
            cur.execute('SELECT "NotificationID", "Type", "Metadata" '
                        'FROM "Notification" WHERE "UserID" = %s AND "Type" = %s', (user_id, ntype))
        else:
            cur.execute('SELECT "NotificationID", "Type", "Metadata" '
                        'FROM "Notification" WHERE "UserID" = %s', (user_id,))
        return cur.fetchall()

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Fixture: one researcher/reviewer pair, one NEW submission, one
    # permission-holder reviewer in the same tenant (never resolved as
    # THE reviewer -- exercises the "every holder" notification path too).
    # ------------------------------------------------------------------
    researcher1, reviewer1 = make_researcher_reviewer_pair(tenant_a, researcher_first_name=f"{MARKER} Jane")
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
        print(f"FAIL: no role in tenant_a={tenant_a} holds {PERM} -- Slice 1's migration must be applied first")
        sys.exit(1)
    holder_role_id = holder_role_row[0]
    holder1 = create_user(tenant_a)
    cur.execute('UPDATE "Users" SET "RoleID" = %s WHERE "UserID" = %s', (holder_role_id, holder1))
    conn.commit()

    resp_sub = submit(researcher1, tenant_a, f"{MARKER_DOI_PREFIX}t1", f"{MARKER} T1")
    t0_pass = resp_sub.status_code == 201
    sub1_id = resp_sub.data.get('submissionId')
    print(f"\nFixture: submission created -> status={resp_sub.status_code} id={sub1_id} "
          f"-> {'PASS' if t0_pass else 'FAIL'}")
    if not t0_pass:
        print("FAIL: fixture submission failed, aborting")
        sys.exit(1)

    cur.execute('SELECT "FirstName", "LastName" FROM "Users" WHERE "UserID" = %s', (researcher1,))
    first, last = cur.fetchone()
    expected_name = f"{first or ''} {last or ''}".strip()

    # ------------------------------------------------------------------
    # Test 1: role=reviewer list includes researcherUserId/researcherName,
    # matching the real submitter.
    # ------------------------------------------------------------------
    resp1 = list_submissions(FakeUser(holder1, tenant_a, permissions=(PERM,)), role='reviewer')
    row1 = next((r for r in resp1.data['results'] if r['submissionId'] == sub1_id), None)
    t1_pass = (
        resp1.status_code == 200 and row1 is not None
        and row1.get('researcherUserId') == researcher1
        and row1.get('researcherName') == expected_name
    )
    results['1_reviewer_list_has_researcher_name'] = t1_pass
    print(f"\nTest 1 (reviewer list enrichment): row={row1} expected_name={expected_name!r} "
          f"-> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: role=researcher list ALSO includes researcherUserId/
    # researcherName (unconditional design -- the submitter's own name
    # is never sensitive, unlike reviewerUserID).
    # ------------------------------------------------------------------
    resp2 = list_submissions(FakeUser(researcher1, tenant_a), role='researcher')
    row2 = next((r for r in resp2.data['results'] if r['submissionId'] == sub1_id), None)
    t2_pass = (
        resp2.status_code == 200 and row2 is not None
        and row2.get('researcherUserId') == researcher1
        and row2.get('researcherName') == expected_name
    )
    results['2_researcher_list_also_has_own_name'] = t2_pass
    print(f"\nTest 2 (researcher's own list enrichment): row={row2} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: get_submission() detail carries the same enrichment, for
    # both a reviewer-side viewer and the submitting researcher.
    # ------------------------------------------------------------------
    detail3_reviewer = get_detail(sub1_id, FakeUser(holder1, tenant_a, permissions=(PERM,)))
    detail3_researcher = get_detail(sub1_id, FakeUser(researcher1, tenant_a))
    t3_pass = (
        detail3_reviewer.status_code == 200
        and detail3_reviewer.data.get('researcherUserId') == researcher1
        and detail3_reviewer.data.get('researcherName') == expected_name
        and detail3_researcher.status_code == 200
        and detail3_researcher.data.get('researcherUserId') == researcher1
        and detail3_researcher.data.get('researcherName') == expected_name
    )
    results['3_detail_has_researcher_name_both_viewers'] = t3_pass
    print(f"\nTest 3 (detail enrichment, both viewers): "
          f"reviewer_sees={detail3_reviewer.data.get('researcherName')!r} "
          f"researcher_sees={detail3_researcher.data.get('researcherName')!r} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: notify_new_submission() sets target_url on the resolved
    # reviewer's AND a permission holder's "paper_submission.created"
    # notification, pointing at the new /admin/paper-submissions/<id>
    # route -- the deep link this phase's own frontend route now serves.
    # ------------------------------------------------------------------
    expected_target = f"/admin/paper-submissions/{sub1_id}"
    rows_reviewer = notifications_for(reviewer1, 'paper_submission.created')
    rows_holder = notifications_for(holder1, 'paper_submission.created')
    reviewer_target = rows_reviewer[0][2].get('target_url') if rows_reviewer else None
    holder_target = rows_holder[0][2].get('target_url') if rows_holder else None
    t4_pass = (
        len(rows_reviewer) == 1 and reviewer_target == expected_target
        and len(rows_holder) == 1 and holder_target == expected_target
    )
    results['4_notification_target_url_points_at_new_route'] = t4_pass
    print(f"\nTest 4 (notification target_url): expected={expected_target!r} "
          f"reviewer_got={reviewer_target!r} holder_got={holder_target!r} -> {'PASS' if t4_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Test 5 (display_name.py wiring): a researcher whose FirstName/
    # LastName are the Arabic short form (common for Al-Baha data) must
    # never show Arabic, or the email, in the paper-submission reviewer
    # UI -- across all three call sites this phase fixed. With a
    # ScholarDisplayName set, that English name wins; with none, every
    # site falls back to "Researcher #<UserID>".
    # ------------------------------------------------------------------
    _counter[0] += 1
    n5a = _counter[0]
    cur.execute('''
        INSERT INTO "Users" ("FirstName", "LastName", "ScholarDisplayName", "UserType",
                              "Litrix_ID", "TenantID", "IsActive", "EmailVerified", "PasswordHash")
        VALUES ('هاني', 'حرب', 'Hani Harb', 'Researcher', %s, %s, TRUE, TRUE, 'x') RETURNING "UserID"
    ''', (f"Lit-FECTEST{n5a:03d}", tenant_a))
    researcher_with_scholar_name = cur.fetchone()[0]
    created_user_ids.append(researcher_with_scholar_name)

    _counter[0] += 1
    n5b = _counter[0]
    cur.execute('''
        INSERT INTO "Users" ("FirstName", "LastName", "ScholarDisplayName", "UserType",
                              "Litrix_ID", "TenantID", "IsActive", "EmailVerified", "PasswordHash")
        VALUES ('هاني', 'حرب', NULL, 'Researcher', %s, %s, TRUE, TRUE, 'x') RETURNING "UserID"
    ''', (f"Lit-FECTEST{n5b:03d}", tenant_a))
    researcher_arabic_only = cur.fetchone()[0]
    created_user_ids.append(researcher_arabic_only)
    conn.commit()

    names_batch = views._researcher_names_batch(
        cur, [researcher_with_scholar_name, researcher_arabic_only])
    service_name_scholar = svc._researcher_display_name(cur, researcher_with_scholar_name)
    service_name_arabic_only = svc._researcher_display_name(cur, researcher_arabic_only)
    notif_name_scholar = notifications._display_name(cur, researcher_with_scholar_name)
    notif_name_arabic_only = notifications._display_name(cur, researcher_arabic_only)

    t5_pass = (
        names_batch[researcher_with_scholar_name] == 'Hani Harb'
        and names_batch[researcher_arabic_only] == f'Researcher #{researcher_arabic_only}'
        and service_name_scholar == 'Hani Harb'
        and service_name_arabic_only == ''  # AuthorNameRaw: never the placeholder, left empty
        and notif_name_scholar == 'Hani Harb'
        and notif_name_arabic_only == f'Researcher #{researcher_arabic_only}'
    )
    results['5_arabic_name_never_leaks_scholar_name_or_placeholder_used'] = t5_pass
    print(f"\nTest 5 (display_name.py wiring): names_batch={names_batch} "
          f"service=({service_name_scholar!r}, {service_name_arabic_only!r}) "
          f"notif=({notif_name_scholar!r}, {notif_name_arabic_only!r}) -> {'PASS' if t5_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order) -- same pattern as the
    # sibling Slice 1/2/3/4 test files.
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
    if created_submission_ids_unique:
        # _create_submission() writes one AuditLog row per submission
        # (paper_submission_views.py's own audit(...) call, pre-existing,
        # untouched by this phase) -- "AuditLog"."UserID" is
        # ON DELETE SET NULL, so deleting Users below would otherwise
        # leave this row behind (nulled, not removed), permanently
        # drifting the before/after snapshot.
        cur.execute(
            'DELETE FROM "AuditLog" WHERE "TargetType" = %s AND "TargetID" = ANY(%s)',
            ('PaperSubmission', created_submission_ids_unique),
        )
    if created_user_ids:
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    if created_dept_ids:
        cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', (created_dept_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()

    # Marker-based safety sweep.
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" LIKE %s', (f'{MARKER}%',))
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
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Works_In" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Department" WHERE "HeadID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (leftover_users,))
    cur.execute('SELECT "DepartmentID" FROM "Department" WHERE "DepartmentName" LIKE %s', (f'{MARKER}%',))
    leftover_depts = [r[0] for r in cur.fetchall()]
    if leftover_depts:
        cur.execute('DELETE FROM "Department" WHERE "DepartmentID" = ANY(%s)', (leftover_depts,))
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
    print(f"\nVERDICT: {'FRONTEND CONTRACT SMOKE TEST PASSED' if all_pass else 'FRONTEND CONTRACT SMOKE TEST FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
