# Phase 3.2, Slice 2 -- ImportRun/PaperImportRecord/PaperFieldProvenance
# wiring tests for scrapers/scholar.py only.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_import_provenance_scholar.py
#
# Hard requirement: connects ONLY to ::1:5433/litrix_mt_test -- never
# production, never Neon, never anything read from .env. scholar.py is a
# plain psycopg2 script (per CLAUDE.md's "two write paths" doctrine, it
# has no Django dependency and normally connects via litrix_db.db(),
# which reads .env). To make this test safe regardless of what .env
# contains, this file MONKEYPATCHES scrapers.scholar.db to a function
# that ALWAYS returns a connection to ::1:5433/litrix_mt_test, with a
# hard guard (verify_test_connection) run immediately after every such
# connection is opened, before any other query -- the test aborts if the
# guard ever sees anything else. The real `db()` (litrix_db.db, which
# reads .env) is never called anywhere in this file.
#
# The Scholar API and OpenAlex enrichment are mocked per-test by
# monkeypatching scrapers.scholar.fetch_scholar_profile/openalex_enrich/
# check_cooldown -- no network calls occur.
#
# Not a Django TestCase / pytest-django test, same reasoning as
# test_import_provenance_manual_entry.py (managed=False tables). Cleanup
# is explicit (DELETE by captured IDs + a marker-based sweep), not
# transaction-rollback-based.
import os
import sys
import json
import threading
import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, "scrapers"))

import scholar  # noqa: E402 -- backend/scrapers/scholar.py

TABLES = ["ResearchPaper", "Authors", "Researcher", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals", "Tenant", "Users"]

MARKER_TITLE = "[TEST-SCHOLAR]"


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


def fake_article(title, year=2024, cites_id=None, cited_by=0):
    return {
        "title": title,
        "authors": "A. Author",
        "year": year,
        "cited_by": {"value": cited_by},
        "cites_id": cites_id,
        "citation_id": None,
        "link": None,
    }


def main():
    # Monkeypatch scholar.db ONCE, for the whole run -- every connection
    # scholar.py's code opens, anywhere, goes through the guarded factory.
    scholar.db = test_db_connect

    # The authorship lookups of author_linking.py: never the network.
    author_linking = scholar.author_linking
    author_linking.fetch_openalex = lambda key: {}
    author_linking.fetch_crossref = lambda doi: ()
    author_linking.search_crossref = lambda title: []
    scholar.crossref_dates.issue_year = lambda doi: None
    scholar._serp_client.searches_left = lambda: 999

    conn = test_db_connect()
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
    print("\n=== Row-count snapshot BEFORE (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_paper_ids = []
    created_run_ids = []
    results = {}

    original_fetch = scholar.fetch_scholar_profile
    original_enrich = scholar.openalex_enrich
    original_cooldown = scholar.check_cooldown

    def patch(fetch=None, enrich=None):
        scholar.check_cooldown = lambda c, uid: (True, {})
        if fetch is not None:
            scholar.fetch_scholar_profile = fetch
        if enrich is not None:
            scholar.openalex_enrich = enrich

    def unpatch():
        scholar.fetch_scholar_profile = original_fetch
        scholar.openalex_enrich = original_enrich
        scholar.check_cooldown = original_cooldown

    def run_main(scholar_id, user_id, extra_args=None):
        old_argv = sys.argv
        sys.argv = ["scholar.py", scholar_id, str(user_id)] + list(extra_args or [])
        exit_code = None
        try:
            scholar.main()
        except SystemExit as e:
            exit_code = e.code
        finally:
            sys.argv = old_argv
        return exit_code

    # ------------------------------------------------------------------
    # Test 1: new paper -> ResearchPaper.TenantID = user's tenant (the
    # KEY regression), ImportRun COMPLETED, PaperImportRecord CREATED,
    # provenance rows.
    # ------------------------------------------------------------------
    t1_title = f"{MARKER_TITLE} New paper happy path"
    patch(
        fetch=lambda sid: ([fake_article(t1_title, year=2024, cites_id="t1cites")], []),
        enrich=lambda title, authors: (None, None, None),  # no DOI/journal found
    )
    run_main("fake-scholar-1", user_a)
    unpatch()

    cur.execute('SELECT "PaperID","TenantID" FROM "ResearchPaper" WHERE "Title"=%s', (t1_title,))
    rp1 = cur.fetchone()
    if rp1:
        created_paper_ids.append(rp1[0])
    run1_id = latest_run_id(cur, tenant_a)
    if run1_id:
        created_run_ids.append(run1_id)
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run1_id,))
    run1_status = cur.fetchone()[0] if run1_id else None
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run1_id,))
    pir1 = [r[0] for r in cur.fetchall()] if run1_id else []
    cur.execute('SELECT "FieldName" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s', (run1_id,))
    pfp1 = sorted(r[0] for r in cur.fetchall()) if run1_id else []
    t1_pass = (
        rp1 is not None and rp1[1] == tenant_a  # <-- the key regression check
        and run1_status == 'COMPLETED'
        and pir1 == ['CREATED']
        and pfp1 == ['PubYear', 'Title']
    )
    results['1_new_paper_tenant_id'] = t1_pass
    print(f"\nTest 1 (new paper, TenantID regression): paper_tenant={rp1[1] if rp1 else None} "
          f"(expected {tenant_a}) run_status={run1_status} pir={pir1} pfp_fields={pfp1} "
          f"-> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: NULL-tenant user (nonexistent UserID) -> no ResearchPaper
    # insert, ImportRun FAILED, exit non-zero.
    # ------------------------------------------------------------------
    NONEXISTENT_USER = 999999
    rp_count_before_t2 = snapshot_counts(conn)['ResearchPaper']
    exit_code_t2 = run_main("fake-scholar-2", NONEXISTENT_USER)
    rp_count_after_t2 = snapshot_counts(conn)['ResearchPaper']
    run2_id = latest_run_id(cur, None)
    if run2_id:
        created_run_ids.append(run2_id)
    cur.execute('SELECT "Status","ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run2_id,))
    run2_status, run2_err = cur.fetchone() if run2_id else (None, None)
    t2_pass = (
        exit_code_t2 not in (0, None)
        and rp_count_after_t2 == rp_count_before_t2
        and run2_id is not None and run2_status == 'FAILED'
        and run2_err is not None and str(NONEXISTENT_USER) in run2_err
    )
    results['2_null_tenant_user'] = t2_pass
    print(f"\nTest 2 (nonexistent user -> NULL tenant): exit_code={exit_code_t2} "
          f"rp_before={rp_count_before_t2} rp_after={rp_count_after_t2} "
          f"run_status={run2_status} ErrorSummary={run2_err!r} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: one article fails mid-run (mocked openalex_enrich raises
    # for ONE specific title) -> its FAILED record persists, the other
    # articles stay CREATED, and the run continues to COMPLETED.
    # ------------------------------------------------------------------
    t3_ok_title_1 = f"{MARKER_TITLE} Mid-run ok article A"
    t3_fail_title = f"{MARKER_TITLE} Mid-run failing article"
    t3_ok_title_2 = f"{MARKER_TITLE} Mid-run ok article B"

    def enrich_one_fails(title, authors):
        if title == t3_fail_title:
            raise RuntimeError("Test 3: injected per-article failure")
        return (None, None, None)

    patch(
        fetch=lambda sid: ([
            fake_article(t3_ok_title_1, cites_id="t3a"),
            fake_article(t3_fail_title, cites_id="t3fail"),
            fake_article(t3_ok_title_2, cites_id="t3b"),
        ], []),
        enrich=enrich_one_fails,
    )
    run_main("fake-scholar-3", user_a)
    unpatch()

    run3_id = latest_run_id(cur, tenant_a)
    if run3_id and run3_id not in created_run_ids:
        created_run_ids.append(run3_id)
    for t in (t3_ok_title_1, t3_fail_title, t3_ok_title_2):
        cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t,))
        r = cur.fetchone()
        if r:
            created_paper_ids.append(r[0])
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run3_id,))
    run3_status = cur.fetchone()[0] if run3_id else None
    cur.execute('''SELECT rp."Title", pir."OperationType" FROM "PaperImportRecord" pir
                   LEFT JOIN "ResearchPaper" rp ON rp."PaperID"=pir."PaperID"
                   WHERE pir."ImportRunID"=%s''', (run3_id,))
    pir3_by_outcome = {}
    cur.execute('SELECT "SourceRecordID","OperationType","ErrorDetails" FROM "PaperImportRecord" '
                'WHERE "ImportRunID"=%s', (run3_id,))
    pir3_rows = cur.fetchall()
    fail_rows = [r for r in pir3_rows if r[1] == 'FAILED']
    created_rows = [r for r in pir3_rows if r[1] == 'CREATED']
    t3_pass = (
        run3_status == 'PARTIALLY_COMPLETED'  # fix 3: any FAILED record downgrades COMPLETED
        and len(fail_rows) == 1 and 'fake-scholar-3' in (fail_rows[0][0] or '')
        and len(created_rows) == 2
    )
    results['3_one_article_fails_run_continues'] = t3_pass
    print(f"\nTest 3 (one article fails mid-run): run_status={run3_status} "
          f"(expected PARTIALLY_COMPLETED) failed_count={len(fail_rows)} created_count={len(created_rows)} "
          f"-> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: existing paper with empty DOI/JournalID -> enrichment fills
    # only DOI (journal stays empty) -> exactly one provenance row (DOI).
    # ------------------------------------------------------------------
    t4_title = f"{MARKER_TITLE} Existing paper enrichment"
    t4_norm = scholar.normalize_title(t4_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2020, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t4_title, t4_norm))
    t4_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t4_paper_id)
    conn.commit()

    patch(
        fetch=lambda sid: ([fake_article(t4_title, cites_id="t4")], []),
        enrich=lambda title, authors: ("10.9999/test-scholar-enrich-001", None, None),  # DOI only, no journal
    )
    run_main("fake-scholar-4", user_a)
    unpatch()

    run4_id = latest_run_id(cur, tenant_a)
    if run4_id and run4_id not in created_run_ids:
        created_run_ids.append(run4_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run4_id, t4_paper_id))
    op4 = cur.fetchone()
    cur.execute('SELECT "FieldName" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run4_id, t4_paper_id))
    pfp4 = [r[0] for r in cur.fetchall()]
    cur.execute('SELECT "DOI","JournalID" FROM "ResearchPaper" WHERE "PaperID"=%s', (t4_paper_id,))
    doi4, jid4 = cur.fetchone()
    t4_pass = (op4 is not None and op4[0] == 'UPDATED' and pfp4 == ['DOI']
               and doi4 == "10.9999/test-scholar-enrich-001" and jid4 is None)
    results['4_existing_paper_only_filled_fields'] = t4_pass
    print(f"\nTest 4 (existing paper, only filled fields get provenance): operation_type={op4} "
          f"provenance_fields={pfp4} (expected ['DOI']) doi={doi4!r} jid={jid4} "
          f"-> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: KeyboardInterrupt mid-run -> ImportRun FAILED, not RUNNING,
    # AND (fix 2) counts reflect what was actually committed before the
    # crash, not a forced 0/0. scholar.py's periodic commit boundary is
    # fixed at every 50 articles (`if i % 50 == 0`) -- not changed by
    # this fix -- so this test uses 50 succeeding articles (crossing that
    # boundary, getting committed) + a 51st that raises KeyboardInterrupt,
    # which is the only way to make the count fix actually observable
    # (fewer articles would show 0/0 either way, before or after the fix).
    # ------------------------------------------------------------------
    t5_ok_titles = [f"{MARKER_TITLE} T5 ok article {n}" for n in range(50)]
    t5_kbi_title = f"{MARKER_TITLE} T5 KeyboardInterrupt article"

    def enrich_raises_kbi(title, authors):
        if title == t5_kbi_title:
            raise KeyboardInterrupt("Test 5: injected")
        return (None, None, None)

    patch(
        fetch=lambda sid: ([fake_article(t, cites_id=f"t5-{i}") for i, t in enumerate(t5_ok_titles)]
                            + [fake_article(t5_kbi_title, cites_id="t5-kbi")], []),
        enrich=enrich_raises_kbi,
    )
    kbi_caught = False
    try:
        run_main("fake-scholar-5", user_a)
    except KeyboardInterrupt:
        kbi_caught = True
    unpatch()

    for t in t5_ok_titles + [t5_kbi_title]:
        cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t,))
        r = cur.fetchone()
        if r:
            created_paper_ids.append(r[0])
    run5_id = latest_run_id(cur, tenant_a)
    if run5_id and run5_id not in created_run_ids:
        created_run_ids.append(run5_id)
    cur.execute('SELECT "Status","ErrorSummary","TotalRecords","SuccessfulRecords","FailedRecords" '
                'FROM "ImportRun" WHERE "ImportRunID"=%s', (run5_id,))
    run5_row = cur.fetchone() if run5_id else (None, None, None, None, None)
    run5_status, run5_err, run5_total, run5_success, run5_failed = run5_row
    cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run5_id,))
    run5_pir_count = cur.fetchone()[0] if run5_id else 0
    t5_pass = (
        kbi_caught and run5_status == 'FAILED'
        and run5_err is not None and 'KeyboardInterrupt' in run5_err
        # fix 2: the 50 committed-before-crash articles must be counted,
        # NOT forced to 0/0 -- the crashing 51st article itself never got
        # a PaperImportRecord row (KeyboardInterrupt skips the per-article
        # except entirely), so the real count is exactly 50/50/0.
        and run5_total == 50 and run5_success == 50 and run5_failed == 0
        and run5_pir_count == 50
    )
    results['5_keyboard_interrupt_marks_failed_with_real_counts'] = t5_pass
    print(f"\nTest 5 (KeyboardInterrupt mid-run, real counts): propagated={kbi_caught} "
          f"run_status={run5_status} ErrorSummary={run5_err!r} "
          f"TotalRecords={run5_total} SuccessfulRecords={run5_success} FailedRecords={run5_failed} "
          f"(expected 50/50/0) actual_pir_rows={run5_pir_count} -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: two users, two tenants, two separate runs -> each paper
    # carries its own tenant.
    # ------------------------------------------------------------------
    t6_title_a = f"{MARKER_TITLE} Tenant A scholar paper"
    t6_title_b = f"{MARKER_TITLE} Tenant B scholar paper"
    patch(
        fetch=lambda sid: ([fake_article(t6_title_a, cites_id="t6a")], []),
        enrich=lambda title, authors: (None, None, None),
    )
    run_main("fake-scholar-6a", user_a)
    unpatch()
    patch(
        fetch=lambda sid: ([fake_article(t6_title_b, cites_id="t6b")], []),
        enrich=lambda title, authors: (None, None, None),
    )
    run_main("fake-scholar-6b", user_b)
    unpatch()

    cur.execute('SELECT "PaperID","TenantID" FROM "ResearchPaper" WHERE "Title"=%s', (t6_title_a,))
    rp6a = cur.fetchone()
    cur.execute('SELECT "PaperID","TenantID" FROM "ResearchPaper" WHERE "Title"=%s', (t6_title_b,))
    rp6b = cur.fetchone()
    if rp6a:
        created_paper_ids.append(rp6a[0])
    if rp6b:
        created_paper_ids.append(rp6b[0])
    run6a_id = latest_run_id(cur, tenant_a)
    run6b_id = latest_run_id(cur, tenant_b)
    for rid in (run6a_id, run6b_id):
        if rid and rid not in created_run_ids:
            created_run_ids.append(rid)
    t6_pass = (rp6a is not None and rp6b is not None
               and rp6a[1] == tenant_a and rp6b[1] == tenant_b and tenant_a != tenant_b)
    results['6_two_tenants_two_runs'] = t6_pass
    print(f"\nTest 6 (two tenants, two runs): paper_a_tenant={rp6a[1] if rp6a else None} "
          f"paper_b_tenant={rp6b[1] if rp6b else None} -> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7 (fix 1): OpenAlex mock raises AFTER a successful INSERT for
    # a NEW article -> SAVEPOINT sp_article rolls back the whole article
    # (no ResearchPaper row survives), one FAILED record, and the run
    # continues to process the next article normally.
    # ------------------------------------------------------------------
    t7_fail_title = f"{MARKER_TITLE} T7 post-insert failure"
    t7_ok_title = f"{MARKER_TITLE} T7 ok after failure"

    def enrich_fails_after_insert(title, authors):
        if title == t7_fail_title:
            raise RuntimeError("Test 7: injected failure after INSERT succeeded")
        return (None, None, None)

    patch(
        fetch=lambda sid: ([fake_article(t7_fail_title, cites_id="t7fail"),
                            fake_article(t7_ok_title, cites_id="t7ok")], []),
        enrich=enrich_fails_after_insert,
    )
    run_main("fake-scholar-7", user_a)
    unpatch()

    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t7_fail_title,))
    rp7_fail = cur.fetchone()
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t7_ok_title,))
    rp7_ok = cur.fetchone()
    if rp7_ok:
        created_paper_ids.append(rp7_ok[0])
    run7_id = latest_run_id(cur, tenant_a)
    if run7_id and run7_id not in created_run_ids:
        created_run_ids.append(run7_id)
    cur.execute('SELECT "SourceRecordID","OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s',
                (run7_id,))
    pir7_rows = cur.fetchall()
    fail7 = [r for r in pir7_rows if r[1] == 'FAILED']
    created7 = [r for r in pir7_rows if r[1] == 'CREATED']
    t7_pass = (
        rp7_fail is None  # the INSERT was rolled back by SAVEPOINT sp_article -- no trace left
        and rp7_ok is not None  # the run continued and processed the next article normally
        and len(fail7) == 1 and 'fake-scholar-7' in (fail7[0][0] or '')
        and len(created7) == 1
    )
    results['7_savepoint_rollback_on_post_insert_failure'] = t7_pass
    print(f"\nTest 7 (SAVEPOINT rollback on post-INSERT failure): "
          f"failed_article_paper_row_exists={rp7_fail is not None} (expected False) "
          f"ok_article_paper_row_exists={rp7_ok is not None} (expected True) "
          f"failed_count={len(fail7)} created_count={len(created7)} -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8 (fix 4 -> policy decided 2026-11-25: papers are SHARED across
    # tenants, matching ResearchPaper's global unique indexes; scholar.py's
    # dedup lookup stays global, deliberately NOT TenantID-scoped). Create
    # a paper under tenant_b, then run scholar.py as a tenant_a user with
    # an article sharing the EXACT SAME title, and assert the policy holds:
    # the existing (tenant_b) paper is reused, its own TenantID is
    # unchanged, the new PaperImportRecord.TenantID is the IMPORTING
    # tenant (tenant_a), and the Authors link is created for the acting
    # user regardless of which tenant owns the paper. A Scholar profile alone
    # no longer links (author_linking.py), so the evidence here is strong.
    # ------------------------------------------------------------------
    t8_title = f"{MARKER_TITLE} T8 cross-tenant collision"
    t8_norm = scholar.normalize_title(t8_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2019, 'Scholar', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_b, t8_title, t8_norm))
    t8_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t8_paper_id)
    conn.commit()

    patch(
        fetch=lambda sid: ([fake_article(t8_title, cites_id="t8")], []),
        enrich=lambda title, authors: ("10.9999/test-scholar-t8-cross-tenant", "Some Journal Name", None),
    )
    original_judge = author_linking.judge
    author_linking.judge = lambda ships, doi, member: (
        {'status': 'strong', 'reason': 'printed_orcid', 'address': None, 'hints': [], 'author': None}, False)
    run_main("fake-scholar-8", user_a)  # user_a belongs to tenant_a, paper belongs to tenant_b
    author_linking.judge = original_judge
    unpatch()

    run8_id = latest_run_id(cur, tenant_a)
    if run8_id and run8_id not in created_run_ids:
        created_run_ids.append(run8_id)
    cur.execute('SELECT "PaperID","TenantID","DOI","JournalID" FROM "ResearchPaper" WHERE "PaperID"=%s',
                (t8_paper_id,))
    rp8_after = cur.fetchone()
    cur.execute('SELECT "PaperID","TenantID","OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s',
                (run8_id,))
    pir8 = cur.fetchone()
    cur.execute('SELECT 1 FROM "Authors" WHERE "UserID"=%s AND "PaperID"=%s', (user_a, t8_paper_id))
    authors8_linked = cur.fetchone() is not None

    t8_pass = (
        rp8_after is not None and rp8_after[0] == t8_paper_id  # the existing tenant_b paper was reused, not re-inserted
        and rp8_after[1] == tenant_b  # ResearchPaper.TenantID stays the FIRST importing tenant -- unchanged
        and pir8 is not None and pir8[0] == t8_paper_id
        and pir8[1] == tenant_a  # PaperImportRecord.TenantID is the IMPORTING tenant, not the paper's own tenant
        and authors8_linked  # Authors link created for the acting user regardless of paper's tenant
    )
    results['8_shared_paper_cross_tenant_policy'] = t8_pass
    print(f"\nTest 8 (shared-paper cross-tenant policy, decided 2026-11-25):")
    print(f"  Paper created under tenant_b={tenant_b}, PaperID={t8_paper_id}")
    print(f"  scholar.py ran as user_a (tenant_a={tenant_a})")
    print(f"  ResearchPaper AFTER run: PaperID={rp8_after[0]}, TenantID={rp8_after[1]} "
          f"(expected unchanged, still tenant_b) DOI={rp8_after[2]!r} JournalID={rp8_after[3]}")
    print(f"  PaperImportRecord: PaperID={pir8[0] if pir8 else None}, "
          f"TenantID={pir8[1] if pir8 else None} (expected tenant_a -- the IMPORTING user's tenant, "
          f"by policy NOT required to match the paper's own TenantID={tenant_b}), "
          f"OperationType={pir8[2] if pir8 else None}")
    print(f"  Authors link created (user_a of tenant_a linked to tenant_b's shared paper): "
          f"{authors8_linked} (expected True)")
    print(f"  -> {'PASS' if t8_pass else 'FAIL'}")
    print("  Policy: papers are SHARED across tenants (matches ResearchPaper's global unique "
          "indexes -- none of researchpaper_title_unique/uq_paper_normalized_title/"
          "uq_paper_doi_normalized include TenantID). ResearchPaper.TenantID = the first "
          "importing tenant; PaperImportRecord.TenantID = the tenant that performed THIS import. "
          "Known consequences of this policy elsewhere (Manual Entry's duplicate check, tenant "
          "reporting) are recorded, not fixed here -- see docs/phase3_known_issues.md.")

    # ------------------------------------------------------------------
    # Test 9 (Slice 3 fix): the SAME article (same cites_id -> same
    # SourceRecordID) appears TWICE in one fetch. Before this fix, the
    # second occurrence's failure-recording path self-deadlocked
    # (empirically reproduced -- see the Slice 3 report): the whole
    # process hung forever with the run stuck at RUNNING. Wrapped in a
    # background thread with a hard 60s join so a regression shows up as
    # a FAIL here, not an indefinite wait.
    # ------------------------------------------------------------------
    t9_title = f"{MARKER_TITLE} T9 duplicate-in-run"
    t9_article = fake_article(t9_title, year=2024, cites_id="t9-dup-cites")
    patch(
        fetch=lambda sid: ([t9_article, dict(t9_article)], []),
        enrich=lambda title, authors: (None, None, None),
    )

    def _run_t9():
        run_main("fake-scholar-9", user_a)

    t9_thread = threading.Thread(target=_run_t9, daemon=True)
    t9_thread.start()
    t9_thread.join(60)
    t9_hung = t9_thread.is_alive()
    unpatch()

    if t9_hung:
        # Release whatever this hung run's connections are stuck on so
        # the rest of this suite (and anything run after it against
        # litrix_mt_test) isn't blocked too.
        cur.execute('SELECT pid FROM pg_stat_activity '
                    'WHERE datname = %s AND pid <> pg_backend_pid()', ("litrix_mt_test",))
        for (pid,) in cur.fetchall():
            cur.execute('SELECT pg_terminate_backend(%s)', (pid,))
        conn.commit()

    run9_id = None if t9_hung else latest_run_id(cur, tenant_a)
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
                    (run9_id, "scholar:fake-scholar-9:t9-dup-cites"))
        pir9_count = cur.fetchone()[0]

    t9_pass = (
        not t9_hung
        and run9_status == 'COMPLETED'
        and len(rp9_rows) == 1  # the paper was created exactly once, not twice
        and pir9_count == 1     # exactly one PaperImportRecord for that SourceRecordID
    )
    results['9_duplicate_source_record_id_no_hang'] = t9_pass
    print(f"\nTest 9 (duplicate SourceRecordID in one run, no hang): hung={t9_hung} (expected False) "
          f"run_status={run9_status} (expected COMPLETED) papers_created={len(rp9_rows)} (expected 1) "
          f"pir_count_for_key={pir9_count} (expected 1) -> {'PASS' if t9_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 10 (Phase 3.6, Slice 3): --run-token is stored verbatim in this
    # run's own ImportRun.ConfigurationSnapshot -- the mechanism accounts/
    # sync_views.py's post-scrape verification step looks this ImportRun
    # up by, instead of "the most recent ImportRun for this user". Also
    # confirms 'user' is now stored alongside it (scholar.py previously
    # passed no config_snapshot at all).
    # ------------------------------------------------------------------
    t10_title = f"{MARKER_TITLE} T10 run-token propagation"
    patch(
        fetch=lambda sid: ([fake_article(t10_title, year=2024, cites_id="t10cites")], []),
        enrich=lambda title, authors: (None, None, None),
    )
    run_main("fake-scholar-10", user_a, extra_args=["--run-token", "tok-t10-xyz"])
    unpatch()

    run10_id = latest_run_id(cur, tenant_a)
    if run10_id:
        created_run_ids.append(run10_id)
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title"=%s', (t10_title,))
    rp10_row = cur.fetchone()
    if rp10_row:
        created_paper_ids.append(rp10_row[0])
    cur.execute(
        'SELECT "ConfigurationSnapshot"->>\'run_token\', "ConfigurationSnapshot"->>\'user\' '
        'FROM "ImportRun" WHERE "ImportRunID" = %s', (run10_id,),
    )
    stored_run_token_10, stored_user_10 = cur.fetchone() if run10_id else (None, None)
    t10_pass = stored_run_token_10 == "tok-t10-xyz" and stored_user_10 == str(user_a)
    results['10_run_token_and_user_stored_in_configuration_snapshot'] = t10_pass
    print(f"\nTest 10 (--run-token + 'user' stored in ConfigurationSnapshot): "
          f"run_token={stored_run_token_10!r} (expected 'tok-t10-xyz') "
          f"user={stored_user_10!r} (expected '{user_a}') -> {'PASS' if t10_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 11 (2026-12-09 preprint policy decision): a brand-new paper
    # whose OpenAlex-enrichment DOI belongs to a known preprint server
    # (here, Research Square) is auto-excluded ON INSERT --
    # ExcludedReason='preprint'/ExcludedAt set -- while still being
    # written (never skipped like non_paper_filter.py's cases), still
    # visible to admins. Test 12 is the negative control: a normal DOI on
    # a new paper must NOT get excluded.
    # ------------------------------------------------------------------
    t11_title = f"{MARKER_TITLE} T11 preprint auto-exclude"
    t11_preprint_doi = "10.21203/rs.3.rs-9999999/v1"
    patch(
        fetch=lambda sid: ([fake_article(t11_title, cites_id="t11")], []),
        enrich=lambda title, authors: (t11_preprint_doi, "Research Square", None),
    )
    run_main("fake-scholar-11", user_a)
    unpatch()

    cur.execute('SELECT "PaperID","DOI","ExcludedReason","ExcludedAt" FROM "ResearchPaper" '
                'WHERE "Title"=%s', (t11_title,))
    rp11 = cur.fetchone()
    if rp11:
        created_paper_ids.append(rp11[0])
    run11_id = latest_run_id(cur, tenant_a)
    if run11_id and run11_id not in created_run_ids:
        created_run_ids.append(run11_id)
    t11_pass = (
        rp11 is not None and rp11[1] == t11_preprint_doi
        and rp11[2] == 'preprint' and rp11[3] is not None
    )
    results['11_preprint_doi_auto_excluded_on_insert'] = t11_pass
    print(f"\nTest 11 (preprint DOI auto-excluded on insert): "
          f"doi={rp11[1] if rp11 else None} excludedReason={rp11[2] if rp11 else None} "
          f"(expected 'preprint') excludedAt={rp11[3] if rp11 else None} (expected set) "
          f"-> {'PASS' if t11_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 12: negative control -- a normal (non-preprint) DOI on a new
    # paper must NOT be auto-excluded.
    # ------------------------------------------------------------------
    t12_title = f"{MARKER_TITLE} T12 non-preprint doi not excluded"
    patch(
        fetch=lambda sid: ([fake_article(t12_title, cites_id="t12")], []),
        enrich=lambda title, authors: ("10.1109/ACCESS.2023.1234567", "IEEE Access", None),
    )
    run_main("fake-scholar-12", user_a)
    unpatch()

    cur.execute('SELECT "PaperID","DOI","ExcludedReason" FROM "ResearchPaper" WHERE "Title"=%s',
                (t12_title,))
    rp12 = cur.fetchone()
    if rp12:
        created_paper_ids.append(rp12[0])
    run12_id = latest_run_id(cur, tenant_a)
    if run12_id and run12_id not in created_run_ids:
        created_run_ids.append(run12_id)
    t12_pass = rp12 is not None and rp12[2] is None
    results['12_non_preprint_doi_not_excluded'] = t12_pass
    print(f"\nTest 12 (non-preprint DOI, negative control): "
          f"excludedReason={rp12[2] if rp12 else None} (expected None) -> {'PASS' if t12_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 13 (2026-12-09 re-audit fix, PaperID 4742's real shape): a
    # preprint-prefixed DOI (arXiv) on a paper whose scraped venue names a
    # REAL journal must NOT be auto-excluded -- the DOI alone is not proof
    # the paper itself was never published.
    # ------------------------------------------------------------------
    t13_title = f"{MARKER_TITLE} T13 preprint doi real venue not excluded"
    patch(
        fetch=lambda sid: ([fake_article(t13_title, cites_id="t13")], []),
        enrich=lambda title, authors: ("10.48550/arXiv.2001.00001", "Computers, Materials & Continua", None),
    )
    run_main("fake-scholar-13", user_a)
    unpatch()

    cur.execute('SELECT "PaperID","DOI","ExcludedReason" FROM "ResearchPaper" WHERE "Title"=%s',
                (t13_title,))
    rp13 = cur.fetchone()
    if rp13:
        created_paper_ids.append(rp13[0])
    run13_id = latest_run_id(cur, tenant_a)
    if run13_id and run13_id not in created_run_ids:
        created_run_ids.append(run13_id)
    t13_pass = rp13 is not None and rp13[2] is None
    results['13_preprint_doi_real_journal_venue_not_excluded'] = t13_pass
    print(f"\nTest 13 (preprint DOI, real journal venue -- PaperID 4742 shape): "
          f"excludedReason={rp13[2] if rp13 else None} (expected None) -> {'PASS' if t13_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 14: Zenodo (10.5281) is review-only -- never auto-excluded even
    # with an empty scraped venue.
    # ------------------------------------------------------------------
    t14_title = f"{MARKER_TITLE} T14 zenodo doi never auto-excluded"
    patch(
        fetch=lambda sid: ([fake_article(t14_title, cites_id="t14")], []),
        enrich=lambda title, authors: ("10.5281/zenodo.1234567", "", None),
    )
    run_main("fake-scholar-14", user_a)
    unpatch()

    cur.execute('SELECT "PaperID","DOI","ExcludedReason" FROM "ResearchPaper" WHERE "Title"=%s',
                (t14_title,))
    rp14 = cur.fetchone()
    if rp14:
        created_paper_ids.append(rp14[0])
    run14_id = latest_run_id(cur, tenant_a)
    if run14_id and run14_id not in created_run_ids:
        created_run_ids.append(run14_id)
    t14_pass = rp14 is not None and rp14[2] is None
    results['14_zenodo_doi_never_auto_excluded'] = t14_pass
    print(f"\nTest 14 (Zenodo DOI, review-only): "
          f"excludedReason={rp14[2] if rp14 else None} (expected None) -> {'PASS' if t14_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup.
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
    cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s) AND "CitationsByYear" IS NULL',
                ([user_a, user_b],))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs.")

    # Leftover sweep by marker.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s', (f'{MARKER_TITLE}%',))
    leftover_papers = [r[0] for r in cur.fetchall()]
    if leftover_papers:
        print(f"Leftover-sweep found {len(leftover_papers)} marker-matched papers: {leftover_papers}")
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (leftover_papers,))
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" WHERE "ImportType"=\'SCHOLAR\'')
    leftover_runs_all = [r[0] for r in cur.fetchall()]
    leftover_runs = [r for r in leftover_runs_all if r not in created_run_ids]
    # Only sweep runs that are otherwise orphaned (no matching live researcher
    # would legitimately need to stay) -- scoped to this test's own markers by
    # requiring zero PaperImportRecord rows OR all-FAILED-with-no-paper, to
    # avoid ever touching a real run from outside this test.
    if leftover_runs:
        cur.execute('''SELECT "ImportRunID" FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)
                        AND ("InitiatedByUserID" IS NULL) AND "TenantID" IS NULL
                        AND "ErrorSummary" LIKE %s''',
                    (leftover_runs, f'%{NONEXISTENT_USER}%'))
        truly_leftover = [r[0] for r in cur.fetchall()]
        if truly_leftover:
            print(f"Leftover-sweep found {len(truly_leftover)} marker-matched orphan import runs: {truly_leftover}")
            cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (truly_leftover,))
            cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (truly_leftover,))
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
