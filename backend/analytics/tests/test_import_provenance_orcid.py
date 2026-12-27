# Phase 3.2, Slice 5 -- ImportRun/PaperImportRecord/PaperFieldProvenance
# wiring tests for scrapers/orcid.py and scrapers/openalex_new_papers.py,
# PLUS the two "hybrid" tests covering upsert_work()/mode_sync()'s two
# callers outside this slice's file scope (scrapers/scopus.py's mode_sync
# call, tools/sync_all_researchers.py's direct upsert_work call) -- see
# this slice's own report for why those two files are not touched.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_import_provenance_orcid.py
#
# Hard requirement: connects ONLY to ::1:5433/litrix_mt_test -- never
# production, never Neon, never anything read from .env. Same guarded
# connection-factory pattern as test_import_provenance_scholar.py: both
# orcid.db and openalex_new_papers.db are monkeypatched to ALWAYS return a
# connection to ::1:5433/litrix_mt_test, verified immediately after every
# connect. The real db() (litrix_db.db, which reads .env) is never called
# anywhere in this file.
#
# openalex_new_papers.py imports openalex_get/db/sync_work/link_author/
# source_record_id_for_work BY NAME from orcid.py,
# so monkeypatching orcid.* would NOT affect openalex_new_papers's own
# already-bound references -- patch targets for it are always
# openalex_new_papers.<name>, never orcid.<name> (same gotcha noted in
# test_import_provenance_scholar_new_papers.py).
#
# No real network call is made anywhere in this file: orcid.py's own
# fetch_works_by_orcid/openalex_works_by_author_id/check_cooldown, and
# openalex_new_papers.py's own openalex_get/openalex_works_with_status,
# are all monkeypatched per-test.
import os
import sys
import json
import shutil
import tempfile
import threading
import psycopg2
from pathlib import Path

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, "scrapers"))

import orcid  # noqa: E402 -- backend/scrapers/orcid.py
orcid.crossref_dates.issue_year = lambda doi: None     # never the network
import openalex_new_papers  # noqa: E402 -- backend/scrapers/openalex_new_papers.py

TABLES = ["ResearchPaper", "Authors", "Researcher", "ImportRun",
          "PaperImportRecord", "PaperFieldProvenance", "Journals", "Tenant", "Users"]

MARKER = "[TEST-ORCID]"
OURS = "Faculty of Computing and Information, Al-Baha University, Saudi Arabia"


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


def latest_run_id(cur, tenant_id, import_type):
    cur.execute('SELECT "ImportRunID" FROM "ImportRun" '
                'WHERE "TenantID" IS NOT DISTINCT FROM %s AND "ImportType"=%s '
                'ORDER BY "ImportRunID" DESC LIMIT 1', (tenant_id, import_type))
    row = cur.fetchone()
    return row[0] if row else None


def fake_work(title, doi=None, openalex_id=None, authors=None, pub_year=2024,
              journal_name=None, issn=None, abstract_index=None, author_ids=None, affiliation=None):
    """authors / author_ids are parallel lists -- author_ids lets a test
    make the evidence match a SPECIFIC authorship entry (and so pass that
    entry's name to link_author()), by giving one
    author an "id" equal to the --openalex-id this work is synced under.
    affiliation: printed for every author. Without it the evidence is never
    strong, so the paper is stored but not linked (author_linking.py)."""
    authors = authors or ["A. Author"]
    author_ids = author_ids or [None] * len(authors)
    authorships = []
    for name, aid in zip(authors, author_ids):
        a = {"display_name": name}
        if aid:
            a["id"] = f"https://openalex.org/{aid}"
        authorships.append({"author": a, "raw_author_name": name,
                            "raw_affiliation_strings": [affiliation] if affiliation else []})
    return {
        "title": title,
        "doi": f"https://doi.org/{doi}" if doi else None,
        "publication_year": pub_year,
        "cited_by_count": 0,
        "primary_location": {"source": {"display_name": journal_name, "issn_l": issn}},
        "authorships": authorships,
        "id": f"https://openalex.org/{openalex_id}" if openalex_id else None,
        "abstract_inverted_index": abstract_index,
    }


def fake_orcid_fallback_work(title, put_code, pub_year=2024, journal_name=None):
    """Shape produced by orcid.orcid_to_openalex_shape() for a pure
    ORCID-only entry (no DOI, no OpenAlex Work ID)."""
    return {
        "title": title,
        "doi": None,
        "publication_year": pub_year,
        "cited_by_count": 0,
        "primary_location": {"source": {"display_name": journal_name, "issn_l": None}},
        "authorships": [],
        "id": None,
        "_orcid_fallback": True,
        "_orcid_put_code": put_code,
    }


def main():
    orcid.db = test_db_connect
    orcid.author_linking.fetch_crossref = lambda doi: ()  # never the network
    openalex_new_papers.db = test_db_connect

    # Phase 3.2, Slice 5 fix: redirect openalex_new_papers.py's own
    # run-report JSON output to a throwaway temp dir instead of the
    # repo's real backend/reports/ -- this test run must never write
    # [TEST-ORCID] artifacts there. Restored + removed at the very end,
    # in a try/finally so it happens even if an assertion fails.
    original_reports_dir = openalex_new_papers.REPORTS_DIR
    tmp_reports_dir = Path(tempfile.mkdtemp(prefix="litrix_test_onp_reports_"))
    openalex_new_papers.REPORTS_DIR = tmp_reports_dir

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
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "FullName_Ar", "UserType",
                                  "Litrix_ID", "TenantID")
            VALUES (%s, %s, %s, 'Researcher', %s, %s)
            RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"{MARKER} User {n}", f"Lit-ORTEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        conn.commit()
        created_user_ids.append(uid)
        return uid

    def rename_user(uid, name):
        """The name the evidence compares with the printed one."""
        cur.execute('UPDATE "Users" SET "ScholarDisplayName" = %s WHERE "UserID" = %s', (name, uid))
        conn.commit()

    def create_openalex_researcher(tenant_id, openalex_id):
        uid = create_test_user(tenant_id)
        cur.execute('INSERT INTO "Researcher" ("UserID", "OpenAlex_AuthorID") VALUES (%s, %s)',
                    (uid, openalex_id))
        conn.commit()
        return uid

    def neutralize_researchers(user_ids):
        """NULLs OpenAlex_AuthorID so these researchers vanish from a LATER
        batch-mode (no --user) openalex_new_papers.py run in THIS process,
        without deleting any data -- same reasoning as
        test_import_provenance_scholar_new_papers.py's own neutralize().
        Full deletion happens once, at the very end."""
        for uid in user_ids:
            cur.execute('UPDATE "Researcher" SET "OpenAlex_AuthorID" = NULL WHERE "UserID" = %s', (uid,))
        conn.commit()

    def run_orcid_main(args_list):
        old_argv = sys.argv
        sys.argv = ["orcid.py"] + args_list
        exit_code = None
        try:
            orcid.main()
        except SystemExit as e:
            exit_code = e.code
        finally:
            sys.argv = old_argv
        return exit_code

    def run_onp_main(args_list):
        old_argv = sys.argv
        sys.argv = ["openalex_new_papers.py"] + args_list
        exit_code = None
        try:
            openalex_new_papers.main()
        except SystemExit as e:
            exit_code = e.code
        finally:
            sys.argv = old_argv
        return exit_code

    original_owbai = orcid.openalex_works_by_author_id
    original_fwbo = orcid.fetch_works_by_orcid
    original_cooldown = orcid.check_cooldown
    original_link_author = orcid.link_author

    def patch(owbai=None, fwbo=None):
        orcid.check_cooldown = lambda c, uid: (True, {})
        if owbai is not None:
            orcid.openalex_works_by_author_id = owbai
        if fwbo is not None:
            orcid.fetch_works_by_orcid = fwbo

    def unpatch():
        orcid.openalex_works_by_author_id = original_owbai
        orcid.fetch_works_by_orcid = original_fwbo
        orcid.check_cooldown = original_cooldown
        orcid.link_author = original_link_author

    def paper_row(title):
        cur.execute('SELECT "PaperID","TenantID","DOI","Source" FROM "ResearchPaper" WHERE "Title"=%s',
                    (title,))
        return cur.fetchone()

    # ------------------------------------------------------------------
    # Test 1: --openalex-id, new work -> ResearchPaper.TenantID correct
    # (the key regression), ImportRun COMPLETED, CREATED record,
    # provenance rows with SourceProvider='OpenAlex'.
    # ------------------------------------------------------------------
    user_1 = create_test_user(tenant_a)
    t1_title = f"{MARKER} T1 new openalex work"
    t1_work = fake_work(t1_title, doi="10.9999/test-orcid-t1", openalex_id="Wt1",
                         pub_year=2024, authors=["A. Researcher"])
    patch(owbai=lambda aid: [t1_work])
    run_orcid_main(["--openalex-id", "Wt1", "--user", str(user_1)])
    unpatch()

    rp1 = paper_row(t1_title)
    if rp1:
        created_paper_ids.append(rp1[0])
    run1_id = latest_run_id(cur, tenant_a, 'OPENALEX')
    if run1_id:
        created_run_ids.append(run1_id)
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run1_id,))
    run1_status = cur.fetchone()[0] if run1_id else None
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run1_id,))
    pir1 = [r[0] for r in cur.fetchall()] if run1_id else []
    cur.execute('SELECT "FieldName","SourceProvider" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s',
                (run1_id,))
    pfp1_rows = cur.fetchall() if run1_id else []
    pfp1_fields = sorted(r[0] for r in pfp1_rows)
    pfp1_providers = {r[1] for r in pfp1_rows}
    t1_pass = (
        rp1 is not None and rp1[1] == tenant_a
        and run1_status == 'COMPLETED'
        and pir1 == ['CREATED']
        and pfp1_fields == ['DOI', 'OpenAlexWorkID', 'PubYear', 'Title']
        and pfp1_providers == {'OpenAlex'}
    )
    results['1_new_work_tenant_and_provenance'] = t1_pass
    print(f"\nTest 1 (new OpenAlex work): paper_tenant={rp1[1] if rp1 else None} (expected {tenant_a}) "
          f"run_status={run1_status} pir={pir1} pfp_fields={pfp1_fields} providers={pfp1_providers} "
          f"-> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: --orcid, an _orcid_fallback work -> SourceProvider='ORCID',
    # legacy "Source" column unchanged ('Manual'), SourceRecordID uses the
    # orcid:<put-code> fallback tier.
    # ------------------------------------------------------------------
    user_2 = create_test_user(tenant_a)
    t2_title = f"{MARKER} T2 orcid-only fallback work"
    t2_work = fake_orcid_fallback_work(t2_title, put_code="pc-t2-12345", pub_year=2023)
    patch(fwbo=lambda orcid_str, strict=False: [t2_work])
    run_orcid_main(["--orcid", "0000-0000-0000-0001", "--user", str(user_2), "--strict"])
    unpatch()

    rp2 = paper_row(t2_title)
    if rp2:
        created_paper_ids.append(rp2[0])
    run2_id = latest_run_id(cur, tenant_a, 'ORCID')
    if run2_id:
        created_run_ids.append(run2_id)
    cur.execute('SELECT DISTINCT "SourceProvider" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s',
                (run2_id,))
    providers2 = {r[0] for r in cur.fetchall()} if run2_id else set()
    cur.execute('SELECT "SourceRecordID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s', (run2_id,))
    src2 = cur.fetchone()[0] if run2_id else None
    t2_pass = (
        rp2 is not None and rp2[3] == 'Manual'  # legacy Source column, NOT changed by Slice 5
        and providers2 == {'ORCID'}
        and src2 == 'orcid:pc-t2-12345'
    )
    results['2_orcid_fallback_source_provider'] = t2_pass
    print(f"\nTest 2 (_orcid_fallback work): legacy_Source={rp2[3] if rp2 else None} (expected 'Manual') "
          f"providers={providers2} (expected {{'ORCID'}}) source_record_id={src2!r} "
          f"(expected 'orcid:pc-t2-12345') -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: existing paper missing ONLY Abstract -> UPDATED, provenance
    # for Abstract alone (DOI/OpenAlexWorkID already present, JournalID
    # stays NULL on both sides).
    # ------------------------------------------------------------------
    t3_title = f"{MARKER} T3 existing paper abstract-only"
    t3_norm = orcid.normalize_title(t3_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "OpenAlexWorkID", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2020, %s, %s, 'OpenAlex', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t3_title, t3_norm, "10.9999/test-orcid-t3", "Wt3"))
    t3_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t3_paper_id)
    conn.commit()

    user_3 = create_test_user(tenant_a)
    t3_work = fake_work(t3_title, doi="10.9999/test-orcid-t3", openalex_id="Wt3",
                         abstract_index={"hello": [0], "world": [1]})
    patch(owbai=lambda aid: [t3_work])
    run_orcid_main(["--openalex-id", "Wt3", "--user", str(user_3)])
    unpatch()

    run3_id = latest_run_id(cur, tenant_a, 'OPENALEX')
    if run3_id and run3_id not in created_run_ids:
        created_run_ids.append(run3_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run3_id, t3_paper_id))
    op3 = cur.fetchone()
    cur.execute('SELECT "FieldName" FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run3_id, t3_paper_id))
    pfp3 = [r[0] for r in cur.fetchall()]
    cur.execute('SELECT "Abstract" FROM "ResearchPaper" WHERE "PaperID"=%s', (t3_paper_id,))
    abstract3 = cur.fetchone()[0]
    t3_pass = (op3 is not None and op3[0] == 'UPDATED' and pfp3 == ['Abstract']
               and abstract3 == "hello world")
    results['3_existing_paper_abstract_only_filled'] = t3_pass
    print(f"\nTest 3 (existing paper, Abstract-only fill): operation_type={op3} "
          f"provenance_fields={pfp3} (expected ['Abstract']) abstract={abstract3!r} "
          f"-> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: existing paper with nothing new to fill -> SKIPPED, zero
    # PaperFieldProvenance rows.
    # ------------------------------------------------------------------
    t4_title = f"{MARKER} T4 existing paper nothing to fill"
    t4_norm = orcid.normalize_title(t4_title)
    cur.execute('''
        INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "PubYear",
                                      "DOI", "OpenAlexWorkID", "Abstract", "Source", "ScrapedAt", "IsVerified")
        VALUES (%s, %s, %s, 2020, %s, %s, 'already here', 'OpenAlex', NOW(), TRUE) RETURNING "PaperID"
    ''', (tenant_a, t4_title, t4_norm, "10.9999/test-orcid-t4", "Wt4"))
    t4_paper_id = cur.fetchone()[0]
    created_paper_ids.append(t4_paper_id)
    conn.commit()

    user_4 = create_test_user(tenant_a)
    t4_work = fake_work(t4_title, doi="10.9999/test-orcid-t4", openalex_id="Wt4")
    patch(owbai=lambda aid: [t4_work])
    run_orcid_main(["--openalex-id", "Wt4", "--user", str(user_4)])
    unpatch()

    run4_id = latest_run_id(cur, tenant_a, 'OPENALEX')
    if run4_id and run4_id not in created_run_ids:
        created_run_ids.append(run4_id)
    cur.execute('SELECT "OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run4_id, t4_paper_id))
    op4 = cur.fetchone()
    cur.execute('SELECT COUNT(*) FROM "PaperFieldProvenance" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                (run4_id, t4_paper_id))
    pfp4_count = cur.fetchone()[0]
    t4_pass = (op4 is not None and op4[0] == 'SKIPPED' and pfp4_count == 0)
    results['4_existing_paper_nothing_to_fill'] = t4_pass
    print(f"\nTest 4 (existing paper, nothing to fill): operation_type={op4} "
          f"(expected SKIPPED) provenance_row_count={pfp4_count} (expected 0) -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: the SAME work (same doi -> same SourceRecordID) appears
    # TWICE in one fetch -> finishes (60s thread guard, same self-deadlock
    # concern as scholar.py's own Slice 3 fix), exactly one PaperID,
    # exactly one PaperImportRecord for that SourceRecordID.
    # ------------------------------------------------------------------
    user_5 = create_test_user(tenant_a)
    t5_title = f"{MARKER} T5 duplicate-in-run"
    t5_work = fake_work(t5_title, doi="10.9999/test-orcid-t5-dup", openalex_id="Wt5")
    patch(owbai=lambda aid: [t5_work, dict(t5_work)])

    def _run_t5():
        run_orcid_main(["--openalex-id", "Wt5", "--user", str(user_5)])

    t5_thread = threading.Thread(target=_run_t5, daemon=True)
    t5_thread.start()
    t5_thread.join(60)
    t5_hung = t5_thread.is_alive()
    unpatch()

    if t5_hung:
        cur.execute('SELECT pid FROM pg_stat_activity '
                    'WHERE datname = %s AND pid <> pg_backend_pid()', ("litrix_mt_test",))
        for (pid,) in cur.fetchall():
            cur.execute('SELECT pg_terminate_backend(%s)', (pid,))
        conn.commit()

    run5_id = None if t5_hung else latest_run_id(cur, tenant_a, 'OPENALEX')
    if run5_id and run5_id not in created_run_ids:
        created_run_ids.append(run5_id)
    rp5 = None if t5_hung else paper_row(t5_title)
    if rp5:
        created_paper_ids.append(rp5[0])
    run5_status = None
    pir5_count = 0
    if run5_id:
        cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run5_id,))
        run5_status = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" '
                    'WHERE "ImportRunID"=%s AND "SourceRecordID"=%s',
                    (run5_id, "doi:10.9999/test-orcid-t5-dup"))
        pir5_count = cur.fetchone()[0]
    t5_pass = (not t5_hung and run5_status == 'COMPLETED' and rp5 is not None and pir5_count == 1)
    results['5_duplicate_source_record_id_no_hang'] = t5_pass
    print(f"\nTest 5 (duplicate SourceRecordID, no hang): hung={t5_hung} (expected False) "
          f"run_status={run5_status} (expected COMPLETED) paper_created={rp5 is not None} "
          f"pir_count_for_key={pir5_count} (expected 1) -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: a per-work failure AFTER upsert_work's own INSERT succeeds
    # (link_author raises for one specific work) -> SAVEPOINT outer_sp
    # rolls back the WHOLE work (no ResearchPaper row survives for it),
    # one FAILED record, the run continues and the other work is CREATED
    # normally, final status PARTIALLY_COMPLETED.
    # ------------------------------------------------------------------
    user_6 = create_test_user(tenant_a)
    t6_ok_title = f"{MARKER} T6 ok work"
    t6_fail_title = f"{MARKER} T6 fail-after-insert work"
    t6_ok_work = fake_work(t6_ok_title, doi="10.9999/test-orcid-t6-ok", openalex_id="Wt6ok",
                           authors=["Nobody Matching"], author_ids=[None])
    t6_fail_work = fake_work(t6_fail_title, doi="10.9999/test-orcid-t6-fail", openalex_id="Wt6fail",
                             authors=["Trigger Markersix"], author_ids=["A-test6"], affiliation=OURS)
    rename_user(user_6, "Trigger Markersix")

    def link_author_raises_for(marker):
        def _la(cur_, user_id_, paper_id_, criteria_, name_raw_, order_=None):
            if name_raw_ == marker:
                raise RuntimeError(f"Test 6: injected link_author failure for {marker}")
            return original_link_author(cur_, user_id_, paper_id_, criteria_, name_raw_, order_)
        return _la

    patch(owbai=lambda aid: [t6_ok_work, t6_fail_work])
    orcid.link_author = link_author_raises_for("Trigger Markersix")
    run_orcid_main(["--openalex-id", "A-test6", "--user", str(user_6)])
    unpatch()

    run6_id = latest_run_id(cur, tenant_a, 'OPENALEX')
    if run6_id and run6_id not in created_run_ids:
        created_run_ids.append(run6_id)
    rp6_ok = paper_row(t6_ok_title)
    rp6_fail = paper_row(t6_fail_title)
    if rp6_ok:
        created_paper_ids.append(rp6_ok[0])
    cur.execute('SELECT "Status" FROM "ImportRun" WHERE "ImportRunID"=%s', (run6_id,))
    run6_status = cur.fetchone()[0] if run6_id else None
    cur.execute('SELECT "SourceRecordID","OperationType" FROM "PaperImportRecord" WHERE "ImportRunID"=%s',
                (run6_id,))
    pir6_rows = cur.fetchall() if run6_id else []
    fail6 = [r for r in pir6_rows if r[1] == 'FAILED']
    created6 = [r for r in pir6_rows if r[1] == 'CREATED']
    t6_pass = (
        rp6_fail is None  # rolled back by SAVEPOINT outer_sp -- no trace left
        and rp6_ok is not None  # the run continued to the next work normally
        and run6_status == 'PARTIALLY_COMPLETED'
        and len(fail6) == 1 and 'test-orcid-t6-fail' in (fail6[0][0] or '')
        and len(created6) == 1
    )
    results['6_savepoint_rollback_on_post_insert_failure'] = t6_pass
    print(f"\nTest 6 (per-work failure after INSERT): fail_paper_exists={rp6_fail is not None} "
          f"(expected False) ok_paper_exists={rp6_ok is not None} (expected True) "
          f"run_status={run6_status} (expected PARTIALLY_COMPLETED) failed_count={len(fail6)} "
          f"created_count={len(created6)} -> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: NULL-tenant user -> ImportRun FAILED, exit 1, NO API call
    # at all (tenant resolved before any fetch).
    # ------------------------------------------------------------------
    user_7 = create_test_user(None)
    call_count_7 = [0]

    def counting_owbai(aid):
        call_count_7[0] += 1
        return []

    patch(owbai=counting_owbai)
    exit_code_7 = run_orcid_main(["--openalex-id", "A-test7", "--user", str(user_7)])
    unpatch()

    run7_id = latest_run_id(cur, None, 'OPENALEX')
    if run7_id:
        created_run_ids.append(run7_id)
    cur.execute('SELECT "Status","ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run7_id,))
    run7_status, run7_err = cur.fetchone() if run7_id else (None, None)
    t7_pass = (
        exit_code_7 == 1
        and call_count_7[0] == 0
        and run7_id is not None and run7_status == 'FAILED'
        and run7_err is not None and str(user_7) in run7_err
    )
    results['7_null_tenant_user_failed_no_api_call'] = t7_pass
    print(f"\nTest 7 (NULL-tenant user): exit_code={exit_code_7} (expected 1) "
          f"api_calls={call_count_7[0]} (expected 0) run_status={run7_status} (expected FAILED) "
          f"ErrorSummary={run7_err!r} -> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: KeyboardInterrupt mid-run (after mode_sync's own 25-work
    # periodic commit boundary) -> ImportRun FAILED with the REAL
    # aggregate counts already committed (25/25/0), not a forced 0/0.
    # ------------------------------------------------------------------
    user_8 = create_test_user(tenant_a)
    t8_ok_works = [
        fake_work(f"{MARKER} T8 ok work {i}", doi=f"10.9999/test-orcid-t8-{i}", openalex_id=f"Wt8ok{i}")
        for i in range(25)
    ]
    t8_kbi_work = fake_work(f"{MARKER} T8 kbi work", doi="10.9999/test-orcid-t8-kbi", openalex_id="Wt8kbi",
                            authors=["Trigger Kbieight"], author_ids=["A-test8"], affiliation=OURS)
    rename_user(user_8, "Trigger Kbieight")

    def link_author_kbi_for(marker):
        def _la(cur_, user_id_, paper_id_, criteria_, name_raw_, order_=None):
            if name_raw_ == marker:
                raise KeyboardInterrupt(f"Test 8: injected for {marker}")
            return original_link_author(cur_, user_id_, paper_id_, criteria_, name_raw_, order_)
        return _la

    patch(owbai=lambda aid: t8_ok_works + [t8_kbi_work])
    orcid.link_author = link_author_kbi_for("Trigger Kbieight")
    old_argv = sys.argv
    sys.argv = ["orcid.py", "--openalex-id", "A-test8", "--user", str(user_8)]
    kbi_caught = False
    try:
        orcid.main()
    except KeyboardInterrupt:
        kbi_caught = True
    finally:
        sys.argv = old_argv
    unpatch()

    for w in t8_ok_works:
        rp = paper_row(w["title"])
        if rp:
            created_paper_ids.append(rp[0])
    run8_id = latest_run_id(cur, tenant_a, 'OPENALEX')
    if run8_id and run8_id not in created_run_ids:
        created_run_ids.append(run8_id)
    cur.execute('SELECT "Status","ErrorSummary","TotalRecords","SuccessfulRecords","FailedRecords" '
                'FROM "ImportRun" WHERE "ImportRunID"=%s', (run8_id,))
    run8_row = cur.fetchone() if run8_id else (None, None, None, None, None)
    run8_status, run8_err, run8_total, run8_success, run8_failed = run8_row
    t8_pass = (
        kbi_caught and run8_status == 'FAILED'
        and run8_err is not None and 'KeyboardInterrupt' in run8_err
        and run8_total == 25 and run8_success == 25 and run8_failed == 0
    )
    results['8_keyboard_interrupt_real_counts'] = t8_pass
    print(f"\nTest 8 (KeyboardInterrupt mid-run): caught={kbi_caught} run_status={run8_status} "
          f"(expected FAILED) ErrorSummary={run8_err!r} Total/Success/Failed="
          f"{run8_total}/{run8_success}/{run8_failed} (expected 25/25/0) -> {'PASS' if t8_pass else 'FAIL'}")

    # ==================================================================
    # openalex_new_papers.py tests (batch script, Slice 5)
    # ==================================================================
    WORKS_BY_AUTHOR = {}
    CALL_COUNTS_9 = {}

    def mock_onp_openalex_get(path, params=None, retries=3):
        if path.startswith('authors/'):
            aid = path.split('/', 1)[1]
            CALL_COUNTS_9[aid] = CALL_COUNTS_9.get(aid, 0) + 1
            return {'works_count': len(WORKS_BY_AUTHOR.get(aid, []))}
        return None

    def mock_onp_works_with_status(author_id):
        return (WORKS_BY_AUTHOR.get(author_id, []), openalex_new_papers.PAGINATION_COMPLETE)

    original_onp_get = openalex_new_papers.openalex_get
    original_onp_status = openalex_new_papers.openalex_works_with_status

    def patch_onp():
        openalex_new_papers.openalex_get = mock_onp_openalex_get
        openalex_new_papers.openalex_works_with_status = mock_onp_works_with_status

    def unpatch_onp():
        openalex_new_papers.openalex_get = original_onp_get
        openalex_new_papers.openalex_works_with_status = original_onp_status

    # ------------------------------------------------------------------
    # Test 9: --dry-run -> zero writes, zero ImportRun rows.
    # ------------------------------------------------------------------
    user_9 = create_openalex_researcher(tenant_a, "Wt9researcher")
    WORKS_BY_AUTHOR["Wt9researcher"] = [fake_work(f"{MARKER} T9 dry-run candidate",
                                                   doi="10.9999/test-orcid-t9", openalex_id="Wt9work")]
    patch_onp()
    before_9 = snapshot_counts(conn)
    run_onp_main(["--dry-run"])
    after_9 = snapshot_counts(conn)
    unpatch_onp()

    t9_pass = (before_9 == after_9 and after_9['ImportRun'] == before_9['ImportRun'])
    results['9_dry_run_writes_nothing'] = t9_pass
    print(f"\nTest 9 (openalex_new_papers --dry-run): counts_identical={before_9 == after_9} "
          f"ImportRun_before={before_9['ImportRun']} ImportRun_after={after_9['ImportRun']} "
          f"-> {'PASS' if t9_pass else 'FAIL'}")
    if not t9_pass:
        for t in TABLES:
            if before_9[t] != after_9[t]:
                print(f"  MISMATCH: {t} before={before_9[t]} after={after_9[t]}")
    neutralize_researchers([user_9])

    # ------------------------------------------------------------------
    # Test 10: batch (no --user), 2 researchers from 2 tenants -> each
    # new paper's ResearchPaper.TenantID / PaperImportRecord.TenantID is
    # that researcher's OWN tenant. ImportRun.TenantID IS NULL (batch).
    # ------------------------------------------------------------------
    user_10a = create_openalex_researcher(tenant_a, "Wt10a")
    user_10b = create_openalex_researcher(tenant_b, "Wt10b")
    t10a_title = f"{MARKER} T10 paper from tenant_a"
    t10b_title = f"{MARKER} T10 paper from tenant_b"
    WORKS_BY_AUTHOR["Wt10a"] = [fake_work(t10a_title, doi="10.9999/test-orcid-t10a", openalex_id="Wt10awork")]
    WORKS_BY_AUTHOR["Wt10b"] = [fake_work(t10b_title, doi="10.9999/test-orcid-t10b", openalex_id="Wt10bwork")]
    patch_onp()
    run_onp_main(["--apply"])
    unpatch_onp()

    run10_id = latest_run_id(cur, None, 'OPENALEX')
    if run10_id:
        created_run_ids.append(run10_id)
    rp10a = paper_row(t10a_title)
    rp10b = paper_row(t10b_title)
    for rp in (rp10a, rp10b):
        if rp:
            created_paper_ids.append(rp[0])
    cur.execute('SELECT "TenantID" FROM "ImportRun" WHERE "ImportRunID"=%s', (run10_id,))
    run10_tenant = cur.fetchone()[0] if run10_id else "MISSING"
    pir10a_tenant = pir10b_tenant = None
    if rp10a:
        cur.execute('SELECT "TenantID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                    (run10_id, rp10a[0]))
        row = cur.fetchone()
        pir10a_tenant = row[0] if row else None
    if rp10b:
        cur.execute('SELECT "TenantID" FROM "PaperImportRecord" WHERE "ImportRunID"=%s AND "PaperID"=%s',
                    (run10_id, rp10b[0]))
        row = cur.fetchone()
        pir10b_tenant = row[0] if row else None
    t10_pass = (
        rp10a is not None and rp10a[1] == tenant_a
        and rp10b is not None and rp10b[1] == tenant_b
        and pir10a_tenant == tenant_a and pir10b_tenant == tenant_b
        and run10_tenant is None
    )
    results['10_batch_two_tenants'] = t10_pass
    print(f"\nTest 10 (batch, 2 tenants): rp_a_tenant={rp10a[1] if rp10a else None} (expected {tenant_a}) "
          f"rp_b_tenant={rp10b[1] if rp10b else None} (expected {tenant_b}) "
          f"pir_a_tenant={pir10a_tenant} pir_b_tenant={pir10b_tenant} run_tenant={run10_tenant} "
          f"(expected None) -> {'PASS' if t10_pass else 'FAIL'}")
    neutralize_researchers([user_10a, user_10b])

    # ------------------------------------------------------------------
    # Test 11: batch with ONE NULL-tenant researcher -> skipped (no
    # OpenAlex call for them), the other researcher processed normally,
    # final status PARTIALLY_COMPLETED, ErrorSummary mentions the UID.
    # ------------------------------------------------------------------
    user_11_null = create_openalex_researcher(None, "Wt11null")
    user_11_ok = create_openalex_researcher(tenant_a, "Wt11ok")
    t11_ok_title = f"{MARKER} T11 ok-tenant paper"
    WORKS_BY_AUTHOR["Wt11null"] = [fake_work(f"{MARKER} T11 should-never-be-fetched",
                                              doi="10.9999/test-orcid-t11-null", openalex_id="Wt11nullwork")]
    WORKS_BY_AUTHOR["Wt11ok"] = [fake_work(t11_ok_title, doi="10.9999/test-orcid-t11-ok",
                                           openalex_id="Wt11okwork")]
    patch_onp()
    run_onp_main(["--apply"])
    unpatch_onp()

    run11_id = latest_run_id(cur, None, 'OPENALEX')
    if run11_id and run11_id not in created_run_ids:
        created_run_ids.append(run11_id)
    cur.execute('SELECT "Status","ErrorSummary" FROM "ImportRun" WHERE "ImportRunID"=%s', (run11_id,))
    run11_status, run11_err = cur.fetchone() if run11_id else (None, None)
    rp11_ok = paper_row(t11_ok_title)
    if rp11_ok:
        created_paper_ids.append(rp11_ok[0])
    calls_for_null_11 = CALL_COUNTS_9.get("Wt11null", 0)
    t11_pass = (
        calls_for_null_11 == 0
        and rp11_ok is not None
        and run11_status == 'PARTIALLY_COMPLETED'
        and run11_err is not None and f"UID {user_11_null}" in run11_err
    )
    results['11_batch_null_tenant_researcher_skipped'] = t11_pass
    print(f"\nTest 11 (batch, NULL-tenant researcher skipped): api_calls_for_them={calls_for_null_11} "
          f"(expected 0) other_researcher_processed={rp11_ok is not None} run_status={run11_status} "
          f"(expected PARTIALLY_COMPLETED) error_mentions_uid={f'UID {user_11_null}' in (run11_err or '')} "
          f"-> {'PASS' if t11_pass else 'FAIL'}")

    # Phase 3.2, Slice 5 fix: confirm the redirect actually worked (report
    # JSON landed in the temp dir, not backend/reports/), then restore the
    # real REPORTS_DIR and discard the temp dir entirely.
    tmp_report_files = list(tmp_reports_dir.glob("openalex_new_papers_*.json"))
    print(f"\n[reports-dir redirect] {len(tmp_report_files)} report file(s) written to temp dir "
          f"{tmp_reports_dir} (expected 2 -- one '_dryrun.json' from test 9, one '_apply.json' "
          f"from tests 10+11, which share the same same-day filename and overwrite each other -- "
          f"pre-existing behavior, not introduced by this fix), none to the real backend/reports/.")
    openalex_new_papers.REPORTS_DIR = original_reports_dir
    shutil.rmtree(tmp_reports_dir, ignore_errors=True)

    # ==================================================================
    # Hybrid tests (decided alongside the Slice 5 verification report):
    # the two callers OUTSIDE this slice's file scope -- scopus.py's
    # mode_sync call and tools/sync_all_researchers.py's direct
    # upsert_work call -- are not edited, but must still get the
    # TenantID fix "for free" via upsert_work()'s own internal
    # resolution, with NO provenance writes (no import_run_id given).
    # ==================================================================

    # ------------------------------------------------------------------
    # Test 12: scopus-style mode_sync call (no tenant_id/import_run_id
    # kwargs at all, exactly scopus.py's own call shape) -> ResearchPaper
    # TenantID resolved correctly, ZERO PaperImportRecord rows written.
    # ------------------------------------------------------------------
    user_12 = create_test_user(tenant_a)
    t12_title = f"{MARKER} T12 scopus-style mode_sync"
    t12_work = fake_work(t12_title, doi="10.9999/test-orcid-t12", openalex_id="Wt12")
    orcid.mode_sync([t12_work], user_12, "scopus_lookup", openalex_author_id="Wt12")

    rp12 = paper_row(t12_title)
    if rp12:
        created_paper_ids.append(rp12[0])
    pir12_count = 0
    if rp12:
        cur.execute('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "PaperID"=%s', (rp12[0],))
        pir12_count = cur.fetchone()[0]
    t12_pass = (rp12 is not None and rp12[1] == tenant_a and pir12_count == 0)
    results['12_hybrid_scopus_style_mode_sync'] = t12_pass
    print(f"\nTest 12 (scopus-style mode_sync, no provenance args): paper_tenant={rp12[1] if rp12 else None} "
          f"(expected {tenant_a}) PaperImportRecord_rows={pir12_count} (expected 0) "
          f"-> {'PASS' if t12_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 13: direct upsert_work(cur, w, user_id) call with NO keyword
    # args at all -- exactly tools/sync_all_researchers.py's own call
    # shape -- -> ResearchPaper.TenantID resolved correctly.
    # ------------------------------------------------------------------
    user_13 = create_test_user(tenant_b)
    t13_title = f"{MARKER} T13 direct upsert_work call"
    t13_work = fake_work(t13_title, doi="10.9999/test-orcid-t13", openalex_id="Wt13")
    paper_id_13, was_new_13 = orcid.upsert_work(cur, t13_work, user_13)
    conn.commit()

    cur.execute('SELECT "TenantID" FROM "ResearchPaper" WHERE "PaperID"=%s', (paper_id_13,))
    tenant13 = cur.fetchone()[0] if paper_id_13 else None
    if paper_id_13:
        created_paper_ids.append(paper_id_13)
    t13_pass = (paper_id_13 is not None and was_new_13 is True and tenant13 == tenant_b)
    results['13_hybrid_direct_upsert_work_call'] = t13_pass
    print(f"\nTest 13 (direct upsert_work call, sync_all_researchers style): paper_id={paper_id_13} "
          f"was_new={was_new_13} tenant={tenant13} (expected {tenant_b}) -> {'PASS' if t13_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 14 (Phase 3.6, Slice 3): --run-token is stored verbatim in this
    # run's own ImportRun.ConfigurationSnapshot -- the mechanism accounts/
    # sync_views.py's post-scrape verification step looks this ImportRun
    # up by, instead of "the most recent ImportRun for this user".
    # ------------------------------------------------------------------
    user_14 = create_test_user(tenant_a)
    t14_title = f"{MARKER} T14 run-token propagation"
    t14_work = fake_work(t14_title, doi="10.9999/test-orcid-t14", openalex_id="Wt14")
    patch(owbai=lambda aid: [t14_work])
    run_orcid_main(["--openalex-id", "Wt14", "--user", str(user_14), "--run-token", "tok-t14-abc"])
    unpatch()

    run_id_14 = latest_run_id(cur, tenant_a, 'OPENALEX')
    if run_id_14:
        created_run_ids.append(run_id_14)
    cur.execute('SELECT "ConfigurationSnapshot"->>\'run_token\' FROM "ImportRun" WHERE "ImportRunID" = %s',
                (run_id_14,))
    stored_run_token_14 = cur.fetchone()[0] if run_id_14 else None
    rp14 = paper_row(t14_title)
    if rp14:
        created_paper_ids.append(rp14[0])
    t14_pass = stored_run_token_14 == "tok-t14-abc"
    results['14_run_token_stored_in_configuration_snapshot'] = t14_pass
    print(f"\nTest 14 (--run-token stored in ConfigurationSnapshot): stored={stored_run_token_14!r} "
          f"(expected 'tok-t14-abc') -> {'PASS' if t14_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 15 (2026-12-09 preprint policy decision): a brand-new work
    # whose DOI belongs to a known preprint server (here, arXiv) is
    # auto-excluded ON INSERT via direct upsert_work() -- same call shape
    # as Test 13 -- ExcludedReason='preprint'/ExcludedAt set, still
    # written (never skipped like the non-paper filter's cases).
    # ------------------------------------------------------------------
    user_15 = create_test_user(tenant_a)
    t15_title = f"{MARKER} T15 preprint auto-exclude"
    t15_doi = "10.48550/arXiv.2101.00001"
    t15_work = fake_work(t15_title, doi=t15_doi, openalex_id="Wt15")
    paper_id_15, was_new_15 = orcid.upsert_work(cur, t15_work, user_15)
    conn.commit()

    cur.execute('SELECT "DOI","ExcludedReason","ExcludedAt" FROM "ResearchPaper" WHERE "PaperID"=%s',
                (paper_id_15,))
    rp15 = cur.fetchone() if paper_id_15 else None
    if paper_id_15:
        created_paper_ids.append(paper_id_15)
    t15_pass = (
        paper_id_15 is not None and was_new_15 is True
        and rp15 is not None and rp15[1] == 'preprint' and rp15[2] is not None
    )
    results['15_preprint_doi_auto_excluded_on_insert'] = t15_pass
    print(f"\nTest 15 (preprint DOI auto-excluded on insert via upsert_work): "
          f"doi={rp15[1] if rp15 else None} excludedReason={rp15[1] if rp15 else None} "
          f"(expected 'preprint') excludedAt={rp15[2] if rp15 else None} (expected set) "
          f"-> {'PASS' if t15_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 16: negative control -- a normal (non-preprint) DOI on a new
    # work must NOT be auto-excluded.
    # ------------------------------------------------------------------
    user_16 = create_test_user(tenant_a)
    t16_title = f"{MARKER} T16 non-preprint doi not excluded"
    t16_work = fake_work(t16_title, doi="10.1109/ACCESS.2023.1234567", openalex_id="Wt16")
    paper_id_16, was_new_16 = orcid.upsert_work(cur, t16_work, user_16)
    conn.commit()

    cur.execute('SELECT "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID"=%s', (paper_id_16,))
    rp16 = cur.fetchone() if paper_id_16 else None
    if paper_id_16:
        created_paper_ids.append(paper_id_16)
    t16_pass = paper_id_16 is not None and was_new_16 is True and rp16 is not None and rp16[0] is None
    results['16_non_preprint_doi_not_excluded'] = t16_pass
    print(f"\nTest 16 (non-preprint DOI, negative control): "
          f"excludedReason={rp16[0] if rp16 else None} (expected None) -> {'PASS' if t16_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 17 (2026-12-09 re-audit fix, PaperID 4742's real shape): a
    # preprint-prefixed DOI (arXiv) on a work whose venue names a REAL
    # journal must NOT be auto-excluded.
    # ------------------------------------------------------------------
    user_17 = create_test_user(tenant_a)
    t17_title = f"{MARKER} T17 preprint doi real venue not excluded"
    t17_work = fake_work(t17_title, doi="10.48550/arXiv.2001.00001", openalex_id="Wt17",
                          journal_name="Computers, Materials & Continua")
    paper_id_17, was_new_17 = orcid.upsert_work(cur, t17_work, user_17)
    conn.commit()

    cur.execute('SELECT "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID"=%s', (paper_id_17,))
    rp17 = cur.fetchone() if paper_id_17 else None
    if paper_id_17:
        created_paper_ids.append(paper_id_17)
    t17_pass = paper_id_17 is not None and was_new_17 is True and rp17 is not None and rp17[0] is None
    results['17_preprint_doi_real_journal_venue_not_excluded'] = t17_pass
    print(f"\nTest 17 (preprint DOI, real journal venue -- PaperID 4742 shape): "
          f"excludedReason={rp17[0] if rp17 else None} (expected None) -> {'PASS' if t17_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 18: Zenodo (10.5281) is review-only -- never auto-excluded even
    # with an empty venue.
    # ------------------------------------------------------------------
    user_18 = create_test_user(tenant_a)
    t18_title = f"{MARKER} T18 zenodo doi never auto-excluded"
    t18_work = fake_work(t18_title, doi="10.5281/zenodo.1234567", openalex_id="Wt18", journal_name=None)
    paper_id_18, was_new_18 = orcid.upsert_work(cur, t18_work, user_18)
    conn.commit()

    cur.execute('SELECT "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID"=%s', (paper_id_18,))
    rp18 = cur.fetchone() if paper_id_18 else None
    if paper_id_18:
        created_paper_ids.append(paper_id_18)
    t18_pass = paper_id_18 is not None and was_new_18 is True and rp18 is not None and rp18[0] is None
    results['18_zenodo_doi_never_auto_excluded'] = t18_pass
    print(f"\nTest 18 (Zenodo DOI, review-only): "
          f"excludedReason={rp18[0] if rp18 else None} (expected None) -> {'PASS' if t18_pass else 'FAIL'}")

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
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Authors" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_run_ids)} import runs, "
          f"{len(created_user_ids)} users.")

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
        cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', (leftover_users,))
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
    print(f"\nVERDICT: {'SLICE 5 PASSED' if all_pass else 'SLICE 5 FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
