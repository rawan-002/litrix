# Phase 3.2, Slice 4 -- ImportRun/PaperImportRecord/PaperFieldProvenance
# wiring tests for paper_submission_service.py/paper_submission_views.py
# (DOI Submission) only.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_import_provenance_doi_submission.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same Django
# bootstrap as test_import_provenance_manual_entry.py: DJANGO_SETTINGS_MODULE
# is forced to litrix_backend.settings_local_test BEFORE importing django,
# and that settings module hard-guards the actual DB connection (raises
# ImproperlyConfigured at import time unless DATABASES['default'] is
# exactly HOST='::1', PORT=5433, NAME='litrix_mt_test').
#
# Not discovered by Django's own test runner (ResearchPaper/ImportRun/
# PaperSubmission/etc. are all managed=False) -- run directly with
# `python`, not `manage.py test` or `pytest`.
#
# MetadataJob fixtures are built directly with raw SQL (no network calls,
# no real CrossRef/OpenAlex lookup) -- paper_metadata_job_queue.py's own
# INSERT shape, with Status='SUCCEEDED' and a hand-built ResultPayload
# matching paper_metadata_by_doi()'s real field_sources shape (Phase 3.2
# Slice 4 investigation, item B): {paper_title, journal, issn, publisher,
# year, doi, type, authors, abstract, field_sources: {field: 'CrossRef'|
# 'OpenAlex'}, source}.
#
# Cleanup is explicit (DELETE by captured row IDs, then a marker-based
# leftover sweep), not transaction-rollback-based, because the code under
# test genuinely commits.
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
from analytics import import_provenance  # noqa: E402
from analytics import affiliation_auto_verify  # noqa: E402

# Phase 3.6, Slice 2: approve_submission() now also schedules a background
# affiliation-verify subprocess on_commit for every approval. Disabled for
# this whole script's run (same reasoning as the sibling Phase 3.3 test
# files' own identical monkeypatch) -- this file is about ImportRun/
# PaperImportRecord provenance, not that trigger.
affiliation_auto_verify.trigger_verify_for_paper = lambda paper_id: None

TABLES =["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals",
          "PaperMetadataJob", "PaperSubmission", "PaperSubmissionReview",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-DOI]"
MARKER_DOI_PREFIX = "10.9999/test-doisub-"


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
    """Minimal duck-typed stand-in for accounts.User, same shape as
    test_import_provenance_manual_entry.py's own FakeUser."""
    def __init__(self, user_id, tenant_id):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True

    def has_litrix_perm(self, perm):
        return True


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
        print(f"FAIL: need >=2 Tenant rows, found {len(tenant_rows)}")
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
    created_journal_ids = []
    results = {}
    _counter = [0]

    # ------------------------------------------------------------------
    # Fixture helpers
    # ------------------------------------------------------------------
    def create_user(tenant_id):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-DOITEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        return uid

    def make_researcher_reviewer_pair(tenant_id):
        """Researcher + reviewer + a Department(HeadID=reviewer) + a
        current Works_In row for the researcher -- the minimal real chain
        resolve_reviewer() needs to resolve a DEPARTMENT-scope reviewer."""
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

    def create_journal(name):
        cur.execute('INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"', (name,))
        jid = cur.fetchone()[0]
        created_journal_ids.append(jid)
        conn.commit()
        return jid

    def make_payload(doi, title, journal_name=None, abstract="An abstract.", year=2024,
                      field_sources=None, source="CrossRef"):
        if field_sources is None:
            field_sources = {"paper_title": source, "year": source, "doi": source, "abstract": source}
            if journal_name:
                field_sources["journal"] = source
        return {
            "paper_title": title, "journal": journal_name, "issn": None, "publisher": None,
            "year": year, "doi": doi, "type": "journal-article",
            "authors": [{"name": "A. Author", "orcid": None, "affiliation": None}],
            "abstract": abstract, "field_sources": field_sources, "source": source,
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

    def submission_row(submission_id):
        cur.execute('SELECT "Status", "CreatedPaperID" FROM "PaperSubmission" WHERE "SubmissionID" = %s',
                    (submission_id,))
        return cur.fetchone()

    def pir_row_for_submission(submission_id):
        """(run_id, record) where record = (RecordID, OperationType, Status,
        PaperID, TenantID, ErrorDetails) or (None, None) if no run found."""
        run_id = import_provenance.find_doi_submission_import_run(cur, submission_id)
        if run_id is None:
            return None, None
        cur.execute('''
            SELECT "RecordID", "OperationType", "Status", "PaperID", "TenantID", "ErrorDetails"
            FROM "PaperImportRecord" WHERE "ImportRunID" = %s
        ''', (run_id,))
        return run_id, cur.fetchone()

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: submit -> run COMPLETED, record PENDING_APPROVAL/PENDING,
    # PaperID NULL, ConfigurationSnapshot has the submission_id.
    # ------------------------------------------------------------------
    researcher1, reviewer1 = make_researcher_reviewer_pair(tenant_a)
    job1_id, doi1 = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t1",
        make_payload(f"{MARKER_DOI_PREFIX}t1", f"{MARKER} T1 title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job1_id}, FakeUser(researcher1, tenant_a))
    resp = views.submissions_list_create(req)
    sub1_id = resp.data.get("submissionId") if resp.status_code == 201 else None
    if sub1_id:
        created_submission_ids.append(sub1_id)
    run1_id, rec1 = pir_row_for_submission(sub1_id) if sub1_id else (None, None)
    if run1_id:
        created_run_ids.append(run1_id)
    cur.execute('SELECT "Status", "ConfigurationSnapshot" FROM "ImportRun" WHERE "ImportRunID"=%s',
                (run1_id,)) if run1_id else None
    run1_status_snap = cur.fetchone() if run1_id else (None, None)

    t1_pass = (
        resp.status_code == 201 and sub1_id is not None
        and run1_status_snap[0] == 'COMPLETED'
        and run1_status_snap[1] == {"submission_id": sub1_id}
        and rec1 is not None and rec1[1] == 'PENDING_APPROVAL' and rec1[2] == 'PENDING'
        and rec1[3] is None
    )
    results['1_submit_pending_approval'] = t1_pass
    print(f"\nTest 1 (submit): status={resp.status_code} submission_id={sub1_id} "
          f"run_status={run1_status_snap[0]} config_snapshot={run1_status_snap[1]} "
          f"record=(op={rec1[1] if rec1 else None}, status={rec1[2] if rec1 else None}, "
          f"paper_id={rec1[3] if rec1 else None}) -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: approve -> record CREATED/RESOLVED with the PaperID, and
    # provenance rows with the correct SourceProvider PER FIELD.
    # ------------------------------------------------------------------
    journal2_id = create_journal(f"{MARKER} Journal T2")
    field_sources2 = {"paper_title": "CrossRef", "abstract": "OpenAlex", "year": "CrossRef",
                      "journal": "OpenAlex"}  # "doi" deliberately omitted -> falls back to snapshot["source"]
    job2_id, doi2 = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t2",
        make_payload(f"{MARKER_DOI_PREFIX}t2", f"{MARKER} T2 title",
                     journal_name=f"{MARKER} Journal T2", field_sources=field_sources2, source="CrossRef"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job2_id}, FakeUser(researcher1, tenant_a))
    resp = views.submissions_list_create(req)
    sub2_id = resp.data["submissionId"]
    created_submission_ids.append(sub2_id)

    req = make_request(rf, f'/api/paper-submissions/{sub2_id}/approve/', {}, FakeUser(reviewer1, tenant_a))
    resp2 = views.approve_submission(req, sub2_id)
    paper2_id = resp2.data.get("createdPaperId") if resp2.status_code == 200 else None
    if paper2_id:
        created_paper_ids.append(paper2_id)
    run2_id, rec2 = pir_row_for_submission(sub2_id)
    if run2_id:
        created_run_ids.append(run2_id)
    cur.execute('SELECT "FieldName", "SourceProvider" FROM "PaperFieldProvenance" '
                'WHERE "PaperImportRecordID" = %s ORDER BY "FieldName"', (rec2[0],)) if rec2 else None
    pfp2 = {r[0]: r[1] for r in cur.fetchall()} if rec2 else {}
    expected_pfp2 = {"Title": "CrossRef", "Abstract": "OpenAlex", "PubYear": "CrossRef",
                     "DOI": "CrossRef", "JournalID": "OpenAlex"}

    t2_pass = (
        resp2.status_code == 200 and paper2_id is not None
        and rec2 is not None and rec2[1] == 'CREATED' and rec2[2] == 'RESOLVED' and rec2[3] == paper2_id
        and pfp2 == expected_pfp2
    )
    results['2_approve_created_with_provenance'] = t2_pass
    print(f"\nTest 2 (approve, per-field SourceProvider): status={resp2.status_code} paper_id={paper2_id} "
          f"record_op={rec2[1] if rec2 else None} pfp={pfp2} expected={expected_pfp2} "
          f"-> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: reject -> REJECTED/RESOLVED, no ResearchPaper, no provenance.
    # ------------------------------------------------------------------
    job3_id, doi3 = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t3",
        make_payload(f"{MARKER_DOI_PREFIX}t3", f"{MARKER} T3 title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job3_id}, FakeUser(researcher1, tenant_a))
    sub3_id = views.submissions_list_create(req).data["submissionId"]
    created_submission_ids.append(sub3_id)

    req = make_request(rf, f'/api/paper-submissions/{sub3_id}/reject/',
                        {"reason": "Not relevant to our scope."}, FakeUser(reviewer1, tenant_a))
    resp3 = views.reject_submission(req, sub3_id)
    run3_id, rec3 = pir_row_for_submission(sub3_id)
    if run3_id:
        created_run_ids.append(run3_id)
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "DOI" = %s', (doi3,))
    rp3 = cur.fetchone()
    cur.execute('SELECT COUNT(*) FROM "PaperFieldProvenance" WHERE "ImportRunID" = %s', (run3_id,))
    pfp3_count = cur.fetchone()[0]

    t3_pass = (
        resp3.status_code == 200
        and rec3 is not None and rec3[1] == 'REJECTED' and rec3[2] == 'RESOLVED'
        and rec3[3] is None and rec3[5] == 'rejected_by_reviewer'
        and rp3 is None and pfp3_count == 0
    )
    results['3_reject_no_paper_no_provenance'] = t3_pass
    print(f"\nTest 3 (reject): status={resp3.status_code} record_op={rec3[1] if rec3 else None} "
          f"error_details={rec3[5] if rec3 else None} paper_exists={rp3 is not None} "
          f"pfp_count={pfp3_count} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: REVISED under Phase 3.3, correction 5 -- a DOI that already
    # belongs to a ResearchPaper is now caught at SUBMISSION-CREATION time
    # (paper_now_exists), not left to surface as a generic doi_conflict at
    # approval time the way it did before Phase 3.3's global existence
    # re-check existed. Run FAILED, no PaperImportRecord -- same shape as
    # Test 6's duplicate_active_submission below, since no submission-level
    # outcome exists to attach a record to (create_submission_from_job()
    # raises before the INSERT).
    # ------------------------------------------------------------------
    conflict_doi = f"{MARKER_DOI_PREFIX}t4-conflict"
    conflict_norm = normalize_doi(conflict_doi)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "DOI", "Source",
                                      "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, %s, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, f"{MARKER} T4 pre-existing paper", f"{MARKER.lower()} t4 pre-existing paper", conflict_norm))
    t4_preexisting_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t4_preexisting_paper_id)
    conn.commit()

    job4_id, doi4 = create_succeeded_job(
        tenant_a, researcher1, conflict_doi,
        make_payload(conflict_doi, f"{MARKER} T4 title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job4_id}, FakeUser(researcher1, tenant_a))
    resp4 = views.submissions_list_create(req)

    cur.execute('''
        SELECT "ImportRunID", "Status", "ErrorSummary" FROM "ImportRun"
        WHERE "ImportType" = 'DOI_SUBMISSION' AND "TenantID" = %s AND "InitiatedByUserID" = %s
        ORDER BY "ImportRunID" DESC LIMIT 1
    ''', (tenant_a, researcher1))
    run4_id, run4_status, run4_err = cur.fetchone()
    created_run_ids.append(run4_id)
    cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID" = %s', (run4_id,))
    pir4_count = cur.fetchone()[0]
    cur.execute('SELECT COUNT(*) FROM "PaperSubmission" WHERE "MetadataJobID" = %s', (job4_id,))
    sub4_count = cur.fetchone()[0]

    t4_pass = (
        resp4.status_code == 409 and resp4.data.get("error") == "paper_now_exists"
        and run4_status == 'FAILED' and run4_err == 'paper_now_exists'
        and pir4_count == 0 and sub4_count == 0
    )
    results['4_paper_now_exists_caught_at_submission_creation'] = t4_pass
    print(f"\nTest 4 (paper_now_exists at submission creation, Phase 3.3): status={resp4.status_code} "
          f"error={resp4.data.get('error')} run_status={run4_status} error_summary={run4_err!r} "
          f"pir_count={pir4_count} no_submission_created={sub4_count == 0} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: legacy submission (created WITHOUT a record, bypassing the
    # view layer entirely) approved -> a new legacy ImportRun + a
    # CREATED/RESOLVED record.
    # ------------------------------------------------------------------
    import_provenance.resolve_tenant_for_user(cur, researcher1)  # sanity: module import works
    job5_id, doi5 = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t5-legacy",
        make_payload(f"{MARKER_DOI_PREFIX}t5-legacy", f"{MARKER} T5 legacy title"))
    cur.execute('''
        INSERT INTO "PaperSubmission"
            ("TenantID", "ResearcherUserID", "MetadataJobID", "Doi", "MetadataSnapshot",
             "Status", "ReviewerUserID", "ReviewerScope", "ReviewerDepartmentID")
        SELECT "TenantID", %s, "JobID", "Doi", "ResultPayload", 'PENDING_REVIEW', %s, 'DEPARTMENT', NULL
        FROM "PaperMetadataJob" WHERE "JobID" = %s
        RETURNING "SubmissionID"
    ''', (researcher1, reviewer1, job5_id))
    sub5_id = cur.fetchone()[0]
    created_submission_ids.append(sub5_id)
    conn.commit()

    run5_before, rec5_before = pir_row_for_submission(sub5_id)  # must be None -- no ImportRun exists yet

    req = make_request(rf, f'/api/paper-submissions/{sub5_id}/approve/', {}, FakeUser(reviewer1, tenant_a))
    resp5 = views.approve_submission(req, sub5_id)
    paper5_id = resp5.data.get("createdPaperId") if resp5.status_code == 200 else None
    if paper5_id:
        created_paper_ids.append(paper5_id)
    run5_after, rec5_after = pir_row_for_submission(sub5_id)
    if run5_after:
        created_run_ids.append(run5_after)
    cur.execute('SELECT "ConfigurationSnapshot" FROM "ImportRun" WHERE "ImportRunID"=%s', (run5_after,)) \
        if run5_after else None
    run5_snapshot = cur.fetchone()[0] if run5_after else None

    t5_pass = (
        run5_before is None  # no ImportRun existed before approval
        and resp5.status_code == 200 and paper5_id is not None
        and run5_after is not None
        and run5_snapshot == {"submission_id": sub5_id, "legacy": True}
        and rec5_after is not None and rec5_after[1] == 'CREATED' and rec5_after[2] == 'RESOLVED'
        and rec5_after[3] == paper5_id
    )
    results['5_legacy_submission_creates_legacy_run'] = t5_pass
    print(f"\nTest 5 (legacy submission approved): run_existed_before={run5_before is not None} "
          f"(expected False) status={resp5.status_code} paper_id={paper5_id} "
          f"new_run_snapshot={run5_snapshot} record_op={rec5_after[1] if rec5_after else None} "
          f"-> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: submission validation failure (duplicate_active_submission)
    # -> run FAILED, no PaperImportRecord.
    # ------------------------------------------------------------------
    job6a_id, doi6 = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t6-dup",
        make_payload(f"{MARKER_DOI_PREFIX}t6-dup", f"{MARKER} T6a title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job6a_id}, FakeUser(researcher1, tenant_a))
    sub6a_id = views.submissions_list_create(req).data["submissionId"]
    created_submission_ids.append(sub6a_id)
    run6a_id, _ = pir_row_for_submission(sub6a_id)
    if run6a_id:
        created_run_ids.append(run6a_id)

    job6b_id, _ = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t6-dup",  # SAME doi, same tenant -> still active
        make_payload(f"{MARKER_DOI_PREFIX}t6-dup", f"{MARKER} T6b title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job6b_id}, FakeUser(researcher1, tenant_a))
    resp6b = views.submissions_list_create(req)

    cur.execute('''
        SELECT "ImportRunID", "Status", "ErrorSummary" FROM "ImportRun"
        WHERE "ImportType" = 'DOI_SUBMISSION' AND "TenantID" = %s AND "InitiatedByUserID" = %s
        ORDER BY "ImportRunID" DESC LIMIT 1
    ''', (tenant_a, researcher1))
    run6b_id, run6b_status, run6b_err = cur.fetchone()
    created_run_ids.append(run6b_id)
    cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID" = %s', (run6b_id,))
    pir6b_count = cur.fetchone()[0]

    t6_pass = (
        resp6b.status_code == 409 and resp6b.data.get("error") == "duplicate_active_submission"
        and run6b_status == 'FAILED' and run6b_err == 'duplicate_active_submission'
        and pir6b_count == 0
    )
    results['6_validation_failure_run_failed_no_record'] = t6_pass
    print(f"\nTest 6 (duplicate_active_submission): status={resp6b.status_code} "
          f"run_status={run6b_status} error_summary={run6b_err!r} pir_count={pir6b_count} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: the same DOI submitted, rejected, then submitted again ->
    # two SEPARATE records, each linked to its OWN SubmissionID.
    # ------------------------------------------------------------------
    t7_doi_raw = f"{MARKER_DOI_PREFIX}t7-resubmit"
    job7a_id, doi7 = create_succeeded_job(
        tenant_a, researcher1, t7_doi_raw, make_payload(t7_doi_raw, f"{MARKER} T7a title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job7a_id}, FakeUser(researcher1, tenant_a))
    sub7a_id = views.submissions_list_create(req).data["submissionId"]
    created_submission_ids.append(sub7a_id)
    run7a_id, _ = pir_row_for_submission(sub7a_id)
    if run7a_id:
        created_run_ids.append(run7a_id)

    req = make_request(rf, f'/api/paper-submissions/{sub7a_id}/reject/',
                        {"reason": "First pass, reject."}, FakeUser(reviewer1, tenant_a))
    views.reject_submission(req, sub7a_id)
    _, rec7a = pir_row_for_submission(sub7a_id)

    job7b_id, _ = create_succeeded_job(
        tenant_a, researcher1, t7_doi_raw,  # SAME doi -- the first is REJECTED (not active), so this is allowed
        make_payload(t7_doi_raw, f"{MARKER} T7b title"))
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job7b_id}, FakeUser(researcher1, tenant_a))
    resp7b = views.submissions_list_create(req)
    sub7b_id = resp7b.data.get("submissionId") if resp7b.status_code == 201 else None
    if sub7b_id:
        created_submission_ids.append(sub7b_id)
    run7b_id, rec7b = pir_row_for_submission(sub7b_id) if sub7b_id else (None, None)
    if run7b_id:
        created_run_ids.append(run7b_id)

    t7_pass = (
        rec7a is not None and rec7a[1] == 'REJECTED'
        and resp7b.status_code == 201 and sub7b_id is not None and sub7b_id != sub7a_id
        and run7b_id is not None and run7b_id != run7a_id
        and rec7b is not None and rec7b[1] == 'PENDING_APPROVAL'
    )
    results['7_resubmit_same_doi_two_separate_records'] = t7_pass
    print(f"\nTest 7 (reject then resubmit, same DOI): sub_a={sub7a_id} (rejected={rec7a[1] if rec7a else None}) "
          f"sub_b_status={resp7b.status_code} sub_b={sub7b_id} run_a={run7a_id} run_b={run7b_id} "
          f"rec_b_op={rec7b[1] if rec7b else None} -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: double approval -> illegal_transition, the record is
    # completely unchanged (uses Test 2's already-approved submission).
    # ------------------------------------------------------------------
    _, rec8_before = pir_row_for_submission(sub2_id)
    req = make_request(rf, f'/api/paper-submissions/{sub2_id}/approve/', {}, FakeUser(reviewer1, tenant_a))
    resp8 = views.approve_submission(req, sub2_id)
    _, rec8_after = pir_row_for_submission(sub2_id)

    t8_pass = (
        resp8.status_code == 409 and resp8.data.get("error") == "illegal_transition"
        and rec8_after == rec8_before
    )
    results['8_double_approval_record_unchanged'] = t8_pass
    print(f"\nTest 8 (double approval): status={resp8.status_code} error={resp8.data.get('error')} "
          f"record_before={rec8_before} record_after={rec8_after} -> {'PASS' if t8_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 9: two tenants -> each record's TenantID is correct.
    # ------------------------------------------------------------------
    researcher9b, reviewer9b = make_researcher_reviewer_pair(tenant_b)
    job9a_id, doi9a = create_succeeded_job(
        tenant_a, researcher1, f"{MARKER_DOI_PREFIX}t9a", make_payload(f"{MARKER_DOI_PREFIX}t9a", f"{MARKER} T9a"))
    job9b_id, doi9b = create_succeeded_job(
        tenant_b, researcher9b, f"{MARKER_DOI_PREFIX}t9b", make_payload(f"{MARKER_DOI_PREFIX}t9b", f"{MARKER} T9b"))

    req = make_request(rf, '/api/paper-submissions/', {"jobId": job9a_id}, FakeUser(researcher1, tenant_a))
    sub9a_id = views.submissions_list_create(req).data["submissionId"]
    created_submission_ids.append(sub9a_id)
    req = make_request(rf, '/api/paper-submissions/', {"jobId": job9b_id}, FakeUser(researcher9b, tenant_b))
    sub9b_id = views.submissions_list_create(req).data["submissionId"]
    created_submission_ids.append(sub9b_id)

    run9a_id, rec9a = pir_row_for_submission(sub9a_id)
    run9b_id, rec9b = pir_row_for_submission(sub9b_id)
    for rid in (run9a_id, run9b_id):
        if rid:
            created_run_ids.append(rid)
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run9a_id,))
    run9a_tenant = cur.fetchone()[0]
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run9b_id,))
    run9b_tenant = cur.fetchone()[0]

    t9_pass = (
        rec9a is not None and rec9a[4] == tenant_a and run9a_tenant == tenant_a
        and rec9b is not None and rec9b[4] == tenant_b and run9b_tenant == tenant_b
    )
    results['9_two_tenants_correct_tenant_id'] = t9_pass
    print(f"\nTest 9 (two tenants): rec_a_tenant={rec9a[4] if rec9a else None} (expected {tenant_a}) "
          f"run_a_tenant={run9a_tenant} rec_b_tenant={rec9b[4] if rec9b else None} (expected {tenant_b}) "
          f"run_b_tenant={run9b_tenant} -> {'PASS' if t9_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order).
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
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
    if created_journal_ids:
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', (created_journal_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "AuditLog" WHERE "Action" LIKE \'paper_submission.%%\' '
                    'AND "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs, "
          f"{len(created_submission_ids)} submissions, {len(created_job_ids)} jobs, "
          f"{len(created_user_ids)} users, {len(created_dept_ids)} departments, "
          f"{len(created_journal_ids)} journals.")

    # Marker-based safety sweep for anything a failed assertion kept us
    # from capturing above.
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
    cur.execute('SELECT "JournalName" FROM "Journals" WHERE "JournalName" LIKE %s', (f'{MARKER}%',))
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
