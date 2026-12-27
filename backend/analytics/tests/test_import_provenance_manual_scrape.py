# Phase 3.2, Slice 6 -- ImportRun/PaperImportRecord/PaperFieldProvenance
# wiring tests for scrapers/manual.py.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_import_provenance_manual_scrape.py
#
# Hard requirement: connects ONLY to ::1:5433/litrix_mt_test -- never
# production, never Neon, never anything read from .env. Same guarded
# connection-factory pattern as the other Slice test files: manual.db is
# monkeypatched to ALWAYS return a connection to ::1:5433/litrix_mt_test,
# verified immediately after every connect. The real db() (litrix_db.db,
# which reads .env) is never called anywhere in this file.
#
# manual.RESEARCHERS (the hardcoded config dict) is monkeypatched wholesale
# per-test to an injected test config -- never the real ~6-researcher
# production list. openalex_by_doi/openalex_search_paper are monkeypatched
# per-test; no real network call is made anywhere in this file.
import builtins
import os
import sys
import json
import threading
import psycopg2
# Aliased -- main() below already defines its own local `patch()` helper
# (the OpenAlex monkeypatch function), which would otherwise shadow this.
from unittest.mock import patch as mock_patch

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, "scrapers"))

import manual  # noqa: E402 -- backend/scrapers/manual.py
manual.crossref_dates.issue_year = lambda doi: None     # never the network

# Phase 3.6, Slice 3: main() now also calls
# _maybe_verify_created_or_updated_papers() at the end of every
# successful run. That function opens a connection via
# affiliation_verifier.DB_KWARGS, which (unlike manual.db here, hardcoded
# to ::1:5433/litrix_mt_test) is built from the real ambient environment
# at affiliation_verifier.py's OWN import time -- letting it run for real
# in this file risks reaching a completely different database. Disabled
# for this whole script's run; its own behavior has dedicated, fully
# mocked unit tests in test_manual_auto_verify_trigger.py. The REAL
# function is saved here so Test 17 below can restore it for just that
# one test (it needs the real lazy-import behavior, not this no-op).
_REAL_MAYBE_VERIFY_CREATED_OR_UPDATED_PAPERS = manual._maybe_verify_created_or_updated_papers
manual._maybe_verify_created_or_updated_papers = lambda import_run_id: None

TABLES = ["ResearchPaper", "Authors", "Researcher", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals", "Tenant", "Users"]

MARKER = "[TEST-MANUAL]"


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


def latest_run_id(cur, tenant_id, import_type='MANUAL_SCRAPE'):
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" '
                'WHERE "TenantID" IS NOT DISTINCT FROM %s AND "ImportType"=%s '
                'ORDER BY "ImportRunID" DESC LIMIT 1', (tenant_id, import_type))
    row = cur.fetchone()
    return row[0] if row else None


def fake_oa(doi=None, pub_year=None, journal_name=None, issn=None, work_id=None,
            cited=0, authors=None):
    return {
        "doi": f"https://doi.org/{doi}" if doi else None,
        "publication_year": pub_year,
        "cited_by_count": cited,
        "primary_location": {"source": {"display_name": journal_name, "issn_l": issn}},
        "authorships": [{"author": {"display_name": a}} for a in (authors or [])],
        "id": f"https://openalex.org/{work_id}" if work_id else None,
    }


def paper_meta(title, year=2024, journal=None, doi=None):
    p = {"title": title, "year": year}
    if journal:
        p["journal"] = journal
    if doi:
        p["doi"] = doi
    return p


def researcher_config(name, papers, lastname_validators=None):
    return {"name": name, "lastname_validators": lastname_validators or ["nomatch"], "papers": papers}


def main():
    manual.db = test_db_connect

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
    created_journal_ids = []
    results = {}
    _user_counter = [0]

    def create_test_user(tenant_id):
        _user_counter[0] += 1
        n = _user_counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "FullName_Ar", "UserType",
                                  "Litrix_ID", "TenantID")
            VALUES (%s, %s, %s, 'Researcher', %s, %s)
            RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"{MARKER} User {n}", f"Lit-MANTEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        conn.commit()
        created_user_ids.append(uid)
        return uid

    def create_journal(name):
        cur.execute('INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"', (name,))
        jid = cur.fetchone()[0]
        conn.commit()
        created_journal_ids.append(jid)
        return jid

    def run_manual_main(args_list, researchers_dict):
        manual.RESEARCHERS = researchers_dict
        old_argv = sys.argv
        sys.argv = ["manual.py"] + args_list
        exit_code = None
        try:
            manual.main()
        except SystemExit as e:
            exit_code = e.code
        finally:
            sys.argv = old_argv
        return exit_code

    original_by_doi = manual.openalex_by_doi
    original_search = manual.openalex_search_paper

    def patch(by_doi=None, search=None):
        manual.openalex_by_doi = by_doi if by_doi is not None else (lambda doi: None)
        manual.openalex_search_paper = search if search is not None else (lambda t, y, ln: None)

    def unpatch():
        manual.openalex_by_doi = original_by_doi
        manual.openalex_search_paper = original_search

    def paper_row(title):
        cur.execute('SELECT "PaperID","TenantID","DOI","JournalID","Source" '
                    'FROM "ResearchPaper" WHERE "Title"=%s', (title,))
        return cur.fetchone()

    # ------------------------------------------------------------------
    # Test 1: --uid, paper found in OpenAlex -> CREATED, TenantID
    # correct, Title='Manual', the other fields 'OpenAlex'.
    # ------------------------------------------------------------------
    user_1 = create_test_user(tenant_a)
    t1_journal_name = f"{MARKER} T1 OpenAlex Journal"
    create_journal(t1_journal_name)
    t1_title = f"{MARKER} T1 found in openalex"
    cfg_1 = {user_1: researcher_config("Test One",
                                        [paper_meta(t1_title, year=2020, journal="Config Journal")])}
    oa_1 = fake_oa(doi="10.9999/test-manual-t1", pub_year=2024, journal_name=t1_journal_name,
                   work_id="Wman1")
    patch(search=lambda t, y, ln: oa_1)
    run_manual_main(["--uid", str(user_1)], cfg_1)
    unpatch()

    rp1 = paper_row(t1_title)
    if rp1:
        created_paper_ids.append(rp1[0])
    run1_id = latest_run_id(cur, tenant_a)
    if run1_id:
        created_run_ids.append(run1_id)
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run1_id,))
    run1_status = cur.fetchone()[0] if run1_id else None
    cur.execute('SELECT "FieldName","SourceProvider" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s',
                (run1_id,))
    pfp1 = {r[0]: r[1] for r in cur.fetchall()} if run1_id else {}
    t1_pass = (
        rp1 is not None and rp1[1] == tenant_a
        and run1_status == 'COMPLETED'
        and pfp1.get('Title') == 'Manual'
        and pfp1.get('PubYear') == 'OpenAlex'
        and pfp1.get('DOI') == 'OpenAlex'
        and pfp1.get('JournalID') == 'OpenAlex'
    )
    results['1_found_in_openalex_mixed_providers'] = t1_pass
    print(f"\nTest 1 (found in OpenAlex): paper_tenant={rp1[1] if rp1 else None} (expected {tenant_a}) "
          f"run_status={run1_status} provenance_providers={pfp1} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: --manual mode -> every provenance row 'Manual'.
    # ------------------------------------------------------------------
    user_2 = create_test_user(tenant_a)
    t2_title = f"{MARKER} T2 manual mode"
    cfg_2 = {user_2: researcher_config("Test Two",
                                        [paper_meta(t2_title, year=2021, journal="Config Journal 2",
                                                    doi="10.9999/test-manual-t2")])}
    run_manual_main(["--uid", str(user_2), "--manual"], cfg_2)

    rp2 = paper_row(t2_title)
    if rp2:
        created_paper_ids.append(rp2[0])
    run2_id = latest_run_id(cur, tenant_a)
    if run2_id and run2_id not in created_run_ids:
        created_run_ids.append(run2_id)
    cur.execute('SELECT DISTINCT "SourceProvider" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s',
                (run2_id,))
    providers2 = {r[0] for r in cur.fetchall()} if run2_id else set()
    t2_pass = (rp2 is not None and rp2[4] == 'Manual' and providers2 == {'Manual'})
    results['2_manual_mode_all_manual'] = t2_pass
    print(f"\nTest 2 (--manual mode): legacy_Source={rp2[4] if rp2 else None} (expected 'Manual') "
          f"providers={providers2} (expected {{'Manual'}}) -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: OpenAlex has no year/journal -> PubYear/JournalID fall
    # back to 'Manual'; DOI still 'OpenAlex' (oa had one).
    # ------------------------------------------------------------------
    user_3 = create_test_user(tenant_a)
    t3_journal_name = f"{MARKER} T3 Config Journal"
    create_journal(t3_journal_name)
    t3_title = f"{MARKER} T3 openalex missing year and journal"
    cfg_3 = {user_3: researcher_config("Test Three",
                                        [paper_meta(t3_title, year=2019, journal=t3_journal_name)])}
    oa_3 = fake_oa(doi="10.9999/test-manual-t3", pub_year=None, journal_name=None, work_id="Wman3")
    patch(search=lambda t, y, ln: oa_3)
    run_manual_main(["--uid", str(user_3)], cfg_3)
    unpatch()

    rp3 = paper_row(t3_title)
    if rp3:
        created_paper_ids.append(rp3[0])
    run3_id = latest_run_id(cur, tenant_a)
    if run3_id and run3_id not in created_run_ids:
        created_run_ids.append(run3_id)
    cur.execute('SELECT "FieldName","SourceProvider" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s',
                (run3_id,))
    pfp3 = {r[0]: r[1] for r in cur.fetchall()} if run3_id else {}
    t3_pass = (
        rp3 is not None
        and pfp3.get('DOI') == 'OpenAlex'
        and pfp3.get('PubYear') == 'Manual'
        and pfp3.get('JournalID') == 'Manual'
    )
    results['3_openalex_missing_year_journal_falls_back_to_manual'] = t3_pass
    print(f"\nTest 3 (OpenAlex missing year/journal): provenance_providers={pfp3} "
          f"(expected DOI=OpenAlex, PubYear=Manual, JournalID=Manual) -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: existing paper with DOI already set + OpenAlex has a DOI
    # -> SKIPPED, no provenance (not "enriched").
    # ------------------------------------------------------------------
    t4_title = f"{MARKER} T4 existing paper doi already set"
    t4_norm = manual.normalize_title(t4_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "JournalID", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2018, %s, NULL, 'Manual', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t4_title, t4_norm, "10.9999/test-manual-t4-existing"))
    t4_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t4_paper_id)
    conn.commit()

    user_4 = create_test_user(tenant_a)
    cfg_4 = {user_4: researcher_config("Test Four", [paper_meta(t4_title, year=2018)])}
    oa_4 = fake_oa(doi="10.9999/test-manual-t4-fromoa", pub_year=2024, journal_name=None, work_id="Wman4")
    patch(search=lambda t, y, ln: oa_4)
    run_manual_main(["--uid", str(user_4)], cfg_4)
    unpatch()

    run4_id = latest_run_id(cur, tenant_a)
    if run4_id and run4_id not in created_run_ids:
        created_run_ids.append(run4_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run4_id, t4_paper_id))
    op4 = cur.fetchone()
    cur.execute('SELECT COUNT(*) FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run4_id, t4_paper_id))
    pfp4_count = cur.fetchone()[0]
    cur.execute('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID"=%s', (t4_paper_id,))
    doi4_after = cur.fetchone()[0]
    t4_pass = (op4 is not None and op4[0] == 'SKIPPED' and pfp4_count == 0
               and doi4_after == "10.9999/test-manual-t4-existing")
    results['4_existing_doi_already_set_skipped_not_enriched'] = t4_pass
    print(f"\nTest 4 (existing DOI already set): operation_type={op4} (expected SKIPPED) "
          f"provenance_rows={pfp4_count} (expected 0) doi_unchanged={doi4_after!r} "
          f"-> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: existing paper missing JournalID -> UPDATED, provenance
    # for JournalID only.
    # ------------------------------------------------------------------
    t5_journal_name = f"{MARKER} T5 Journal"
    t5_journal_id = create_journal(t5_journal_name)
    t5_title = f"{MARKER} T5 existing paper missing journal"
    t5_norm = manual.normalize_title(t5_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "JournalID", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2017, %s, NULL, 'Manual', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t5_title, t5_norm, "10.9999/test-manual-t5-existing"))
    t5_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t5_paper_id)
    conn.commit()

    user_5 = create_test_user(tenant_a)
    cfg_5 = {user_5: researcher_config("Test Five", [paper_meta(t5_title, year=2017)])}
    oa_5 = fake_oa(doi="10.9999/test-manual-t5-existing", pub_year=2017, journal_name=t5_journal_name,
                   work_id="Wman5")
    patch(search=lambda t, y, ln: oa_5)
    run_manual_main(["--uid", str(user_5)], cfg_5)
    unpatch()

    run5_id = latest_run_id(cur, tenant_a)
    if run5_id and run5_id not in created_run_ids:
        created_run_ids.append(run5_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run5_id, t5_paper_id))
    op5 = cur.fetchone()
    cur.execute('SELECT "FieldName" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run5_id, t5_paper_id))
    pfp5 = [r[0] for r in cur.fetchall()]
    cur.execute('SELECT "JournalID" FROM "ResearchPaper" WHERE "PaperID"=%s', (t5_paper_id,))
    jid5_after = cur.fetchone()[0]
    t5_pass = (op5 is not None and op5[0] == 'UPDATED' and pfp5 == ['JournalID']
               and jid5_after == t5_journal_id)
    results['5_existing_missing_journal_updated_journal_only'] = t5_pass
    print(f"\nTest 5 (existing paper missing JournalID): operation_type={op5} "
          f"provenance_fields={pfp5} (expected ['JournalID']) journal_id={jid5_after} "
          f"(expected {t5_journal_id}) -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: OpenAlex raises mid-researcher -> that paper is FAILED, no
    # partial paper, the other papers are committed, the run continues.
    # ------------------------------------------------------------------
    user_6 = create_test_user(tenant_a)
    t6_ok_title_1 = f"{MARKER} T6 ok paper A"
    t6_fail_title = f"{MARKER} T6 fail paper"
    t6_ok_title_2 = f"{MARKER} T6 ok paper B"
    cfg_6 = {user_6: researcher_config("Test Six", [
        paper_meta(t6_ok_title_1, year=2020),
        paper_meta(t6_fail_title, year=2020),
        paper_meta(t6_ok_title_2, year=2020),
    ])}

    def search_raises_for(marker_title):
        def _search(t, y, ln):
            if t == marker_title:
                raise RuntimeError(f"Test 6: injected OpenAlex failure for {marker_title}")
            return None
        return _search

    patch(search=search_raises_for(t6_fail_title))
    run_manual_main(["--uid", str(user_6)], cfg_6)
    unpatch()

    run6_id = latest_run_id(cur, tenant_a)
    if run6_id and run6_id not in created_run_ids:
        created_run_ids.append(run6_id)
    rp6_ok1 = paper_row(t6_ok_title_1)
    rp6_fail = paper_row(t6_fail_title)
    rp6_ok2 = paper_row(t6_ok_title_2)
    for rp in (rp6_ok1, rp6_ok2):
        if rp:
            created_paper_ids.append(rp[0])
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run6_id,))
    run6_status = cur.fetchone()[0] if run6_id else None
    cur.execute('SELECT "SourceRecordID","OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s',
                (run6_id,))
    pir6_rows = cur.fetchall() if run6_id else []
    fail6 = [r for r in pir6_rows if r[1] == 'FAILED']
    created6 = [r for r in pir6_rows if r[1] == 'CREATED']
    t6_pass = (
        rp6_fail is None
        and rp6_ok1 is not None and rp6_ok2 is not None
        and run6_status == 'PARTIALLY_COMPLETED'
        and len(fail6) == 1
        and len(created6) == 2
    )
    results['6_openalex_raises_mid_researcher_others_committed'] = t6_pass
    print(f"\nTest 6 (OpenAlex raises mid-researcher): fail_paper_exists={rp6_fail is not None} "
          f"(expected False) ok1_exists={rp6_ok1 is not None} ok2_exists={rp6_ok2 is not None} "
          f"(both expected True) run_status={run6_status} (expected PARTIALLY_COMPLETED) "
          f"failed_count={len(fail6)} created_count={len(created6)} -> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: the same paper twice in the config -> one record, no hang
    # (60s thread guard, same self-deadlock concern as Slices 2/3/5).
    # ------------------------------------------------------------------
    user_7 = create_test_user(tenant_a)
    t7_title = f"{MARKER} T7 duplicate in config"
    t7_paper_meta = paper_meta(t7_title, year=2022, doi="10.9999/test-manual-t7-dup")
    cfg_7 = {user_7: researcher_config("Test Seven", [t7_paper_meta, dict(t7_paper_meta)])}
    patch(by_doi=lambda doi: None)

    def _run_t7():
        run_manual_main(["--uid", str(user_7)], cfg_7)

    t7_thread = threading.Thread(target=_run_t7, daemon=True)
    t7_thread.start()
    t7_thread.join(60)
    t7_hung = t7_thread.is_alive()
    unpatch()

    if t7_hung:
        cur.execute('SELECT pid FROM pg_stat_activity '
                    'WHERE datname = %s AND pid <> pg_backend_pid()', ("litrix_mt_test",))
        for (pid,) in cur.fetchall():
            cur.execute('SELECT pg_terminate_backend(%s)', (pid,))
        conn.commit()

    run7_id = None if t7_hung else latest_run_id(cur, tenant_a)
    if run7_id and run7_id not in created_run_ids:
        created_run_ids.append(run7_id)
    rp7 = None if t7_hung else paper_row(t7_title)
    if rp7:
        created_paper_ids.append(rp7[0])
    run7_status = None
    pir7_count = 0
    if run7_id:
        cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run7_id,))
        run7_status = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" '
                    'WHERE "ImportRunID"=%s AND "SourceRecordID"=%s',
                    (run7_id, "doi:10.9999/test-manual-t7-dup"))
        pir7_count = cur.fetchone()[0]
    t7_pass = (not t7_hung and run7_status == 'COMPLETED' and rp7 is not None and pir7_count == 1)
    results['7_duplicate_paper_in_config_no_hang'] = t7_pass
    print(f"\nTest 7 (duplicate paper in config, no hang): hung={t7_hung} (expected False) "
          f"run_status={run7_status} (expected COMPLETED) paper_created={rp7 is not None} "
          f"pir_count_for_key={pir7_count} (expected 1) -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: --uid not in config -> exit 1, no ImportRun.
    # ------------------------------------------------------------------
    before_t8 = snapshot_counts(conn)
    exit_code_8 = run_manual_main(["--uid", "999999"], {})
    after_t8 = snapshot_counts(conn)
    t8_pass = (exit_code_8 == 1 and before_t8 == after_t8)
    results['8_uid_not_in_config_exit_1_no_run'] = t8_pass
    print(f"\nTest 8 (--uid not in config): exit_code={exit_code_8} (expected 1) "
          f"counts_identical={before_t8 == after_t8} -> {'PASS' if t8_pass else 'FAIL'}")
    if not t8_pass:
        for t in TABLES:
            if before_t8[t] != after_t8[t]:
                print(f"  MISMATCH: {t} before={before_t8[t]} after={after_t8[t]}")

    # ------------------------------------------------------------------
    # Test 9: --uid with a NULL tenant -> FAILED, exit 1, no OpenAlex
    # call at all.
    # ------------------------------------------------------------------
    user_9 = create_test_user(None)
    call_count_9 = [0]

    def counting_search(t, y, ln):
        call_count_9[0] += 1
        return None

    cfg_9 = {user_9: researcher_config("Test Nine", [paper_meta(f"{MARKER} T9 should-never-be-fetched")])}
    patch(search=counting_search)
    exit_code_9 = run_manual_main(["--uid", str(user_9)], cfg_9)
    unpatch()

    run9_id = latest_run_id(cur, None)
    if run9_id:
        created_run_ids.append(run9_id)
    cur.execute('SELECT "Status","ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run9_id,))
    run9_status, run9_err = cur.fetchone() if run9_id else (None, None)
    t9_pass = (
        exit_code_9 == 1
        and call_count_9[0] == 0
        and run9_id is not None and run9_status == 'FAILED'
        and run9_err is not None and str(user_9) in run9_err
    )
    results['9_null_tenant_user_failed_no_openalex_call'] = t9_pass
    print(f"\nTest 9 (NULL-tenant --uid): exit_code={exit_code_9} (expected 1) "
          f"openalex_calls={call_count_9[0]} (expected 0) run_status={run9_status} (expected FAILED) "
          f"ErrorSummary={run9_err!r} -> {'PASS' if t9_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 10: batch with 2 tenants + 1 NULL-tenant researcher ->
    # per-researcher tenants correct, the NULL one skipped,
    # PARTIALLY_COMPLETED.
    # ------------------------------------------------------------------
    user_10a = create_test_user(tenant_a)
    user_10b = create_test_user(tenant_b)
    user_10_null = create_test_user(None)
    t10a_title = f"{MARKER} T10 paper tenant_a"
    t10b_title = f"{MARKER} T10 paper tenant_b"
    t10null_title = f"{MARKER} T10 should-never-be-fetched"
    cfg_10 = {
        user_10a: researcher_config("Test Ten A", [paper_meta(t10a_title, year=2021)]),
        user_10b: researcher_config("Test Ten B", [paper_meta(t10b_title, year=2021)]),
        user_10_null: researcher_config("Test Ten Null", [paper_meta(t10null_title, year=2021)]),
    }
    call_count_10 = [0]

    def counting_search_10(t, y, ln):
        call_count_10[0] += 1
        return None

    patch(search=counting_search_10)
    run_manual_main([], cfg_10)
    unpatch()

    run10_id = latest_run_id(cur, None)
    if run10_id and run10_id not in created_run_ids:
        created_run_ids.append(run10_id)
    rp10a = paper_row(t10a_title)
    rp10b = paper_row(t10b_title)
    rp10null = paper_row(t10null_title)
    for rp in (rp10a, rp10b):
        if rp:
            created_paper_ids.append(rp[0])
    cur.execute('SELECT "Status","ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run10_id,))
    run10_status, run10_err = cur.fetchone() if run10_id else (None, None)
    t10_pass = (
        rp10a is not None and rp10a[1] == tenant_a
        and rp10b is not None and rp10b[1] == tenant_b
        and rp10null is None
        and run10_status == 'PARTIALLY_COMPLETED'
        and run10_err is not None and f"UID {user_10_null}" in run10_err
        and call_count_10[0] == 2  # only the 2 valid-tenant researchers' papers were ever looked up
    )
    results['10_batch_two_tenants_plus_null_skipped'] = t10_pass
    print(f"\nTest 10 (batch, 2 tenants + 1 NULL): rp_a_tenant={rp10a[1] if rp10a else None} "
          f"(expected {tenant_a}) rp_b_tenant={rp10b[1] if rp10b else None} (expected {tenant_b}) "
          f"null_researcher_paper_exists={rp10null is not None} (expected False) "
          f"run_status={run10_status} (expected PARTIALLY_COMPLETED) openalex_calls={call_count_10[0]} "
          f"(expected 2) -> {'PASS' if t10_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 11: KeyboardInterrupt (batch mode, 2 researchers) -> the
    # SECOND researcher's crash propagates out, the WHOLE run closes
    # FAILED with the REAL aggregate counts (the FIRST researcher's
    # already-committed paper), not a forced 0/0.
    # ------------------------------------------------------------------
    user_11a = create_test_user(tenant_a)
    user_11b = create_test_user(tenant_b)
    t11_ok_title = f"{MARKER} T11 ok paper (researcher A)"
    t11_kbi_title = f"{MARKER} T11 kbi paper (researcher B)"
    cfg_11 = {
        user_11a: researcher_config("Test Eleven A", [paper_meta(t11_ok_title, year=2023)]),
        user_11b: researcher_config("Test Eleven B", [paper_meta(t11_kbi_title, year=2023)]),
    }

    def search_kbi_for(marker_title):
        def _search(t, y, ln):
            if t == marker_title:
                raise KeyboardInterrupt(f"Test 11: injected for {marker_title}")
            return None
        return _search

    patch(search=search_kbi_for(t11_kbi_title))
    old_argv = sys.argv
    sys.argv = ["manual.py"]
    manual.RESEARCHERS = cfg_11
    kbi_caught = False
    try:
        manual.main()
    except KeyboardInterrupt:
        kbi_caught = True
    finally:
        sys.argv = old_argv
    unpatch()

    rp11_ok = paper_row(t11_ok_title)
    if rp11_ok:
        created_paper_ids.append(rp11_ok[0])
    run11_id = latest_run_id(cur, None)
    if run11_id and run11_id not in created_run_ids:
        created_run_ids.append(run11_id)
    cur.execute('SELECT "Status","ErrorSummary","TotalRecords","SuccessfulRecords","FailedRecords" '
                'FROM "ImportRun" WHERE "ImportRunID"=%s', (run11_id,))
    run11_row = cur.fetchone() if run11_id else (None, None, None, None, None)
    run11_status, run11_err, run11_total, run11_success, run11_failed = run11_row
    t11_pass = (
        kbi_caught and run11_status == 'FAILED'
        and run11_err is not None and 'KeyboardInterrupt' in run11_err
        and run11_total == 1 and run11_success == 1 and run11_failed == 0
        and rp11_ok is not None
    )
    results['11_keyboard_interrupt_real_counts'] = t11_pass
    print(f"\nTest 11 (KeyboardInterrupt mid-batch): caught={kbi_caught} run_status={run11_status} "
          f"(expected FAILED) ErrorSummary={run11_err!r} Total/Success/Failed="
          f"{run11_total}/{run11_success}/{run11_failed} (expected 1/1/0) "
          f"ok_paper_committed={rp11_ok is not None} -> {'PASS' if t11_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 12 (fix 1): the config's own DOI already belongs to ANOTHER
    # paper -> the new paper is still inserted, WITHOUT that DOI
    # (CREATED), no DOI provenance row, and the other paper is unchanged.
    # ------------------------------------------------------------------
    t12_other_title = f"{MARKER} T12 other paper owning the doi"
    t12_other_norm = manual.normalize_title(t12_other_title)
    t12_shared_doi = "10.9999/test-manual-t12-shared"
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2015, %s, 'Manual', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t12_other_title, t12_other_norm, t12_shared_doi))
    t12_other_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t12_other_paper_id)
    conn.commit()

    user_12 = create_test_user(tenant_a)
    t12_title = f"{MARKER} T12 new paper, doi already owned"
    cfg_12 = {user_12: researcher_config("Test Twelve",
                                          [paper_meta(t12_title, year=2024, doi=t12_shared_doi)])}
    run_manual_main(["--uid", str(user_12), "--manual"], cfg_12)

    rp12 = paper_row(t12_title)
    if rp12:
        created_paper_ids.append(rp12[0])
    run12_id = latest_run_id(cur, tenant_a)
    if run12_id and run12_id not in created_run_ids:
        created_run_ids.append(run12_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run12_id, rp12[0] if rp12 else None))
    op12 = cur.fetchone()
    cur.execute('SELECT "FieldName" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run12_id, rp12[0] if rp12 else None))
    pfp12_fields = [r[0] for r in cur.fetchall()]
    cur.execute('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID"=%s', (t12_other_paper_id,))
    other12_doi_after = cur.fetchone()[0]
    t12_pass = (
        rp12 is not None and rp12[2] is None  # new paper's own DOI column is NULL
        and op12 is not None and op12[0] == 'CREATED'
        and 'DOI' not in pfp12_fields
        and other12_doi_after == t12_shared_doi  # the other paper's DOI is unchanged
    )
    results['12_doi_owned_by_other_paper_on_insert'] = t12_pass
    print(f"\nTest 12 (DOI owned by another paper, on INSERT): new_paper_doi={rp12[2] if rp12 else None} "
          f"(expected None) operation_type={op12} (expected CREATED) provenance_fields={pfp12_fields} "
          f"(DOI must be absent) other_paper_doi_unchanged={other12_doi_after == t12_shared_doi} "
          f"-> {'PASS' if t12_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 13 (fix 1): an existing paper with no DOI, where the oa DOI
    # belongs to ANOTHER paper -> still linked (no UniqueViolation, no
    # FAILED record), DOI dropped, no DOI provenance row.
    # ------------------------------------------------------------------
    t13_other_title = f"{MARKER} T13 other paper owning the doi"
    t13_other_norm = manual.normalize_title(t13_other_title)
    t13_shared_doi = "10.9999/test-manual-t13-shared"
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2015, %s, 'Manual', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t13_other_title, t13_other_norm, t13_shared_doi))
    t13_other_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t13_other_paper_id)

    t13_title = f"{MARKER} T13 existing paper, oa doi already owned"
    t13_norm = manual.normalize_title(t13_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "JournalID", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2016, NULL, NULL, 'Manual', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t13_title, t13_norm))
    t13_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t13_paper_id)
    conn.commit()

    user_13 = create_test_user(tenant_a)
    cfg_13 = {user_13: researcher_config("Test Thirteen", [paper_meta(t13_title, year=2016)])}
    oa_13 = fake_oa(doi=t13_shared_doi, pub_year=None, journal_name=None, work_id="Wman13")
    patch(search=lambda t, y, ln: oa_13)
    run_manual_main(["--uid", str(user_13)], cfg_13)
    unpatch()

    run13_id = latest_run_id(cur, tenant_a)
    if run13_id and run13_id not in created_run_ids:
        created_run_ids.append(run13_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run13_id, t13_paper_id))
    op13 = cur.fetchone()
    cur.execute('SELECT COUNT(*) FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s '
                'AND "FieldName"=\'DOI\'', (run13_id, t13_paper_id))
    doi_pfp13_count = cur.fetchone()[0]
    cur.execute('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID"=%s', (t13_paper_id,))
    doi13_after = cur.fetchone()[0]
    cur.execute('SELECT 1 FROM "Authors" WHERE "UserID"=%s AND "PaperID"=%s', (user_13, t13_paper_id))
    linked13 = cur.fetchone() is not None
    cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "OperationType"=\'FAILED\'',
                (run13_id,))
    failed13_count = cur.fetchone()[0]
    t13_pass = (
        op13 is not None and op13[0] in ('SKIPPED', 'UPDATED')
        and doi_pfp13_count == 0
        and doi13_after is None
        and linked13
        and failed13_count == 0
    )
    results['13_doi_owned_by_other_paper_on_existing_row'] = t13_pass
    print(f"\nTest 13 (DOI owned by another paper, existing row): operation_type={op13} "
          f"(expected SKIPPED or UPDATED) doi_provenance_rows={doi_pfp13_count} (expected 0) "
          f"doi_after={doi13_after!r} (expected None) linked={linked13} failed_records={failed13_count} "
          f"(expected 0) -> {'PASS' if t13_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 14 (fix 2): --uid X --force runs normally (no crash from an
    # unrecognized argument).
    # ------------------------------------------------------------------
    user_14 = create_test_user(tenant_a)
    t14_title = f"{MARKER} T14 force flag accepted"
    cfg_14 = {user_14: researcher_config("Test Fourteen", [paper_meta(t14_title, year=2024)])}
    exit_code_14 = run_manual_main(["--uid", str(user_14), "--force", "--manual"], cfg_14)

    rp14 = paper_row(t14_title)
    if rp14:
        created_paper_ids.append(rp14[0])
    run14_id = latest_run_id(cur, tenant_a)
    if run14_id and run14_id not in created_run_ids:
        created_run_ids.append(run14_id)
    t14_pass = (exit_code_14 in (0, None) and rp14 is not None)
    results['14_force_flag_accepted_no_op'] = t14_pass
    print(f"\nTest 14 (--force accepted as no-op): exit_code={exit_code_14} (expected 0/None) "
          f"paper_created={rp14 is not None} -> {'PASS' if t14_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 15 (Phase 3.6, Slice 3): --uid X --run-token TOKEN runs
    # normally (no crash from an unrecognized argument) -- same
    # no-op-acceptance reasoning as --force (Test 14). manual.py doesn't
    # use the token itself (see its own --run-token help text).
    # ------------------------------------------------------------------
    user_15 = create_test_user(tenant_a)
    t15_title = f"{MARKER} T15 run-token flag accepted"
    cfg_15 = {user_15: researcher_config("Test Fifteen", [paper_meta(t15_title, year=2024)])}
    patch(search=lambda t, y, ln: None)
    exit_code_15 = run_manual_main(["--uid", str(user_15), "--run-token", "tok-t15-noop"], cfg_15)
    unpatch()

    rp15 = paper_row(t15_title)
    if rp15:
        created_paper_ids.append(rp15[0])
    run15_id = latest_run_id(cur, tenant_a)
    if run15_id and run15_id not in created_run_ids:
        created_run_ids.append(run15_id)
    t15_pass = (exit_code_15 in (0, None) and rp15 is not None)
    results['15_run_token_flag_accepted_no_op'] = t15_pass
    print(f"\nTest 15 (--run-token accepted as no-op): exit_code={exit_code_15} (expected 0/None) "
          f"paper_created={rp15 is not None} -> {'PASS' if t15_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 16 (Phase 3.6, Slice 3): ConfigurationSnapshot stores the
    # unified 'user' key ALONGSIDE the original 'uid' key, unchanged --
    # backward compatibility for any existing reader of the old key.
    # ------------------------------------------------------------------
    user_16 = create_test_user(tenant_a)
    t16_title = f"{MARKER} T16 unified snapshot key"
    cfg_16 = {user_16: researcher_config("Test Sixteen", [paper_meta(t16_title, year=2024)])}
    patch(search=lambda t, y, ln: None)
    run_manual_main(["--uid", str(user_16)], cfg_16)
    unpatch()

    rp16 = paper_row(t16_title)
    if rp16:
        created_paper_ids.append(rp16[0])
    run16_id = latest_run_id(cur, tenant_a)
    if run16_id and run16_id not in created_run_ids:
        created_run_ids.append(run16_id)
    cur.execute(
        'SELECT "ConfigurationSnapshot"->>\'user\', "ConfigurationSnapshot"->>\'uid\' '
        'FROM "ImportRun" WHERE "ImportRunID" = %s', (run16_id,),
    )
    stored_user_16, stored_uid_16 = cur.fetchone() if run16_id else (None, None)
    t16_pass = stored_user_16 == str(user_16) and stored_uid_16 == str(user_16)
    results['16_configuration_snapshot_has_both_user_and_uid_keys'] = t16_pass
    print(f"\nTest 16 ('user' + 'uid' both stored): user={stored_user_16!r} uid={stored_uid_16!r} "
          f"(both expected '{user_16}') -> {'PASS' if t16_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 17 (Phase 3.6, Slice 3 fix, 2026-12-02): if affiliation_verifier
    # can't even be IMPORTED (simulating its own module-level DB-config
    # loader calling sys.exit() -> SystemExit, not a plain Exception)
    # during manual.py's lazy `import affiliation_verifier`, the run
    # still completes normally and its ImportRun stays COMPLETED -- never
    # FAILED. Restores the REAL _maybe_verify_created_or_updated_papers
    # for just this one test (every other test here uses the no-op
    # override installed at the top of this file).
    # ------------------------------------------------------------------
    user_17 = create_test_user(tenant_a)
    t17_title = f"{MARKER} T17 verifier import failure tolerated"
    cfg_17 = {user_17: researcher_config("Test Seventeen", [paper_meta(t17_title, year=2024)])}
    t17_oa = fake_oa(doi="10.9999/test-manual-t17", pub_year=2024, work_id="Wman17")
    patch(search=lambda t, y, ln: t17_oa)

    original_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == 'affiliation_verifier':
            raise SystemExit(1)
        return original_import(name, *args, **kwargs)

    manual._maybe_verify_created_or_updated_papers = _REAL_MAYBE_VERIFY_CREATED_OR_UPDATED_PAPERS
    try:
        with mock_patch('builtins.__import__', side_effect=fake_import):
            exit_code_17 = run_manual_main(["--uid", str(user_17)], cfg_17)
    finally:
        manual._maybe_verify_created_or_updated_papers = lambda import_run_id: None
    unpatch()

    rp17 = paper_row(t17_title)
    if rp17:
        created_paper_ids.append(rp17[0])
    run17_id = latest_run_id(cur, tenant_a)
    if run17_id and run17_id not in created_run_ids:
        created_run_ids.append(run17_id)
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID" = %s', (run17_id,))
    run17_status = cur.fetchone()[0] if run17_id else None
    t17_pass = (exit_code_17 in (0, None) and rp17 is not None and run17_status == 'COMPLETED')
    results['17_verifier_import_system_exit_tolerated_run_stays_completed'] = t17_pass
    print(f"\nTest 17 (affiliation_verifier import raises SystemExit, tolerated): "
          f"exit_code={exit_code_17} (expected 0/None) paper_created={rp17 is not None} "
          f"run_status={run17_status!r} (expected 'COMPLETED') -> {'PASS' if t17_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order).
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    if created_paper_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "PaperFieldProvenance" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    if created_paper_ids:
        cur.execute('DELETE FROM "PaperImportRecord" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_run_ids:
        cur.execute('DELETE FROM "ImportRun" WHERE "ImportRunID" = ANY(%s)', (created_run_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "Authors" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    if created_journal_ids:
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', (created_journal_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs, "
          f"{len(created_user_ids)} users, {len(created_journal_ids)} journals.")

    # Marker-based safety sweep.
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
    cur.execute('SELECT "JournalID" FROM "Journals" WHERE "JournalName" LIKE %s', (f'{MARKER}%',))
    leftover_journals = [r[0] for r in cur.fetchall()]
    if leftover_journals:
        print(f"Leftover-sweep found {len(leftover_journals)} marker-matched orphan journals: {leftover_journals}")
        cur.execute('DELETE FROM "Journals" WHERE "JournalID" = ANY(%s)', (leftover_journals,))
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
    print(f"\nVERDICT: {'SLICE 6 PASSED' if all_pass else 'SLICE 6 FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
