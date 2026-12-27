# Phase 3.2, Slice 3 -- ImportRun/PaperImportRecord/PaperFieldProvenance
# wiring tests for scrapers/scholar_new_papers.py only.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_import_provenance_scholar_new_papers.py
#
# Hard requirement: connects ONLY to ::1:5433/litrix_mt_test -- never
# production, never Neon, never anything read from .env. Same guarded
# connection-factory pattern as test_import_provenance_scholar.py:
# scholar_new_papers.db is monkeypatched to ALWAYS return a connection to
# ::1:5433/litrix_mt_test, verified immediately after every connect. The
# real db() (litrix_db.db, which reads .env) is never called here.
#
# scholar_new_papers.py imports serp_page/openalex_enrich/db BY NAME from
# scholar.py (`from scholar import ...`), so monkeypatching scholar.* would
# NOT affect scholar_new_papers's own already-bound references -- every
# patch target here is `scholar_new_papers.<name>`, not `scholar.<name>`.
#
# Batch mode (no --user) picks up EVERY "Users" row with a non-empty
# Scholar_ID in the whole table. litrix_mt_test currently has none, so
# each test creates its OWN temporary synthetic Users row(s) (marked
# [TEST-NP], FirstName) and -- critically -- NULLs their Scholar_ID again
# immediately after that test's assertions, so later batch-mode tests in
# this same run never see an earlier test's leftover researcher. Full row
# deletion (Users/ResearchPaper/Authors/ImportRun/PaperImportRecord/
# PaperFieldProvenance) happens once, at the very end, by captured ID.
import os
import sys
import json
import threading
import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, "scrapers"))

import scholar_new_papers  # noqa: E402 -- backend/scrapers/scholar_new_papers.py

TABLES = ["ResearchPaper", "Authors", "Researcher", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals", "Tenant", "Users"]

MARKER = "[TEST-NP]"


def test_db_connect():
    """The ONLY connection factory used anywhere in this file. Never
    litrix_db.db() (which reads .env) -- always this exact target."""
    conn = psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")
    verify_test_connection(conn)
    return conn


def verify_test_connection(conn):
    cur = conn.cursor()
    cur.execute("SELECT current_database(), inet_server_addr(), inet_server_port()")
    dbname, addr, port = cur.fetchone()
    cur.close()
    if not (dbname == "litrix_mt_test" and str(addr) == "::1" and port == 5433):
        raise RuntimeError(f"REFUSING TO PROCEED: connected to {dbname}@{addr}:{port}, "
                            f"not litrix_mt_test@::1:5433")


def snapshot_counts(conn):
    cur = conn.cursor()
    out = {}
    for t in TABLES:
        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = cur.fetchone()[0]
    cur.close()
    return out


def latest_run_id(cur, tenant_id, import_type='SCHOLAR'):
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" '
                'WHERE "TenantID" IS NOT DISTINCT FROM %s AND "ImportType"=%s '
                'ORDER BY "ImportRunID" DESC LIMIT 1', (tenant_id, import_type))
    row = cur.fetchone()
    return row[0] if row else None


def fake_article(title, year, cites_id=None):
    return {
        "title": title,
        "authors": "A. Author",
        "year": year,
        "cited_by": {"value": 0},
        "cites_id": cites_id,
        "citation_id": None,
        "link": None,
    }


def main():
    scholar_new_papers.db = test_db_connect

    # The authorship lookups of author_linking.py: never the network.
    author_linking = scholar_new_papers.author_linking
    author_linking.fetch_openalex = lambda key: {}
    author_linking.fetch_crossref = lambda doi: ()
    author_linking.search_crossref = lambda title: []
    sys.modules['crossref_dates'].issue_year = lambda doi: None
    scholar_new_papers.check_searches_left = lambda: None

    conn = test_db_connect()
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
    created_paper_ids = []
    created_run_ids = []
    results = {}
    _user_counter = [0]

    def create_test_user(tenant_id):
        _user_counter[0] += 1
        n = _user_counter[0]
        litrix_id = f"Lit-NPTEST{n:03d}"
        scholar_id = f"np-test-scholar-{n}"
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "Scholar_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s, %s)
            RETURNING "UserID"
        ''', (MARKER, f"User{n}", litrix_id, scholar_id, tenant_id))
        uid = cur.fetchone()[0]
        conn.commit()
        created_user_ids.append(uid)
        return uid, scholar_id

    def create_baseline_paper(user_id, year, tag):
        """Gives latest_pub_year() a real (non-None) cutoff for user_id."""
        title = f"{MARKER} baseline {tag}"
        norm = scholar_new_papers.normalize_title(title)
        cur.execute('''
            INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                          "Source", "ScrapedAt", "IsVerified")
            VALUES (%s, %s, %s, %s, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
        ''', (tenant_a, title, norm, year))
        pid = cur.fetchone()[0]
        cur.execute('''
            INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                                    "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified")
            VALUES (%s, %s, NULL, FALSE, 1.0, 'scholar_id_verified', %s, TRUE)
        ''', (user_id, pid, "A. Author"))
        conn.commit()
        created_paper_ids.append(pid)
        return pid

    def neutralize(user_ids):
        """NULLs Scholar_ID so these users vanish from later batch-mode
        (no --user) runs in THIS process, without deleting any data --
        full deletion happens once, at the very end."""
        for uid in user_ids:
            cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL WHERE "UserID" = %s', (uid,))
        conn.commit()

    SERP_RESPONSES = {}
    SERP_CALL_COUNTS = {}

    def mock_serp_page(scholar_id, start, sort=None):
        SERP_CALL_COUNTS[scholar_id] = SERP_CALL_COUNTS.get(scholar_id, 0) + 1
        return (SERP_RESPONSES.get(scholar_id, []), {})

    def make_enrich(raise_exc_titles=None, raise_kbi_titles=None):
        raise_exc_titles = raise_exc_titles or []
        raise_kbi_titles = raise_kbi_titles or []
        def _enrich(title, authors):
            if any(m in title for m in raise_kbi_titles):
                raise KeyboardInterrupt()
            if any(m in title for m in raise_exc_titles):
                raise RuntimeError(f"Test-injected enrichment failure for {title}")
            return (None, None, None)
        return _enrich

    original_serp_page = scholar_new_papers.serp_page
    original_enrich = scholar_new_papers.openalex_enrich

    def patch(serp_responses=None, enrich=None):
        if serp_responses is not None:
            SERP_RESPONSES.clear()
            SERP_RESPONSES.update(serp_responses)
        scholar_new_papers.serp_page = mock_serp_page
        scholar_new_papers.openalex_enrich = enrich or make_enrich()

    def unpatch():
        scholar_new_papers.serp_page = original_serp_page
        scholar_new_papers.openalex_enrich = original_enrich

    def run_main(args_list):
        old_argv = sys.argv
        sys.argv = ["scholar_new_papers.py"] + args_list
        exit_code = None
        try:
            scholar_new_papers.main()
        except SystemExit as e:
            exit_code = e.code
        finally:
            sys.argv = old_argv
        return exit_code

    # ------------------------------------------------------------------
    # Test 1: --dry-run -> zero ImportRun rows and identical row counts,
    # WITHOUT any cleanup between the two snapshots.
    # ------------------------------------------------------------------
    user_t1, scholar_t1 = create_test_user(tenant_a)
    create_baseline_paper(user_t1, 2020, "t1")
    patch(serp_responses={scholar_t1: [fake_article(f"{MARKER} T1 candidate", 2030)]})

    before_t1 = snapshot_counts(conn)
    run_main(["--dry-run"])
    unpatch()
    after_t1 = snapshot_counts(conn)

    t1_pass = (before_t1 == after_t1 and after_t1['ImportRun'] == before_t1['ImportRun'])
    results['1_dry_run_writes_nothing'] = t1_pass
    print(f"\nTest 1 (--dry-run writes nothing): counts_identical={before_t1 == after_t1} "
          f"ImportRun_before={before_t1['ImportRun']} ImportRun_after={after_t1['ImportRun']} "
          f"-> {'PASS' if t1_pass else 'FAIL'}")
    if not t1_pass:
        for t in TABLES:
            if before_t1[t] != after_t1[t]:
                print(f"  MISMATCH: {t} before={before_t1[t]} after={after_t1[t]}")
    neutralize([user_t1])

    # ------------------------------------------------------------------
    # Test 2: batch (no --user), 2 researchers from 2 tenants -> each new
    # paper's ResearchPaper.TenantID / PaperImportRecord.TenantID = that
    # researcher's OWN tenant. ImportRun.TenantID IS NULL (batch run).
    # ------------------------------------------------------------------
    user_t2a, scholar_t2a = create_test_user(tenant_a)
    user_t2b, scholar_t2b = create_test_user(tenant_b)
    create_baseline_paper(user_t2a, 2020, "t2a")
    create_baseline_paper(user_t2b, 2020, "t2b")
    t2a_title = f"{MARKER} T2 paper from tenant_a"
    t2b_title = f"{MARKER} T2 paper from tenant_b"
    patch(serp_responses={
        scholar_t2a: [fake_article(t2a_title, 2031)],
        scholar_t2b: [fake_article(t2b_title, 2031)],
    })
    run_main(["--apply"])
    unpatch()

    run2_id = latest_run_id(cur, None, 'SCHOLAR')
    if run2_id:
        created_run_ids.append(run2_id)
    cur.execute('SELECT "PaperID", "TenantID" FROM "ResearchPaper" WHERE "Title"=%s', (t2a_title,))
    rp2a = cur.fetchone()
    cur.execute('SELECT "PaperID", "TenantID" FROM "ResearchPaper" WHERE "Title"=%s', (t2b_title,))
    rp2b = cur.fetchone()
    for rp in (rp2a, rp2b):
        if rp:
            created_paper_ids.append(rp[0])
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run2_id,))
    run2_tenant = cur.fetchone()[0] if run2_id else "MISSING"
    pir2a_tenant = pir2b_tenant = None
    if rp2a:
        cur.execute('SELECT "TenantID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                    (run2_id, rp2a[0]))
        row = cur.fetchone()
        pir2a_tenant = row[0] if row else None
    if rp2b:
        cur.execute('SELECT "TenantID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                    (run2_id, rp2b[0]))
        row = cur.fetchone()
        pir2b_tenant = row[0] if row else None

    t2_pass = (
        rp2a is not None and rp2a[1] == tenant_a
        and rp2b is not None and rp2b[1] == tenant_b
        and pir2a_tenant == tenant_a and pir2b_tenant == tenant_b
        and run2_tenant is None
    )
    results['2_batch_two_tenants'] = t2_pass
    print(f"\nTest 2 (batch, 2 tenants): rp_a_tenant={rp2a[1] if rp2a else None} (expected {tenant_a}) "
          f"rp_b_tenant={rp2b[1] if rp2b else None} (expected {tenant_b}) "
          f"pir_a_tenant={pir2a_tenant} pir_b_tenant={pir2b_tenant} "
          f"run_tenant={run2_tenant} (expected None) -> {'PASS' if t2_pass else 'FAIL'}")
    neutralize([user_t2a, user_t2b])

    # ------------------------------------------------------------------
    # Test 3: --user mode -> ImportRun.TenantID = that one user's tenant.
    # ------------------------------------------------------------------
    user_t3, scholar_t3 = create_test_user(tenant_a)
    create_baseline_paper(user_t3, 2020, "t3")
    t3_title = f"{MARKER} T3 single-user paper"
    patch(serp_responses={scholar_t3: [fake_article(t3_title, 2032)]})
    run_main(["--apply", "--user", str(user_t3)])
    unpatch()

    run3_id = latest_run_id(cur, tenant_a, 'SCHOLAR')
    if run3_id:
        created_run_ids.append(run3_id)
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t3_title,))
    rp3 = cur.fetchone()
    if rp3:
        created_paper_ids.append(rp3[0])
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run3_id,))
    run3_tenant = cur.fetchone()[0] if run3_id else "MISSING"

    t3_pass = (run3_tenant == tenant_a and rp3 is not None)
    results['3_user_mode_tenant'] = t3_pass
    print(f"\nTest 3 (--user mode): run_tenant={run3_tenant} (expected {tenant_a}) "
          f"paper_created={rp3 is not None} -> {'PASS' if t3_pass else 'FAIL'}")
    neutralize([user_t3])

    # ------------------------------------------------------------------
    # Test 4: one researcher with a NULL tenant -> serp_page is NEVER
    # called for them, the other researcher IS processed, final status
    # PARTIALLY_COMPLETED, ErrorSummary mentions the NULL-tenant UID.
    # ------------------------------------------------------------------
    user_t4_null, scholar_t4_null = create_test_user(None)
    user_t4_ok, scholar_t4_ok = create_test_user(tenant_a)
    create_baseline_paper(user_t4_null, 2020, "t4null")
    create_baseline_paper(user_t4_ok, 2020, "t4ok")
    t4_title = f"{MARKER} T4 ok-tenant paper"
    patch(serp_responses={
        scholar_t4_null: [fake_article(f"{MARKER} T4 should-never-be-fetched", 2034)],
        scholar_t4_ok: [fake_article(t4_title, 2034)],
    })
    run_main(["--apply"])
    unpatch()

    run4_id = latest_run_id(cur, None, 'SCHOLAR')
    if run4_id:
        created_run_ids.append(run4_id)
    cur.execute('SELECT "Status", "ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run4_id,))
    run4_row = cur.fetchone() if run4_id else (None, None)
    run4_status, run4_errsummary = run4_row
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t4_title,))
    rp4_ok = cur.fetchone()
    if rp4_ok:
        created_paper_ids.append(rp4_ok[0])
    serp_calls_for_null_tenant = SERP_CALL_COUNTS.get(scholar_t4_null, 0)

    t4_pass = (
        serp_calls_for_null_tenant == 0
        and rp4_ok is not None
        and run4_status == 'PARTIALLY_COMPLETED'
        and run4_errsummary is not None and f"UID {user_t4_null}" in run4_errsummary
    )
    results['4_null_tenant_researcher_skipped'] = t4_pass
    print(f"\nTest 4 (NULL-tenant researcher skipped): serp_page_calls_for_them={serp_calls_for_null_tenant} "
          f"(expected 0) other_researcher_processed={rp4_ok is not None} run_status={run4_status} "
          f"(expected PARTIALLY_COMPLETED) error_mentions_uid={f'UID {user_t4_null}' in (run4_errsummary or '')} "
          f"-> {'PASS' if t4_pass else 'FAIL'}")
    neutralize([user_t4_null, user_t4_ok])

    # ------------------------------------------------------------------
    # Test 5: per-article failure AFTER a successful INSERT (enrichment
    # raises) -> SAVEPOINT rollback means no ResearchPaper row for it, one
    # FAILED PaperImportRecord, and the run continues to the next article.
    # ------------------------------------------------------------------
    user_t5, scholar_t5 = create_test_user(tenant_a)
    create_baseline_paper(user_t5, 2020, "t5")
    t5_fail_title = f"{MARKER} T5-FAIL article"
    t5_ok_title = f"{MARKER} T5-OK article"
    patch(
        serp_responses={scholar_t5: [fake_article(t5_fail_title, 2035), fake_article(t5_ok_title, 2035)]},
        enrich=make_enrich(raise_exc_titles=["T5-FAIL"]),
    )
    run_main(["--apply", "--user", str(user_t5)])
    unpatch()

    run5_id = latest_run_id(cur, tenant_a, 'SCHOLAR')
    if run5_id:
        created_run_ids.append(run5_id)
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t5_fail_title,))
    rp5_fail = cur.fetchone()
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t5_ok_title,))
    rp5_ok = cur.fetchone()
    if rp5_ok:
        created_paper_ids.append(rp5_ok[0])
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run5_id,))
    pir5 = [r[0] for r in cur.fetchall()] if run5_id else []

    t5_pass = (
        rp5_fail is None  # rolled back by SAVEPOINT sp_article -- no trace left
        and rp5_ok is not None  # the run continued to the next article normally
        and pir5.count('FAILED') == 1
        and pir5.count('CREATED') == 1
    )
    results['5_per_article_failure_rollback'] = t5_pass
    print(f"\nTest 5 (per-article failure after INSERT): failed_paper_exists={rp5_fail is not None} "
          f"(expected False) ok_paper_exists={rp5_ok is not None} (expected True) "
          f"pir_operation_types={pir5} -> {'PASS' if t5_pass else 'FAIL'}")
    neutralize([user_t5])

    # ------------------------------------------------------------------
    # Test 6: KeyboardInterrupt mid-batch (2nd researcher) -> the whole
    # run closes FAILED with the REAL aggregate counts (whatever the 1st
    # researcher already committed), not a forced 0/0.
    # ------------------------------------------------------------------
    user_t6a, scholar_t6a = create_test_user(tenant_a)
    user_t6b, scholar_t6b = create_test_user(tenant_b)
    create_baseline_paper(user_t6a, 2020, "t6a")
    create_baseline_paper(user_t6b, 2020, "t6b")
    t6_ok_title = f"{MARKER} T6-OK article"
    t6_crash_title = f"{MARKER} T6-CRASH article"
    patch(
        serp_responses={
            # PubYear is CHECK-constrained to <= 2035 (chk_researchpaper_pubyear_range)
            # -- 2035 is the max allowed, not 2036.
            scholar_t6a: [fake_article(t6_ok_title, 2035)],
            scholar_t6b: [fake_article(t6_crash_title, 2035)],
        },
        enrich=make_enrich(raise_kbi_titles=["T6-CRASH"]),
    )
    old_argv = sys.argv
    sys.argv = ["scholar_new_papers.py", "--apply"]
    kbi_raised = False
    try:
        scholar_new_papers.main()
    except KeyboardInterrupt:
        kbi_raised = True
    finally:
        sys.argv = old_argv
    unpatch()

    run6_id = latest_run_id(cur, None, 'SCHOLAR')
    if run6_id:
        created_run_ids.append(run6_id)
    cur.execute('SELECT "Status", "ErrorSummary", "TotalRecords", "SuccessfulRecords", "FailedRecords" '
                'FROM "ImportRun" WHERE "ImportRunID"=%s', (run6_id,))
    run6_row = cur.fetchone() if run6_id else (None, None, None, None, None)
    run6_status, run6_err, run6_total, run6_success, run6_failed = run6_row
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t6_ok_title,))
    rp6_ok = cur.fetchone()
    if rp6_ok:
        created_paper_ids.append(rp6_ok[0])
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t6_crash_title,))
    rp6_crash = cur.fetchone()

    t6_pass = (
        kbi_raised
        and run6_status == 'FAILED'
        and run6_total == 1 and run6_success == 1 and run6_failed == 0
        and run6_err is not None and 'KeyboardInterrupt' in run6_err
        and rp6_ok is not None and rp6_crash is None
    )
    results['6_keyboard_interrupt_real_counts'] = t6_pass
    print(f"\nTest 6 (KeyboardInterrupt mid-batch): kbi_raised={kbi_raised} run_status={run6_status} "
          f"(expected FAILED) total={run6_total} success={run6_success} failed={run6_failed} "
          f"(expected 1/1/0) ok_paper_committed={rp6_ok is not None} crash_paper_rolled_back={rp6_crash is None} "
          f"-> {'PASS' if t6_pass else 'FAIL'}")
    neutralize([user_t6a, user_t6b])

    # ------------------------------------------------------------------
    # Test 7: SerpAPI budget exhausted mid-batch -> an ErrorSummary line
    # naming it, final status PARTIALLY_COMPLETED (no per-article
    # failures at all -- purely the run-level had_run_level_errors flag).
    # ------------------------------------------------------------------
    user_t7a, scholar_t7a = create_test_user(tenant_a)
    user_t7b, scholar_t7b = create_test_user(tenant_b)
    create_baseline_paper(user_t7a, 2020, "t7a")
    create_baseline_paper(user_t7b, 2020, "t7b")
    patch(serp_responses={scholar_t7a: [], scholar_t7b: [fake_article(f"{MARKER} T7 unreachable", 2035)]})
    run_main(["--apply", "--budget", "1"])
    unpatch()

    run7_id = latest_run_id(cur, None, 'SCHOLAR')
    if run7_id:
        created_run_ids.append(run7_id)
    cur.execute('SELECT "Status", "ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run7_id,))
    run7_row = cur.fetchone() if run7_id else (None, None)
    run7_status, run7_err = run7_row
    serp_calls_for_t7b = SERP_CALL_COUNTS.get(scholar_t7b, 0)

    t7_pass = (
        run7_status == 'PARTIALLY_COMPLETED'
        and run7_err is not None and 'budget exhausted' in run7_err
        and serp_calls_for_t7b == 0  # 2nd researcher never reached -- budget used up by the 1st
    )
    results['7_budget_exhaustion'] = t7_pass
    print(f"\nTest 7 (budget exhaustion): run_status={run7_status} (expected PARTIALLY_COMPLETED) "
          f"error_summary={run7_err!r} serp_calls_for_2nd_researcher={serp_calls_for_t7b} (expected 0) "
          f"-> {'PASS' if t7_pass else 'FAIL'}")
    neutralize([user_t7a, user_t7b])

    # ------------------------------------------------------------------
    # Test 8: ConfigurationSnapshot is stored correctly.
    # ------------------------------------------------------------------
    user_t8, scholar_t8 = create_test_user(tenant_a)
    create_baseline_paper(user_t8, 2020, "t8")
    patch(serp_responses={scholar_t8: []})
    run_main(["--apply", "--user", str(user_t8), "--budget", "37"])
    unpatch()

    run8_id = latest_run_id(cur, tenant_a, 'SCHOLAR')
    if run8_id:
        created_run_ids.append(run8_id)
    cur.execute('SELECT "ConfigurationSnapshot" FROM "ImportRun" WHERE "ImportRunID"=%s', (run8_id,))
    run8_snapshot = cur.fetchone()[0] if run8_id else None
    expected_snapshot = {"script": "scholar_new_papers", "mode": "incremental", "user": user_t8, "budget": 37}

    t8_pass = (run8_snapshot == expected_snapshot)
    results['8_configuration_snapshot'] = t8_pass
    print(f"\nTest 8 (ConfigurationSnapshot): stored={run8_snapshot!r} expected={expected_snapshot!r} "
          f"-> {'PASS' if t8_pass else 'FAIL'}")
    neutralize([user_t8])

    # ------------------------------------------------------------------
    # Test 9 (Slice 3 fix): the SAME article (same cites_id -> same
    # SourceRecordID) appears TWICE in one researcher's fetch. Before
    # this fix, the second occurrence's failure-recording path
    # self-deadlocked (empirically reproduced -- see the Slice 3 report):
    # the whole process hung forever with the run stuck at RUNNING.
    # Wrapped in a background thread with a hard 60s join so a
    # regression shows up as a FAIL here, not an indefinite wait.
    # ------------------------------------------------------------------
    user_t9, scholar_t9 = create_test_user(tenant_a)
    create_baseline_paper(user_t9, 2020, "t9")
    t9_title = f"{MARKER} T9 duplicate-in-run"
    t9_article = fake_article(t9_title, 2035, cites_id="np-t9-dup-cites")
    patch(serp_responses={scholar_t9: [t9_article, dict(t9_article)]})

    def _run_t9():
        run_main(["--apply", "--user", str(user_t9)])

    t9_thread = threading.Thread(target=_run_t9, daemon=True)
    t9_thread.start()
    t9_thread.join(60)
    t9_hung = t9_thread.is_alive()
    unpatch()

    if t9_hung:
        # Release whatever this hung run's connections are stuck on so
        # the rest of this suite isn't blocked too.
        cur.execute('SELECT pid FROM pg_stat_activity '
                    'WHERE datname = %s AND pid <> pg_backend_pid()', ("litrix_mt_test",))
        for (pid,) in cur.fetchall():
            cur.execute('SELECT pg_terminate_backend(%s)', (pid,))
        conn.commit()

    run9_id = None if t9_hung else latest_run_id(cur, tenant_a, 'SCHOLAR')
    if run9_id:
        created_run_ids.append(run9_id)
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t9_title,))
    rp9_rows = cur.fetchall()
    for r in rp9_rows:
        created_paper_ids.append(r[0])
    run9_status = None
    pir9_count = 0
    if run9_id:
        cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run9_id,))
        run9_status = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" '
                    'WHERE "ImportRunID"=%s AND "SourceRecordID"=%s',
                    (run9_id, f"scholar:{scholar_t9}:np-t9-dup-cites"))
        pir9_count = cur.fetchone()[0]

    t9_pass = (
        not t9_hung
        and run9_status == 'COMPLETED'
        and len(rp9_rows) == 1
        and pir9_count == 1
    )
    results['9_duplicate_source_record_id_no_hang'] = t9_pass
    print(f"\nTest 9 (duplicate SourceRecordID in one run, no hang): hung={t9_hung} (expected False) "
          f"run_status={run9_status} (expected COMPLETED) papers_created={len(rp9_rows)} (expected 1) "
          f"pir_count_for_key={pir9_count} (expected 1) -> {'PASS' if t9_pass else 'FAIL'}")
    neutralize([user_t9])

    # ------------------------------------------------------------------
    # Test 10 (Slice 3 fix, item 2): --user mode targeting a researcher
    # whose TenantID is NULL -> the run closes as FAILED immediately
    # (consistent with scholar.py's single-subject rule), NOT skip +
    # PARTIALLY_COMPLETED (that stays batch mode's behaviour -- see
    # Test 4).
    # ------------------------------------------------------------------
    user_t10, scholar_t10 = create_test_user(None)
    create_baseline_paper(user_t10, 2020, "t10")
    patch(serp_responses={scholar_t10: []})
    exit_code_t10 = run_main(["--apply", "--user", str(user_t10)])
    unpatch()

    run10_id = latest_run_id(cur, None, 'SCHOLAR')
    if run10_id:
        created_run_ids.append(run10_id)
    run10_status = run10_err = None
    if run10_id:
        cur.execute('SELECT "Status", "ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run10_id,))
        run10_status, run10_err = cur.fetchone()
    serp_calls_for_t10 = SERP_CALL_COUNTS.get(scholar_t10, 0)

    t10_pass = (
        exit_code_t10 == 1
        and run10_status == 'FAILED'
        and run10_err == f"UserID {user_t10}: TenantID is NULL"
        and serp_calls_for_t10 == 0
    )
    results['10_user_mode_null_tenant_fails_immediately'] = t10_pass
    print(f"\nTest 10 (--user mode, NULL tenant -> FAILED): exit_code={exit_code_t10} (expected 1) "
          f"run_status={run10_status} (expected FAILED) error_summary={run10_err!r} "
          f"(expected 'UserID {user_t10}: TenantID is NULL') serp_calls={serp_calls_for_t10} (expected 0) "
          f"-> {'PASS' if t10_pass else 'FAIL'}")
    neutralize([user_t10])

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order: PaperFieldProvenance ->
    # Authors -> PaperImportRecord -> ResearchPaper -> ImportRun -> Users).
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    if created_paper_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    if created_paper_ids:
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs, "
          f"{len(created_user_ids)} users.")

    # Marker-based safety sweep for anything a failed assertion might have
    # kept us from capturing above (same reasoning as the other Slice test
    # files -- this is extra, not a replacement for the by-ID cleanup).
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s', (f'{MARKER}%',))
    leftover_papers = [r[0] for r in cur.fetchall()]
    if leftover_papers:
        print(f"Leftover-sweep found {len(leftover_papers)} marker-matched orphan papers: {leftover_papers}")
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = [r[0] for r in cur.fetchall()]
    if leftover_users:
        print(f"Leftover-sweep found {len(leftover_users)} marker-matched orphan users: {leftover_users}")
        cur.execute('DELETE FROM "Authors" WHERE "UserID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ResearcherID" = ANY(%s)', (leftover_users,))
        cur.execute('DELETE FROM "ImportRun" WHERE "InitiatedByUserID" = ANY(%s)', (leftover_users,))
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
    print(f"\nVERDICT: {'SLICE 3 PASSED' if all_pass else 'SLICE 3 FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
