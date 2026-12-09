# 2026-12-08 -- real-DB tests for apply_wrong_doi_fix.py's apply_fix()/
# revert_fix(), exercised against actual "ResearchPaper"/"WrongDoiAudit"
# rows -- every DB write is real, nothing mocked (there is no external
# network call in this script to mock).
#
# How to run this file:
#   cd backend
#   python test_apply_wrong_doi_fix.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Requires
# migrations/20261208_wrong_doi_audit.sql already applied to that DB.
import csv
import json
import os
import sys
import tempfile

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_wrong_doi_fix import apply_fix, revert_fix  # noqa: E402

TABLES = ["ResearchPaper", "WrongDoiAudit"]
MARKER_DOI_PREFIX = "10.9999/test-wrongdoi-"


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


CSV_FIELDS = ['PaperID', 'Title', 'DOI', 'PubYear', 'Source', 'DoiResolvedBy',
              'AffiliationVerified', 'Verdict', 'OpenAlexYear',
              'TitleJaccardBelowMin', 'StructuralFingerprint']


def write_csv(rows):
    f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                     encoding='utf-8', newline='')
    writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    f.close()
    return f.name


def csv_row(paper_id, doi, verdict):
    return {'PaperID': paper_id, 'Title': 'x', 'DOI': doi, 'PubYear': 2020,
            'Source': 'Scholar', 'DoiResolvedBy': None, 'AffiliationVerified': True,
            'Verdict': verdict, 'OpenAlexYear': 2021, 'TitleJaccardBelowMin': False,
            'StructuralFingerprint': False}


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


def main():
    conn = raw_conn()
    cur = conn.cursor()
    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 1')
    row = cur.fetchone()
    if row is None:
        print("FAIL: need >=1 Tenant row")
        sys.exit(1)
    tenant_id = row[0]

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_paper_ids = []

    def create_paper(doi, affiliation_verified=True, verification_source=None):
        cur.execute(
            'INSERT INTO "ResearchPaper" ("TenantID", "Title", "PubYear", "DOI", "Source", '
            '"AffiliationVerified", "VerificationSource", "DoiResolvedBy", "DoiResolvedAt") '
            "VALUES (%s, %s, 2020, %s, 'Scholar', %s, %s, 'crossref-title', now()) "
            'RETURNING "PaperID"',
            (tenant_id, f'[TEST-WRONGDOI] {doi}', doi, affiliation_verified, verification_source),
        )
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        conn.commit()
        return pid

    def paper_state(paper_id):
        cur.execute(
            'SELECT "DOI", "AffiliationVerified", "VerificationSource", "DoiResolvedBy", '
            '"DoiResolvedAt" FROM "ResearchPaper" WHERE "PaperID" = %s',
            (paper_id,),
        )
        return cur.fetchone()

    def wrongdoiaudit_for(paper_id):
        cur.execute(
            'SELECT "WrongDoiAuditID", "WrongDoi", "Verdict", "RevertedAt" '
            'FROM "WrongDoiAudit" WHERE "PaperID" = %s',
            (paper_id,),
        )
        return cur.fetchall()

    results = {}

    # --- T1: Verdict=BOTH, DOI matches, no manual-review -> applied ---
    doi1 = MARKER_DOI_PREFIX + 't1'
    p1 = create_paper(doi1, affiliation_verified=True, verification_source=None)
    csv1 = write_csv([csv_row(p1, doi1, 'BOTH')])
    with devnull_log() as log:
        counts1 = apply_fix(conn, csv1, True, log)
    state1 = paper_state(p1)
    audit1 = wrongdoiaudit_for(p1)
    results['t1_applied'] = (
        counts1['applied'] == 1
        and state1 == (None, None, None, None, None)
        and len(audit1) == 1 and audit1[0][1] == doi1 and audit1[0][2] == 'BOTH'
        and audit1[0][3] is None
    )

    # --- T2: Verdict=NO_AUTHOR_OVERLAP -> skipped_not_both, untouched ---
    doi2 = MARKER_DOI_PREFIX + 't2'
    p2 = create_paper(doi2, affiliation_verified=False, verification_source=None)
    csv2 = write_csv([csv_row(p2, doi2, 'NO_AUTHOR_OVERLAP')])
    with devnull_log() as log:
        counts2 = apply_fix(conn, csv2, True, log)
    state2 = paper_state(p2)
    results['t2_not_both_untouched'] = (
        counts2['applied'] == 0 and counts2['skipped_not_both'] == 1
        and state2[0] == doi2 and state2[1] is False
    )

    # --- T3: Verdict=BOTH but CSV DOI no longer matches current DB DOI ---
    doi3_original = MARKER_DOI_PREFIX + 't3-original'
    doi3_changed = MARKER_DOI_PREFIX + 't3-changed'
    p3 = create_paper(doi3_changed, affiliation_verified=True, verification_source=None)
    csv3 = write_csv([csv_row(p3, doi3_original, 'BOTH')])
    with devnull_log() as log:
        counts3 = apply_fix(conn, csv3, True, log)
    state3 = paper_state(p3)
    results['t3_doi_changed_skipped'] = (
        counts3['applied'] == 0 and counts3['skipped_doi_changed'] == 1
        and state3[0] == doi3_changed
    )

    # --- T4: Verdict=BOTH but VerificationSource='manual-review' -> protected ---
    doi4 = MARKER_DOI_PREFIX + 't4'
    p4 = create_paper(doi4, affiliation_verified=True, verification_source='manual-review')
    csv4 = write_csv([csv_row(p4, doi4, 'BOTH')])
    with devnull_log() as log:
        counts4 = apply_fix(conn, csv4, True, log)
    state4 = paper_state(p4)
    results['t4_manual_review_protected'] = (
        counts4['applied'] == 0 and counts4['skipped_manual_review'] == 1
        and state4[0] == doi4 and state4[2] == 'manual-review'
    )

    # --- T5: dry run writes nothing ---
    doi5 = MARKER_DOI_PREFIX + 't5'
    p5 = create_paper(doi5, affiliation_verified=True, verification_source=None)
    csv5 = write_csv([csv_row(p5, doi5, 'BOTH')])
    with devnull_log() as log:
        counts5 = apply_fix(conn, csv5, False, log)
    state5 = paper_state(p5)
    results['t5_dry_run_no_writes'] = (
        counts5['would_apply'] == 1 and counts5['applied'] == 0
        and state5[0] == doi5 and len(wrongdoiaudit_for(p5)) == 0
    )

    # --- T6: revert restores T1's paper (DOI currently NULL) ---
    with devnull_log() as log:
        counts6 = revert_fix(conn, True, [p1], log)
    state1_after_revert = paper_state(p1)
    audit1_after = wrongdoiaudit_for(p1)
    results['t6_revert_restores'] = (
        counts6['reverted'] == 1
        and state1_after_revert[0] == doi1
        and state1_after_revert[1] is True and state1_after_revert[2] is None
        and audit1_after[0][3] is not None  # RevertedAt now set
    )

    # --- T7: revert skips a paper whose DOI was reassigned since the fix ---
    doi7 = MARKER_DOI_PREFIX + 't7'
    doi7_new = MARKER_DOI_PREFIX + 't7-reassigned'
    p7 = create_paper(doi7, affiliation_verified=True, verification_source=None)
    csv7 = write_csv([csv_row(p7, doi7, 'BOTH')])
    with devnull_log() as log:
        apply_fix(conn, csv7, True, log)
    # Simulate the verifier re-resolving a brand-new DOI after the fix.
    cur.execute('UPDATE "ResearchPaper" SET "DOI" = %s WHERE "PaperID" = %s', (doi7_new, p7))
    conn.commit()
    with devnull_log() as log:
        counts7 = revert_fix(conn, True, [p7], log)
    state7 = paper_state(p7)
    results['t7_revert_skips_reassigned_doi'] = (
        counts7['reverted'] == 0 and counts7['skipped_doi_reassigned'] == 1
        and state7[0] == doi7_new
    )

    # --- T8 (2026-12-09): Verdict=MANUAL_WRONG_DOI, DOI matches, no
    # manual-review -> applied, same as BOTH. ---
    doi8 = MARKER_DOI_PREFIX + 't8-manual'
    p8 = create_paper(doi8, affiliation_verified=True, verification_source=None)
    csv8 = write_csv([csv_row(p8, doi8, 'MANUAL_WRONG_DOI')])
    with devnull_log() as log:
        counts8 = apply_fix(conn, csv8, True, log)
    state8 = paper_state(p8)
    audit8 = wrongdoiaudit_for(p8)
    results['t8_manual_wrong_doi_applied'] = (
        counts8['applied'] == 1
        and state8 == (None, None, None, None, None)
        and len(audit8) == 1 and audit8[0][1] == doi8 and audit8[0][2] == 'MANUAL_WRONG_DOI'
    )

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only.
    cur.execute('DELETE FROM "WrongDoiAudit" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    conn.commit()
    for path in [csv1, csv2, csv3, csv4, csv5, csv7, csv8]:
        try:
            os.remove(path)
        except OSError:
            pass

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER (should equal BEFORE) ===")
    counts_match = True
    for t in TABLES:
        ok = after[t] == before[t]
        counts_match = counts_match and ok
        print(f"  {t}: {after[t]} ({'OK' if ok else 'MISMATCH vs ' + str(before[t])})")

    cur.close()
    conn.close()

    verdict = all_pass and counts_match
    print(f"\nVERDICT: {'APPLY_WRONG_DOI_FIX TESTS PASSED' if verdict else 'FAILED'}")
    sys.exit(0 if verdict else 1)


if __name__ == '__main__':
    main()
