# Phase 3.2, Slice 1 -- ImportRun/PaperImportRecord/PaperFieldProvenance
# wiring tests for Manual Entry only.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_import_provenance_manual_entry.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test, a
# local, already-provisioned multi-tenant test database -- never
# production, never Neon, never anything read from .env. It does this by
# setting DJANGO_SETTINGS_MODULE to litrix_backend.settings_local_test
# BEFORE importing django, and that settings module (not this file)
# carries the actual hard guard: it raises ImproperlyConfigured at import
# time unless DATABASES['default'] is exactly HOST='::1', PORT=5433,
# NAME='litrix_mt_test', with no PASSWORD key (the password comes from
# the standard Windows pgpass file, exactly like every other Phase 3
# script -- this file never reads one itself).
#
# This is deliberately NOT a Django TestCase / pytest-django test and is
# NOT discovered by Django's own test runner: ResearchPaper and the new
# ImportRun/PaperImportRecord/PaperFieldProvenance tables are all
# managed=False (raw-SQL migrations, not Django migrations), so Django's
# default test runner would create an empty, schema-less test database
# and this file would have nothing to run against. Run it directly with
# `python`, as shown above -- not via `manage.py test` or `pytest`.
#
# Cleanup is explicit (DELETE by captured row IDs, then a marker-based
# leftover sweep), not transaction-rollback-based, because the code under
# test genuinely commits -- proving that is the entire point of these
# tests.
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
from analytics import manual_paper_views as views  # noqa: E402
from analytics import manual_paper_service as svc  # noqa: E402
from analytics import affiliation_auto_verify  # noqa: E402

# Phase 3.6, Slice 2: create_paper() now also schedules a background
# affiliation-verify subprocess on_commit for every successful create.
# Disabled for this whole script's run (same reasoning as the sibling
# Phase 3.2 test files' own identical monkeypatch) -- this file is about
# ImportRun/PaperImportRecord provenance, not that trigger.
affiliation_auto_verify.trigger_verify_for_paper = lambda paper_id: None
views.crossref_dates.issue_year = lambda doi: None

TABLES =["ResearchPaper", "Authors", "AuditLog", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals",
          "JournalRankings", "Tenant", "Users", "Role", "RolePermission"]

MARKER_TITLE = "[TEST]"
MARKER_DOI_PREFIX = "10.9999/test-"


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
    """Minimal duck-typed stand-in for accounts.User -- avoids needing a
    real Role/RolePermission setup in the test DB. The view only ever
    touches .user_id/.tenant_id/.has_litrix_perm()/.is_authenticated/
    .is_active."""
    def __init__(self, user_id, tenant_id):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True

    def has_litrix_perm(self, perm):
        return True


def make_request(rf, body, user):
    req = rf.post('/api/manual-papers/', data=json.dumps(body), content_type='application/json')
    req.user = user
    return req


def latest_run_id(cur, user_id):
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID"=%s '
                'ORDER BY "ImportRunID" DESC LIMIT 1', (user_id,))
    return cur.fetchone()[0]


def main():
    conn = raw_conn()
    cur = conn.cursor()

    cur.execute('SELECT "UserID", "TenantID" FROM "Users" WHERE "TenantID" IS NOT NULL '
                'ORDER BY "TenantID", "UserID"')
    users = cur.fetchall()
    by_tenant = {}
    for uid, tid in users:
        by_tenant.setdefault(tid, uid)
    tenants = list(by_tenant.items())
    if len(tenants) < 2:
        print(f"FAIL: need >=2 distinct tenants with a Users row, found {len(tenants)}")
        sys.exit(1)
    (tenant_a, user_a), (tenant_b, user_b) = tenants[0], tenants[1]
    print(f"Using tenant_a={tenant_a} user_a={user_a}, tenant_b={tenant_b} user_b={user_b}")

    before = snapshot_counts(conn)
    print(f"\n=== Row-count snapshot BEFORE (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    rf = RequestFactory()
    created_paper_ids = []
    created_run_ids = []
    results = {}

    # ------------------------------------------------------------------
    # Test 1: happy path
    # ------------------------------------------------------------------
    req = make_request(rf, {
        "title": f"{MARKER_TITLE} Manual entry happy path",
        "doi": f"{MARKER_DOI_PREFIX}happy-001",
        "abstract": "A test abstract.",
        "pub_year": 2024,
        "volume": "12", "issue": "3", "pages": "100-110",
    }, FakeUser(user_a, tenant_a))
    resp = views.create_paper(req)
    ok = resp.status_code == 201
    paper_id = resp.data.get("paperId") if ok else None
    if paper_id:
        created_paper_ids.append(paper_id)
    run_id = latest_run_id(cur, user_a)
    created_run_ids.append(run_id)
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run_id,))
    run_status = cur.fetchone()[0]
    cur.execute('SELECT "OperationType","Status","TenantID" FROM "PaperImportRecord" '
                'WHERE "ImportRunID"=%s', (run_id,))
    pir_rows = cur.fetchall()
    cur.execute('SELECT COUNT(*) FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s', (run_id,))
    pfp_count = cur.fetchone()[0]
    t1_pass = (ok and run_status == 'COMPLETED' and len(pir_rows) == 1
               and pir_rows[0] == ('CREATED', 'RESOLVED', tenant_a) and pfp_count == 7)
    results['1_happy_path'] = t1_pass
    print(f"\nTest 1 (happy path): status={resp.status_code} run_status={run_status} "
          f"pir_rows={pir_rows} pfp_count={pfp_count} (expected 7) -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: duplicate-DOI conflict, durability against a SECOND,
    # unrelated failure injected AFTER record_failure_independently has
    # already run, and SourceRecordID == normalized 'doi:...' form.
    # ------------------------------------------------------------------
    # Deliberately NON-normalized: doi.org prefix + uppercase, to prove
    # SourceRecordID uses normalize_doi()'s output, not the raw request
    # value. Normalizes to the SAME value as Test 1's stored DOI (checked
    # directly against normalize_doi() below, not assumed), so the
    # duplicate-conflict check still fires.
    raw_doi_input = "https://doi.org/10.9999/TEST-HAPPY-001"
    expected_source_record_id = f"doi:{normalize_doi(raw_doi_input)}"
    print(f"\nTest 2 setup: raw_doi_input={raw_doi_input!r} -> "
          f"expected_source_record_id={expected_source_record_id!r}")

    original_candidate_summary = views._candidate_summary

    def exploding_candidate_summary(c):
        raise RuntimeError("Test 2: injected unrelated failure AFTER the DOI "
                            "conflict was already recorded")

    views._candidate_summary = exploding_candidate_summary
    injected_exc = None
    try:
        req = make_request(rf, {
            "title": f"{MARKER_TITLE} Duplicate DOI attempt",
            "doi": raw_doi_input,
        }, FakeUser(user_a, tenant_a))
        views.create_paper(req)
    except RuntimeError as e:
        injected_exc = e
    finally:
        views._candidate_summary = original_candidate_summary

    run_id2 = latest_run_id(cur, user_a)
    created_run_ids.append(run_id2)
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run_id2,))
    run2_status = cur.fetchone()[0]
    cur.execute('SELECT "OperationType","ErrorDetails","SourceRecordID" FROM "PaperImportRecord" '
                'WHERE "ImportRunID"=%s', (run_id2,))
    pir2 = cur.fetchall()
    stored_source_record_id = pir2[0][2] if pir2 else None
    t2_pass = (
        injected_exc is not None  # the injected failure really did propagate, proving it happened AFTER our write
        and run2_status == 'FAILED'
        and len(pir2) == 1
        and pir2[0][0] == 'FAILED'
        and stored_source_record_id == expected_source_record_id
    )
    results['2_duplicate_doi_durability'] = t2_pass
    print(f"Test 2 (duplicate DOI + injected 2nd failure): injected_exc={bool(injected_exc)} "
          f"run_status={run2_status} pir={pir2}\n  raw_input={raw_doi_input!r}\n  "
          f"stored_SourceRecordID={stored_source_record_id!r}\n  "
          f"expected={expected_source_record_id!r} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: no-DOI entries, no false dedup
    # ------------------------------------------------------------------
    req = make_request(rf, {"title": f"{MARKER_TITLE} No DOI entry Alpha"}, FakeUser(user_a, tenant_a))
    r3a = views.create_paper(req)
    req = make_request(rf, {"title": f"{MARKER_TITLE} No DOI entry Beta"}, FakeUser(user_a, tenant_a))
    r3b = views.create_paper(req)
    for r in (r3a, r3b):
        if r.status_code == 201:
            created_paper_ids.append(r.data["paperId"])
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "InitiatedByUserID"=%s '
                'ORDER BY "ImportRunID" DESC LIMIT 2', (user_a,))
    run_ids_3 = [row[0] for row in cur.fetchall()]
    created_run_ids.extend(run_ids_3)
    cur.execute('SELECT "SourceRecordID" FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (run_ids_3,))
    source_ids = [row[0] for row in cur.fetchall()]
    t3_pass = (r3a.status_code == 201 and r3b.status_code == 201
               and len(source_ids) == 2 and all(s is None for s in source_ids))
    results['3_no_doi_no_false_dedup'] = t3_pass
    print(f"\nTest 3 (no-DOI, no false dedup): statuses=({r3a.status_code},{r3b.status_code}) "
          f"source_ids={source_ids} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: two-tenant isolation
    # ------------------------------------------------------------------
    req = make_request(rf, {
        "title": f"{MARKER_TITLE} Tenant A paper", "doi": f"{MARKER_DOI_PREFIX}tenant-a-001",
    }, FakeUser(user_a, tenant_a))
    r4a = views.create_paper(req)
    req = make_request(rf, {
        "title": f"{MARKER_TITLE} Tenant B paper", "doi": f"{MARKER_DOI_PREFIX}tenant-b-001",
    }, FakeUser(user_b, tenant_b))
    r4b = views.create_paper(req)
    for r in (r4a, r4b):
        if r.status_code == 201:
            created_paper_ids.append(r.data["paperId"])
    run_a_id = latest_run_id(cur, user_a)
    run_b_id = latest_run_id(cur, user_b)
    created_run_ids.extend([run_a_id, run_b_id])
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run_a_id,))
    run_a_tenant = cur.fetchone()[0]
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run_b_id,))
    run_b_tenant = cur.fetchone()[0]
    cur.execute('SELECT "TenantID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run_a_id,))
    pir_a_tenant = cur.fetchone()[0]
    cur.execute('SELECT "TenantID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run_b_id,))
    pir_b_tenant = cur.fetchone()[0]
    t4_pass = (run_a_tenant == tenant_a and run_b_tenant == tenant_b
               and pir_a_tenant == tenant_a and pir_b_tenant == tenant_b
               and tenant_a != tenant_b)
    results['4_tenant_isolation'] = t4_pass
    print(f"\nTest 4 (tenant isolation): run_a_tenant={run_a_tenant} run_b_tenant={run_b_tenant} "
          f"pir_a_tenant={pir_a_tenant} pir_b_tenant={pir_b_tenant} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: ImportRun always closed for this synchronous path
    # ------------------------------------------------------------------
    cur.execute('SELECT COUNT(*) FROM "ImportRun" WHERE "ImportRunID" = ANY(%s) AND "Status"=\'RUNNING\'',
                (created_run_ids,))
    still_running = cur.fetchone()[0]
    t5_pass = (still_running == 0)
    results['5_importrun_always_closed'] = t5_pass
    print(f"\nTest 5 (ImportRun never left RUNNING): still_running={still_running} -> "
          f"{'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: unexpected exception inside create_manual_paper (monkeypatch
    # _link_author to raise, AFTER the ResearchPaper INSERT has already
    # happened within the same transaction.atomic() block) -> the whole
    # block must roll back (no ResearchPaper row, no Authors row), the
    # exception must propagate out of create_paper, and the ImportRun
    # must be closed FAILED with ErrorSummary set, with NO PaperImportRecord.
    # ------------------------------------------------------------------
    rp_count_before_t6 = snapshot_counts(conn)['ResearchPaper']
    original_link_author = svc._link_author

    def exploding_link_author(cur, paper_id, tenant_id, author, order):
        raise ValueError("Test 6: injected unexpected failure mid-write")

    svc._link_author = exploding_link_author
    t6_exc = None
    try:
        req = make_request(rf, {
            "title": f"{MARKER_TITLE} Unexpected failure case",
            "doi": f"{MARKER_DOI_PREFIX}unexpected-001",
            "authors": [{"name_raw": "Test Author"}],
        }, FakeUser(user_a, tenant_a))
        views.create_paper(req)
    except ValueError as e:
        t6_exc = e
    finally:
        svc._link_author = original_link_author

    run_id6 = latest_run_id(cur, user_a)
    created_run_ids.append(run_id6)
    cur.execute('SELECT "Status","ErrorSummary","TotalRecords","FailedRecords" '
                'FROM "ImportRun" WHERE "ImportRunID"=%s', (run_id6,))
    run6_status, run6_err, run6_total, run6_failed = cur.fetchone()
    cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run_id6,))
    pir6_count = cur.fetchone()[0]
    rp_count_after_t6 = snapshot_counts(conn)['ResearchPaper']
    t6_pass = (
        t6_exc is not None
        and run6_status == 'FAILED'
        and run6_err is not None and 'ValueError' in run6_err
        and run6_total == 0 and run6_failed == 0
        and pir6_count == 0
        and rp_count_after_t6 == rp_count_before_t6  # no new ResearchPaper row -- rolled back
    )
    results['6_unexpected_exception'] = t6_pass
    print(f"\nTest 6 (unexpected exception): exc_raised={bool(t6_exc)} run_status={run6_status} "
          f"ErrorSummary={run6_err!r} TotalRecords={run6_total} FailedRecords={run6_failed} "
          f"pir_count={pir6_count} rp_before={rp_count_before_t6} rp_after={rp_count_after_t6} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: title-duplicate request -> OperationType = 'DUPLICATE_CANDIDATE'
    # (reuses the exact title created by Test 3, submitted again with no
    # DOI and no confirm_despite_duplicates).
    # ------------------------------------------------------------------
    req = make_request(rf, {"title": f"{MARKER_TITLE} No DOI entry Alpha"}, FakeUser(user_a, tenant_a))
    r7 = views.create_paper(req)
    run_id7 = latest_run_id(cur, user_a)
    created_run_ids.append(run_id7)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run_id7,))
    pir7 = cur.fetchall()
    t7_pass = (r7.status_code == 409 and len(pir7) == 1 and pir7[0][0] == 'DUPLICATE_CANDIDATE')
    results['7_title_duplicate_operation_type'] = t7_pass
    print(f"\nTest 7 (title duplicate -> DUPLICATE_CANDIDATE): status={r7.status_code} "
          f"pir={pir7} -> {'PASS' if t7_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup: explicit deletes by captured IDs, reverse dependency order.
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    if created_paper_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    if created_paper_ids:
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    cur.execute('DELETE FROM "AuditLog" WHERE "Action" = \'paper.manual_create\' '
                'AND "UserID" = ANY(%s)', ([user_a, user_b],))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs.")

    # Leftover sweep by marker.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s OR "DOI" LIKE %s',
                (f'{MARKER_TITLE}%', f'{MARKER_DOI_PREFIX}%'))
    leftover_papers = [r[0] for r in cur.fetchall()]
    if leftover_papers:
        print(f"Leftover-sweep found {len(leftover_papers)} marker-matched papers: {leftover_papers}")
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "ImportType"=\'MANUAL_ENTRY\' '
                'AND "InitiatedByUserID" = ANY(%s)', ([user_a, user_b],))
    leftover_runs = [r[0] for r in cur.fetchall()]
    if leftover_runs:
        print(f"Leftover-sweep found {len(leftover_runs)} marker-matched import runs: {leftover_runs}")
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (leftover_runs,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (leftover_runs,))
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (leftover_runs,))
    conn.commit()

    after = snapshot_counts(conn)
    print(f"\n=== Row-count snapshot AFTER cleanup (all tables) ===")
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
