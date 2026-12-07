# Phase 3.3 -- Backend Slice 2: CLAIM flow + researcher author position.
# Covers check_doi(), create_submission_from_job()'s NEW/CLAIM branching
# and re-verification, and approve_submission()'s author-linking (NEW:
# self-identified/self-added; CLAIM: claim/self-added) and SKIPPED-not-
# CREATED provenance for a CLAIM.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_paper_submission_claim_and_author_position.py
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
from analytics import paper_metadata_views as metadata_views  # noqa: E402
from analytics import affiliation_auto_verify  # noqa: E402

# Phase 3.6, Slice 2: approve_submission() now also schedules a background
# affiliation-verify subprocess on_commit for every approval it writes.
# This file calls the real view many times to exercise CLAIM/author-order
# logic, not that trigger (which has its own dedicated tests) -- disabled
# for this whole script's run so it never spawns real subprocesses against
# fake test DOIs. A plain monkeypatch (not unittest.mock.patch) is enough:
# this is a standalone script that exits right after main(), so there is
# nothing to restore.
affiliation_auto_verify.trigger_verify_for_paper = lambda paper_id: None

TABLES =["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals",
          "PaperMetadataJob", "PaperSubmission", "PaperSubmissionReview",
          "Department", "Works_In", "Researcher", "Tenant", "Users"]

MARKER = "[TEST-CLAIM]"
MARKER_DOI_PREFIX = "10.9999/test-claim-"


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
    def __init__(self, user_id, tenant_id, permissions=(), orcid_id=None):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True
        self._permissions = set(permissions)
        self.orcid_id = orcid_id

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
    # Fixture helpers
    # ------------------------------------------------------------------
    def create_user(tenant_id):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-CLAIMTEST{n:03d}", tenant_id))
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

    def make_payload(doi, title, authors=None):
        return {
            "paper_title": title, "journal": None, "issn": None, "publisher": None,
            "year": 2024, "doi": doi, "type": "journal-article",
            "authors": authors if authors is not None else [{"name": "A. Author", "orcid": None, "affiliation": None}],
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

    def create_existing_paper(tenant_id, raw_doi, title, authors):
        """authors: list of (name, user_id_or_None). Returns
        (paper_id, normalized_doi, [author_link_id, ...] in the same order)."""
        normalized_doi = normalize_doi(raw_doi)
        norm_title = title.lower()
        cur.execute('''
            INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "DOI", "Source",
                                          "ScrapedAt", "IsVerified")
            VALUES (%s, %s, %s, %s, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
        ''', (tenant_id, title, norm_title, normalized_doi))
        paper_id = cur.fetchone()[0]
        created_paper_ids.append(paper_id)
        link_ids = []
        for order, (name, user_id) in enumerate(authors, start=1):
            cur.execute('''
                INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                                        "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified")
                VALUES (%s, %s, %s, FALSE, %s, 'seed', %s, FALSE)
                RETURNING "AuthorLinkID"
            ''', (user_id, paper_id, order, 1.0 if user_id is not None else 0.0, name))
            link_ids.append(cur.fetchone()[0])
        conn.commit()
        return paper_id, normalized_doi, link_ids

    def submit(researcher_id, tenant_id, raw_doi, title, *, submission_type="NEW",
               researcher_author_order=None, claimed_author_id=None, existing_paper_id=None,
               authors=None):
        job_id, _ = create_succeeded_job(tenant_id, researcher_id, raw_doi,
                                          make_payload(raw_doi, title, authors=authors))
        body = {"jobId": job_id, "submissionType": submission_type}
        if researcher_author_order is not None:
            body["researcherAuthorOrder"] = researcher_author_order
        if claimed_author_id is not None:
            body["claimedAuthorId"] = claimed_author_id
        if existing_paper_id is not None:
            body["existingPaperId"] = existing_paper_id
        req = make_request(rf, '/api/paper-submissions/', body, FakeUser(researcher_id, tenant_id))
        resp = views.submissions_list_create(req)
        if resp.status_code == 201:
            created_submission_ids.append(resp.data["submissionId"])
        return resp

    def author_rows(paper_id):
        cur.execute(
            'SELECT "AuthorLinkID", "AuthorOrder", "UserID", "MappingCriteria", "MappingConfidence", '
            '"AuthorNameRaw", "Is_Verified" '
            'FROM "Authors" WHERE "PaperID" = %s ORDER BY "AuthorOrder" ASC', (paper_id,),
        )
        return cur.fetchall()

    def pir_for_submission(submission_id):
        cur.execute(
            'SELECT "ImportRunID" FROM "ImportRun" WHERE "ConfigurationSnapshot" ->> \'submission_id\' = %s',
            (str(submission_id),),
        )
        row = cur.fetchone()
        if row is None:
            return None, None
        run_id = row[0]
        created_run_ids.append(run_id)
        cur.execute(
            'SELECT "RecordID", "OperationType", "Status", "PaperID" '
            'FROM "PaperImportRecord" WHERE "ImportRunID" = %s', (run_id,),
        )
        return run_id, cur.fetchone()

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: check_doi on an unknown DOI returns existingPaper=None.
    # ------------------------------------------------------------------
    unknown_doi = f"{MARKER_DOI_PREFIX}unknown1"
    req = make_get_request(rf, '/api/paper-submissions/check-doi/', {"doi": unknown_doi},
                            FakeUser(create_user(tenant_a), tenant_a))
    resp1 = views.check_doi(req)
    t1_pass = resp1.status_code == 200 and resp1.data["existingPaper"] is None
    results['1_check_doi_unknown_returns_null'] = t1_pass
    print(f"\nTest 1 (check-doi, unknown DOI): status={resp1.status_code} "
          f"existingPaper={resp1.data.get('existingPaper')} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: check_doi on a known DOI returns the paper + authors with
    # correct hasUser flags, AND (bug fix, 2026-12-07) its journal/year --
    # the CLAIM preview dialog needs these to show the paper it already
    # has on file, instead of a fresh (and sometimes thin) provider lookup.
    # ------------------------------------------------------------------
    user2 = create_user(tenant_a)
    paper2_id, doi2, links2 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t2", f"{MARKER} T2 Existing Paper",
        [("Claimed Author", user2), ("Unclaimed Author", None)],
    )
    cur.execute('''
        INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"
    ''', (f"{MARKER} T2 Journal",))
    journal2_id = cur.fetchone()[0]
    cur.execute('UPDATE "ResearchPaper" SET "JournalID" = %s, "PubYear" = %s WHERE "PaperID" = %s',
                (journal2_id, 2018, paper2_id))
    conn.commit()
    req = make_get_request(rf, '/api/paper-submissions/check-doi/', {"doi": f"{MARKER_DOI_PREFIX}t2"},
                            FakeUser(create_user(tenant_a), tenant_a))
    resp2 = views.check_doi(req)
    existing2 = resp2.data.get("existingPaper") or {}
    authors2 = {a["authorId"]: a["hasUser"] for a in existing2.get("authors", [])}
    t2_pass = (
        resp2.status_code == 200 and existing2.get("paperId") == paper2_id
        and authors2.get(links2[0]) is True and authors2.get(links2[1]) is False
        and existing2.get("journal") == f"{MARKER} T2 Journal" and existing2.get("year") == 2018
    )
    results['2_check_doi_known_returns_paper_and_authors'] = t2_pass
    print(f"\nTest 2 (check-doi, known DOI): status={resp2.status_code} paperId={existing2.get('paperId')} "
          f"authors={authors2} journal={existing2.get('journal')} year={existing2.get('year')} "
          f"-> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2b: check_doi on a paper with JournalID IS NULL -- journal/year
    # must come back None, not crash (LEFT JOIN, not INNER JOIN).
    # ------------------------------------------------------------------
    paper2b_id, doi2b, _ = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t2b", f"{MARKER} T2b No-Journal Paper", [("Solo Author", None)],
    )
    req = make_get_request(rf, '/api/paper-submissions/check-doi/', {"doi": f"{MARKER_DOI_PREFIX}t2b"},
                            FakeUser(create_user(tenant_a), tenant_a))
    resp2b = views.check_doi(req)
    existing2b = resp2b.data.get("existingPaper") or {}
    t2b_pass = (
        resp2b.status_code == 200 and existing2b.get("paperId") == paper2b_id
        and existing2b.get("journal") is None and existing2b.get("year") is None
    )
    results['2b_check_doi_no_journal_returns_null_not_crash'] = t2b_pass
    print(f"\nTest 2b (check-doi, JournalID IS NULL): status={resp2b.status_code} "
          f"journal={existing2b.get('journal')} year={existing2b.get('year')} -> {'PASS' if t2b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: NEW submission, researcherAuthorOrder=2 -> on approval, the
    # Authors row at AuthorOrder=2 gets UserID + MappingCriteria=
    # 'doi_submission_self_identified', MappingConfidence=1.0.
    # ------------------------------------------------------------------
    researcher3, reviewer3 = make_researcher_reviewer_pair(tenant_a)
    resp3_sub = submit(researcher3, tenant_a, f"{MARKER_DOI_PREFIX}t3", f"{MARKER} T3",
                        researcher_author_order=2,
                        authors=[{"name": "First Author"}, {"name": "Second Author (me)"}])
    sub3_id = resp3_sub.data["submissionId"]
    req = make_request(rf, f'/api/paper-submissions/{sub3_id}/approve/', {}, FakeUser(reviewer3, tenant_a))
    resp3 = views.approve_submission(req, sub3_id)
    paper3_id = resp3.data.get("createdPaperId")
    if paper3_id:
        created_paper_ids.append(paper3_id)
    rows3 = author_rows(paper3_id) if paper3_id else []
    row3_match = next((r for r in rows3 if r[1] == 2), None)

    t3_pass = (
        resp3_sub.status_code == 201 and resp3.status_code == 200
        and row3_match is not None and row3_match[2] == researcher3
        and row3_match[3] == 'doi_submission_self_identified' and row3_match[4] == 1.0
        and row3_match[6] is True  # Is_Verified -- the reviewer's approval IS the verification
        and len(rows3) == 2  # no extra row appended
    )
    results['3_new_self_identified_author_position'] = t3_pass
    print(f"\nTest 3 (NEW, researcherAuthorOrder=2): sub_status={resp3_sub.status_code} "
          f"approve_status={resp3.status_code} row_at_order_2={row3_match} total_authors={len(rows3)} "
          f"-> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: NEW submission, researcherAuthorOrder=None ("not in the
    # list") -> on approval, a NEW Authors row is appended with UserID
    # set and MappingCriteria='doi_submission_self_added'.
    # ------------------------------------------------------------------
    researcher4, reviewer4 = make_researcher_reviewer_pair(tenant_a)
    resp4_sub = submit(researcher4, tenant_a, f"{MARKER_DOI_PREFIX}t4", f"{MARKER} T4",
                        authors=[{"name": "Only Listed Author"}])
    sub4_id = resp4_sub.data["submissionId"]
    req = make_request(rf, f'/api/paper-submissions/{sub4_id}/approve/', {}, FakeUser(reviewer4, tenant_a))
    resp4 = views.approve_submission(req, sub4_id)
    paper4_id = resp4.data.get("createdPaperId")
    if paper4_id:
        created_paper_ids.append(paper4_id)
    rows4 = author_rows(paper4_id) if paper4_id else []
    appended4 = next((r for r in rows4 if r[2] == researcher4), None)

    t4_pass = (
        resp4.status_code == 200 and len(rows4) == 2
        and appended4 is not None and appended4[1] == 2
        and appended4[3] == 'doi_submission_self_added' and appended4[4] == 1.0
        and appended4[6] is True  # Is_Verified
    )
    results['4_new_not_in_list_self_added'] = t4_pass
    print(f"\nTest 4 (NEW, researcherAuthorOrder=None): approve_status={resp4.status_code} "
          f"total_authors={len(rows4)} appended_row={appended4} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: NEW submission, researcherAuthorOrder out of range ->
    # invalid_author_order at submission-creation time.
    # ------------------------------------------------------------------
    researcher5, _ = make_researcher_reviewer_pair(tenant_a)
    resp5 = submit(researcher5, tenant_a, f"{MARKER_DOI_PREFIX}t5", f"{MARKER} T5",
                    researcher_author_order=5, authors=[{"name": "Only One"}])
    t5_pass = resp5.status_code == 400 and resp5.data.get("error") == "invalid_author_order"
    results['5_new_invalid_author_order_rejected'] = t5_pass
    print(f"\nTest 5 (NEW, out-of-range researcherAuthorOrder): status={resp5.status_code} "
          f"error={resp5.data.get('error')} -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5b: bug fix (2026-12-07) -- NEW submission whose metadata job
    # payload has authors=[] (the provider returned a title but no author
    # list -- see lookups/core.py's own _has_value() comment on why this
    # is a real, reachable case). A manually-typed researcherAuthorOrder
    # must be ACCEPTED at submission-creation time (nothing to bound it
    # against) and, at approval time, must INSERT a fresh Authors row at
    # that AuthorOrder instead of crashing on the UPDATE-matches-nothing
    # path (_create_paper_from_snapshot() created zero Authors rows for an
    # empty authors payload).
    # ------------------------------------------------------------------
    researcher5b, reviewer5b = make_researcher_reviewer_pair(tenant_a)
    resp5b_sub = submit(researcher5b, tenant_a, f"{MARKER_DOI_PREFIX}t5b", f"{MARKER} T5b",
                         researcher_author_order=1, authors=[])
    sub5b_id = resp5b_sub.data.get("submissionId")
    if resp5b_sub.status_code == 201:
        created_submission_ids.append(sub5b_id)
    resp5b_approve = None
    rows5b = []
    if sub5b_id is not None:
        req = make_request(rf, f'/api/paper-submissions/{sub5b_id}/approve/', {}, FakeUser(reviewer5b, tenant_a))
        resp5b_approve = views.approve_submission(req, sub5b_id)
        paper5b_id = resp5b_approve.data.get("createdPaperId")
        if paper5b_id:
            created_paper_ids.append(paper5b_id)
            rows5b = author_rows(paper5b_id)
    t5b_pass = (
        resp5b_sub.status_code == 201
        and resp5b_approve is not None and resp5b_approve.status_code == 200
        and len(rows5b) == 1 and rows5b[0][1] == 1 and rows5b[0][2] == researcher5b
        and rows5b[0][3] == 'doi_submission_self_identified' and rows5b[0][4] == 1.0
        and rows5b[0][6] is True  # Is_Verified
    )
    results['5b_new_empty_authors_manual_position_accepted'] = t5b_pass
    print(f"\nTest 5b (NEW, authors=[], manual researcherAuthorOrder=1): sub_status={resp5b_sub.status_code} "
          f"approve_status={resp5b_approve.status_code if resp5b_approve else None} "
          f"authors_rows={rows5b} -> {'PASS' if t5b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: NEW submission created when the DOI does NOT yet exist, but
    # the paper is created by someone else before APPROVAL -> approval
    # fails with paper_now_exists (the race window correction-5 covers at
    # approval time, distinct from Slice 4's submission-time coverage).
    # ------------------------------------------------------------------
    researcher6, reviewer6 = make_researcher_reviewer_pair(tenant_a)
    resp6_sub = submit(researcher6, tenant_a, f"{MARKER_DOI_PREFIX}t6", f"{MARKER} T6")
    sub6_id = resp6_sub.data["submissionId"]
    # Someone else creates a real paper for this DOI in the meantime.
    race6_paper_id, _, _ = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t6", f"{MARKER} T6 raced-in paper", [("Someone Else", None)])

    req = make_request(rf, f'/api/paper-submissions/{sub6_id}/approve/', {}, FakeUser(reviewer6, tenant_a))
    resp6 = views.approve_submission(req, sub6_id)
    _, rec6 = pir_for_submission(sub6_id)

    t6_pass = (
        resp6_sub.status_code == 201
        and resp6.status_code == 409 and resp6.data.get("error") == "paper_now_exists"
        and rec6 is not None and rec6[1] == 'PENDING_APPROVAL'  # unchanged, never touched
    )
    results['6_new_paper_now_exists_at_approval_race'] = t6_pass
    print(f"\nTest 6 (NEW, DOI claimed by a race before approval): sub_status={resp6_sub.status_code} "
          f"approve_status={resp6.status_code} error={resp6.data.get('error')} "
          f"record_still_pending={rec6[1] if rec6 else None} -> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: CLAIM submission, claimedAuthorId pointing at an UNCLAIMED
    # (hasUser=false) row -> on approval, that row gets UserID +
    # MappingCriteria='doi_submission_claim'; PaperImportRecord becomes
    # SKIPPED/RESOLVED with the EXISTING PaperID; NO PaperFieldProvenance
    # rows written; CreatedPaperID is set to the existing paper too.
    # ------------------------------------------------------------------
    researcher7, reviewer7 = make_researcher_reviewer_pair(tenant_a)
    paper7_id, doi7_norm, links7 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t7", f"{MARKER} T7 Existing Paper",
        [("Already Claimed", create_user(tenant_a)), ("Not Yet Claimed", None)],
    )
    resp7_sub = submit(researcher7, tenant_a, f"{MARKER_DOI_PREFIX}t7", f"{MARKER} T7 (ignored, claim)",
                        submission_type="CLAIM", existing_paper_id=paper7_id, claimed_author_id=links7[1])
    sub7_id = resp7_sub.data["submissionId"] if resp7_sub.status_code == 201 else None
    if sub7_id:
        created_submission_ids.append(sub7_id) if sub7_id not in created_submission_ids else None

    req = make_request(rf, f'/api/paper-submissions/{sub7_id}/approve/', {}, FakeUser(reviewer7, tenant_a))
    resp7 = views.approve_submission(req, sub7_id) if sub7_id else None
    rows7 = author_rows(paper7_id)
    claimed_row7 = next((r for r in rows7 if r[0] == links7[1]), None)
    cur.execute('SELECT "CreatedPaperID" FROM "PaperSubmission" WHERE "SubmissionID" = %s', (sub7_id,))
    sub7_created_paper = cur.fetchone()[0] if sub7_id else None
    run7_id, rec7 = pir_for_submission(sub7_id) if sub7_id else (None, None)
    cur.execute('SELECT COUNT(*) FROM "PaperFieldProvenance" WHERE "ImportRunID" = %s', (run7_id,)) if run7_id else None
    pfp7_count = cur.fetchone()[0] if run7_id else None

    t7_pass = (
        resp7_sub.status_code == 201 and resp7 is not None and resp7.status_code == 200
        and len(rows7) == 2  # no row appended
        and claimed_row7 is not None and claimed_row7[2] == researcher7
        and claimed_row7[3] == 'doi_submission_claim' and claimed_row7[4] == 1.0
        and claimed_row7[6] is True  # Is_Verified
        and sub7_created_paper == paper7_id
        and rec7 is not None and rec7[1] == 'SKIPPED' and rec7[2] == 'RESOLVED' and rec7[3] == paper7_id
        and pfp7_count == 0
    )
    results['7_claim_existing_author_selected'] = t7_pass
    print(f"\nTest 7 (CLAIM, existing unclaimed author): sub_status={resp7_sub.status_code} "
          f"approve_status={resp7.status_code if resp7 else None} claimed_row={claimed_row7} "
          f"created_paper_id={sub7_created_paper} record_op={rec7[1] if rec7 else None} "
          f"pfp_count={pfp7_count} -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: CLAIM submission, claimedAuthorId=None ("not in the list")
    # -> on approval, a NEW Authors row is appended to the EXISTING
    # paper, MappingCriteria='doi_submission_self_added'.
    # ------------------------------------------------------------------
    researcher8, reviewer8 = make_researcher_reviewer_pair(tenant_a)
    paper8_id, doi8_norm, links8 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t8", f"{MARKER} T8 Existing Paper", [("Original Author", None)])
    resp8_sub = submit(researcher8, tenant_a, f"{MARKER_DOI_PREFIX}t8", f"{MARKER} T8",
                        submission_type="CLAIM", existing_paper_id=paper8_id)
    sub8_id = resp8_sub.data["submissionId"] if resp8_sub.status_code == 201 else None

    req = make_request(rf, f'/api/paper-submissions/{sub8_id}/approve/', {}, FakeUser(reviewer8, tenant_a))
    resp8 = views.approve_submission(req, sub8_id) if sub8_id else None
    rows8 = author_rows(paper8_id)
    appended8 = next((r for r in rows8 if r[2] == researcher8), None)

    t8_pass = (
        resp8_sub.status_code == 201 and resp8 is not None and resp8.status_code == 200
        and len(rows8) == 2 and appended8 is not None
        and appended8[3] == 'doi_submission_self_added' and appended8[4] == 1.0
        and appended8[6] is True  # Is_Verified
    )
    results['8_claim_not_in_list_self_added'] = t8_pass
    print(f"\nTest 8 (CLAIM, claimedAuthorId=None): sub_status={resp8_sub.status_code} "
          f"approve_status={resp8.status_code if resp8 else None} appended_row={appended8} "
          f"total_authors={len(rows8)} -> {'PASS' if t8_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 9: CLAIM submission, claimedAuthorId pointing at an ALREADY-
    # claimed (hasUser=true) row -> invalid_claimed_author at
    # submission-creation time.
    # ------------------------------------------------------------------
    researcher9, _ = make_researcher_reviewer_pair(tenant_a)
    paper9_id, doi9_norm, links9 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t9", f"{MARKER} T9 Existing Paper",
        [("Already Has A User", create_user(tenant_a))])
    resp9 = submit(researcher9, tenant_a, f"{MARKER_DOI_PREFIX}t9", f"{MARKER} T9",
                    submission_type="CLAIM", existing_paper_id=paper9_id, claimed_author_id=links9[0])
    t9_pass = resp9.status_code == 400 and resp9.data.get("error") == "invalid_claimed_author"
    results['9_claim_invalid_claimed_author_rejected'] = t9_pass
    print(f"\nTest 9 (CLAIM, claimedAuthorId already has a UserID): status={resp9.status_code} "
          f"error={resp9.data.get('error')} -> {'PASS' if t9_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 10: CLAIM submission naming the WRONG existingPaperId (stale
    # preview) -> existing_paper_mismatch.
    # ------------------------------------------------------------------
    researcher10, _ = make_researcher_reviewer_pair(tenant_a)
    paper10_id, doi10_norm, _ = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t10", f"{MARKER} T10 Existing Paper", [("Author", None)])
    resp10 = submit(researcher10, tenant_a, f"{MARKER_DOI_PREFIX}t10", f"{MARKER} T10",
                     submission_type="CLAIM", existing_paper_id=paper10_id + 999999)
    t10_pass = resp10.status_code == 409 and resp10.data.get("error") == "existing_paper_mismatch"
    results['10_claim_existing_paper_mismatch_rejected'] = t10_pass
    print(f"\nTest 10 (CLAIM, wrong existingPaperId): status={resp10.status_code} "
          f"error={resp10.data.get('error')} -> {'PASS' if t10_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 11: CLAIM submission for a DOI that has NO ResearchPaper at
    # all -> paper_not_found_for_claim.
    # ------------------------------------------------------------------
    researcher11, _ = make_researcher_reviewer_pair(tenant_a)
    resp11 = submit(researcher11, tenant_a, f"{MARKER_DOI_PREFIX}t11", f"{MARKER} T11",
                     submission_type="CLAIM", existing_paper_id=1)
    t11_pass = resp11.status_code == 404 and resp11.data.get("error") == "paper_not_found_for_claim"
    results['11_claim_no_existing_paper_rejected'] = t11_pass
    print(f"\nTest 11 (CLAIM, DOI has no ResearchPaper): status={resp11.status_code} "
          f"error={resp11.data.get('error')} -> {'PASS' if t11_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 12: two DIFFERENT co-authors can each have an active CLAIM on
    # the SAME existing paper at the same time (uq_paper_submission_active_claim
    # is scoped by ResearcherUserID, not just the paper).
    # ------------------------------------------------------------------
    researcher12a, _ = make_researcher_reviewer_pair(tenant_a)
    researcher12b, _ = make_researcher_reviewer_pair(tenant_a)
    paper12_id, doi12_norm, links12 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t12", f"{MARKER} T12 Existing Paper",
        [("Author A", None), ("Author B", None)])
    resp12a = submit(researcher12a, tenant_a, f"{MARKER_DOI_PREFIX}t12", f"{MARKER} T12a",
                      submission_type="CLAIM", existing_paper_id=paper12_id, claimed_author_id=links12[0])
    resp12b = submit(researcher12b, tenant_a, f"{MARKER_DOI_PREFIX}t12", f"{MARKER} T12b",
                      submission_type="CLAIM", existing_paper_id=paper12_id, claimed_author_id=links12[1])

    t12_pass = resp12a.status_code == 201 and resp12b.status_code == 201
    results['12_claim_two_coauthors_same_paper_both_allowed'] = t12_pass
    print(f"\nTest 12 (two co-authors, same paper, concurrent CLAIMs): "
          f"a_status={resp12a.status_code} b_status={resp12b.status_code} -> {'PASS' if t12_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 13: the SAME researcher cannot have a second active CLAIM on
    # the SAME paper while one is already active -> duplicate_active_claim.
    # ------------------------------------------------------------------
    researcher13, _ = make_researcher_reviewer_pair(tenant_a)
    paper13_id, doi13_norm, links13 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t13", f"{MARKER} T13 Existing Paper",
        [("Author A", None), ("Author B", None)])
    resp13a = submit(researcher13, tenant_a, f"{MARKER_DOI_PREFIX}t13", f"{MARKER} T13a",
                      submission_type="CLAIM", existing_paper_id=paper13_id, claimed_author_id=links13[0])
    resp13b = submit(researcher13, tenant_a, f"{MARKER_DOI_PREFIX}t13", f"{MARKER} T13b",
                      submission_type="CLAIM", existing_paper_id=paper13_id, claimed_author_id=links13[1])

    t13_pass = (
        resp13a.status_code == 201
        and resp13b.status_code == 409 and resp13b.data.get("error") == "duplicate_active_claim"
    )
    results['13_claim_same_researcher_duplicate_blocked'] = t13_pass
    print(f"\nTest 13 (same researcher, second active CLAIM on same paper): "
          f"a_status={resp13a.status_code} b_status={resp13b.status_code} b_error={resp13b.data.get('error')} "
          f"-> {'PASS' if t13_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 14: race defense at APPROVAL time -- the chosen Authors row is
    # claimed by someone else (UserID set directly) between submission
    # and approval -> author_already_claimed, nothing else changes.
    # ------------------------------------------------------------------
    researcher14, reviewer14 = make_researcher_reviewer_pair(tenant_a)
    paper14_id, doi14_norm, links14 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t14", f"{MARKER} T14 Existing Paper", [("Author", None)])
    resp14_sub = submit(researcher14, tenant_a, f"{MARKER_DOI_PREFIX}t14", f"{MARKER} T14",
                         submission_type="CLAIM", existing_paper_id=paper14_id, claimed_author_id=links14[0])
    sub14_id = resp14_sub.data["submissionId"] if resp14_sub.status_code == 201 else None
    # Someone else claims that exact row in the meantime.
    other14 = create_user(tenant_a)
    cur.execute('UPDATE "Authors" SET "UserID" = %s WHERE "AuthorLinkID" = %s', (other14, links14[0]))
    conn.commit()

    req = make_request(rf, f'/api/paper-submissions/{sub14_id}/approve/', {}, FakeUser(reviewer14, tenant_a))
    resp14 = views.approve_submission(req, sub14_id) if sub14_id else None
    cur.execute('SELECT "Status", "CreatedPaperID" FROM "PaperSubmission" WHERE "SubmissionID" = %s', (sub14_id,))
    sub14_status, sub14_paper = cur.fetchone() if sub14_id else (None, None)

    t14_pass = (
        resp14_sub.status_code == 201 and resp14 is not None
        and resp14.status_code == 409 and resp14.data.get("error") == "author_already_claimed"
        and sub14_status == 'PENDING_REVIEW' and sub14_paper is None
    )
    results['14_claim_approval_race_author_already_claimed'] = t14_pass
    print(f"\nTest 14 (CLAIM approval race, author claimed meanwhile): sub_status={resp14_sub.status_code} "
          f"approve_status={resp14.status_code if resp14 else None} error={resp14.data.get('error') if resp14 else None} "
          f"submission_status={sub14_status} -> {'PASS' if t14_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 15 (review fix 1, real bug): a researcher who is ALREADY
    # linked to a paper (via a different Authors row) is blocked from
    # claiming ANOTHER row on the SAME paper, at SUBMISSION-creation
    # time -- already_linked.
    # ------------------------------------------------------------------
    researcher15, _ = make_researcher_reviewer_pair(tenant_a)
    paper15_id, doi15_norm, links15 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t15", f"{MARKER} T15 Existing Paper",
        [("Already Linked (me)", researcher15), ("Unclaimed Row", None)],
    )
    resp15 = submit(researcher15, tenant_a, f"{MARKER_DOI_PREFIX}t15", f"{MARKER} T15",
                     submission_type="CLAIM", existing_paper_id=paper15_id, claimed_author_id=links15[1])
    t15_pass = resp15.status_code == 409 and resp15.data.get("error") == "already_linked"
    results['15_claim_already_linked_rejected_at_submission'] = t15_pass
    print(f"\nTest 15 (CLAIM, researcher already linked to paper via a different row): "
          f"status={resp15.status_code} error={resp15.data.get('error')} -> {'PASS' if t15_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 16 (review fix 1, real bug): a researcher submits a valid
    # CLAIM, then becomes linked to the SAME paper via a DIFFERENT
    # Authors row before approval (e.g. a second, independent claim
    # approved first) -- approval must return already_linked, NOT a bare
    # 500 from a uq_authors_user_paper IntegrityError, and must make NO
    # writes (submission stays PENDING_REVIEW, CreatedPaperID stays NULL).
    # ------------------------------------------------------------------
    researcher16, reviewer16 = make_researcher_reviewer_pair(tenant_a)
    paper16_id, doi16_norm, links16 = create_existing_paper(
        tenant_a, f"{MARKER_DOI_PREFIX}t16", f"{MARKER} T16 Existing Paper",
        [("Row To Claim", None), ("Row Linked Meanwhile", None)],
    )
    resp16_sub = submit(researcher16, tenant_a, f"{MARKER_DOI_PREFIX}t16", f"{MARKER} T16",
                         submission_type="CLAIM", existing_paper_id=paper16_id, claimed_author_id=links16[0])
    sub16_id = resp16_sub.data["submissionId"] if resp16_sub.status_code == 201 else None
    # The researcher becomes linked to the SAME paper via the OTHER row,
    # through some other path, in the time between submission and approval.
    cur.execute('UPDATE "Authors" SET "UserID" = %s WHERE "AuthorLinkID" = %s', (researcher16, links16[1]))
    conn.commit()

    req = make_request(rf, f'/api/paper-submissions/{sub16_id}/approve/', {}, FakeUser(reviewer16, tenant_a))
    resp16 = views.approve_submission(req, sub16_id) if sub16_id else None
    cur.execute('SELECT "Status", "CreatedPaperID" FROM "PaperSubmission" WHERE "SubmissionID" = %s', (sub16_id,))
    sub16_status, sub16_paper = cur.fetchone() if sub16_id else (None, None)
    cur.execute('SELECT "UserID" FROM "Authors" WHERE "AuthorLinkID" = %s', (links16[0],))
    row16_untouched = cur.fetchone()[0] is None  # the row the CLAIM targeted must remain unclaimed

    t16_pass = (
        resp16_sub.status_code == 201 and resp16 is not None
        and resp16.status_code == 409 and resp16.data.get("error") == "already_linked"
        and sub16_status == 'PENDING_REVIEW' and sub16_paper is None
        and row16_untouched
    )
    results['16_claim_approval_race_already_linked'] = t16_pass
    print(f"\nTest 16 (CLAIM approval race, researcher linked via a different row meanwhile): "
          f"sub_status={resp16_sub.status_code} approve_status={resp16.status_code if resp16 else None} "
          f"error={resp16.data.get('error') if resp16 else None} submission_status={sub16_status} "
          f"target_row_untouched={row16_untouched} -> {'PASS' if t16_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 17 (review fix 5): Submission.to_dict() exposes
    # researcherNotInAuthorList, derived from whichever selector field
    # applies to the submission's own SubmissionType -- reusing the
    # already-created Tests 3/4/7/8 fixtures (NEW-identified, NEW-not-
    # in-list, CLAIM-identified, CLAIM-not-in-list).
    # ------------------------------------------------------------------
    req = make_get_request(rf, f'/api/paper-submissions/{sub3_id}/', {}, FakeUser(researcher3, tenant_a))
    d3 = views.get_submission(req, sub3_id).data
    req = make_get_request(rf, f'/api/paper-submissions/{sub4_id}/', {}, FakeUser(researcher4, tenant_a))
    d4 = views.get_submission(req, sub4_id).data
    req = make_get_request(rf, f'/api/paper-submissions/{sub7_id}/', {}, FakeUser(researcher7, tenant_a))
    d7 = views.get_submission(req, sub7_id).data
    req = make_get_request(rf, f'/api/paper-submissions/{sub8_id}/', {}, FakeUser(researcher8, tenant_a))
    d8 = views.get_submission(req, sub8_id).data

    t17_pass = (
        d3.get("researcherNotInAuthorList") is False  # NEW, position 2 given
        and d4.get("researcherNotInAuthorList") is True  # NEW, "not in the list"
        and d7.get("researcherNotInAuthorList") is False  # CLAIM, an existing row claimed
        and d8.get("researcherNotInAuthorList") is True  # CLAIM, "not in the list"
    )
    results['17_to_dict_exposes_researcher_not_in_author_list'] = t17_pass
    print(f"\nTest 17 (to_dict researcherNotInAuthorList): sub3={d3.get('researcherNotInAuthorList')} "
          f"sub4={d4.get('researcherNotInAuthorList')} sub7={d7.get('researcherNotInAuthorList')} "
          f"sub8={d8.get('researcherNotInAuthorList')} -> {'PASS' if t17_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 18 (review fix 2): the metadata job GET response suggests an
    # authorOrder when an author's ORCID in the snapshot matches the
    # REQUESTING user's own Orcid_ID (both normalized -- one side given
    # bare, the other as a full orcid.org URL) -- NEW-path advisory
    # only, never enforced. A non-matching ORCID suggests nothing.
    # ------------------------------------------------------------------
    user18 = create_user(tenant_a)
    job18_id, _ = create_succeeded_job(
        tenant_a, user18, f"{MARKER_DOI_PREFIX}t18",
        make_payload(f"{MARKER_DOI_PREFIX}t18", f"{MARKER} T18",
                     authors=[{"name": "Other Author", "orcid": "0000-0001-1111-1111"},
                              {"name": "Me", "orcid": "https://orcid.org/0000-0002-2222-2222"}]),
    )
    req = make_get_request(rf, f'/api/paper-metadata/jobs/{job18_id}/', {},
                            FakeUser(user18, tenant_a, orcid_id="0000-0002-2222-2222"))
    resp18 = metadata_views.get_job(req, job18_id)
    t18_match_pass = resp18.status_code == 200 and resp18.data.get("suggestedAuthorOrder") == 2

    req = make_get_request(rf, f'/api/paper-metadata/jobs/{job18_id}/', {},
                            FakeUser(user18, tenant_a, orcid_id="0000-0009-9999-9999"))
    resp18b = metadata_views.get_job(req, job18_id)
    t18_no_match_pass = resp18b.status_code == 200 and resp18b.data.get("suggestedAuthorOrder") is None

    t18_pass = t18_match_pass and t18_no_match_pass
    results['18_metadata_job_orcid_suggested_author_order'] = t18_pass
    print(f"\nTest 18 (ORCID-matched suggestedAuthorOrder): matched={resp18.data.get('suggestedAuthorOrder')} "
          f"no_match={resp18b.data.get('suggestedAuthorOrder')} -> {'PASS' if t18_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order).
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
    # ALSO catch validation-failure ImportRuns (Tests 5/9/10/11/13b) --
    # _create_submission() always creates an ImportRun BEFORE calling
    # create_submission_from_job(), even when that call raises and no
    # PaperSubmission is ever created; those runs have no submission_id
    # in their ConfigurationSnapshot to match on above, only
    # InitiatedByUserID.
    if created_user_ids:
        cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s)', (created_user_ids,))
        created_run_ids.extend(r[0] for r in cur.fetchall())
    created_run_ids_unique = list(dict.fromkeys(created_run_ids))

    if created_paper_ids or created_run_ids_unique:
        if created_run_ids_unique:
            cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (created_run_ids_unique,))
        if created_paper_ids:
            cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids_unique:
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (created_run_ids_unique,))
    if created_submission_ids_unique:
        # No need to null ExistingPaperID/ClaimedAuthorID/CreatedPaperID first --
        # these rows are deleted OUTRIGHT right here, before ResearchPaper is
        # deleted below, so no dangling FK (or CHECK-constraint-violating
        # nulled-but-still-CLAIM row) is ever created.
        cur.execute('DELETE FROM "PaperSubmissionReview" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids_unique,))
        cur.execute('DELETE FROM "PaperSubmission" WHERE "SubmissionID" = ANY(%s)', (created_submission_ids_unique,))
    if created_paper_ids:
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    # Test 2's Journals fixture row -- deleted AFTER ResearchPaper (whose
    # JournalID referenced it) is gone, by marker name (not an ID list;
    # this is the only test in this file that creates one).
    cur.execute('DELETE FROM "Journals" WHERE "JournalName" LIKE %s', (f"{MARKER}%",))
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
        # Any still-surviving PaperSubmission row pointing at one of these
        # papers (via CreatedPaperID OR ExistingPaperID) must be DELETED
        # outright, FIRST (before Authors -- ClaimedAuthorID also
        # references Authors) -- never nulled, since nulling
        # ExistingPaperID while SubmissionType stays 'CLAIM' would violate
        # chk_submission_type_fields.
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
    print(f"\nVERDICT: {'SLICE 2 PASSED' if all_pass else 'SLICE 2 FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
