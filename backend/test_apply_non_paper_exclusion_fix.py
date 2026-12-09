# 2026-12-09 -- real-DB tests for apply_non_paper_exclusion_fix.py's
# apply_fix()/revert_fix(), exercised against actual "ResearchPaper"
# rows. Requires migrations/20261209_researchpaper_excluded.sql already
# applied to litrix_mt_test.
#
# How to run this file:
#   cd backend
#   python test_apply_non_paper_exclusion_fix.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env.
import csv
import os
import sys
import tempfile

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_non_paper_exclusion_fix import apply_fix, revert_fix  # noqa: E402

TABLES = ["ResearchPaper"]
MARKER_PREFIX = "[TEST-NONPAPER] "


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


def write_csv(rows):
    f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                     encoding='utf-8', newline='')
    writer = csv.DictWriter(f, fieldnames=['PaperID', 'ExcludedReason'])
    writer.writeheader()
    writer.writerows(rows)
    f.close()
    return f.name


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

    def create_paper(title_suffix, affiliation_verified=None):
        title = MARKER_PREFIX + title_suffix
        cur.execute(
            'INSERT INTO "ResearchPaper" ("TenantID", "Title", "PubYear", "Source", '
            '"AffiliationVerified") VALUES (%s, %s, 2020, \'Scholar\', %s) RETURNING "PaperID"',
            (tenant_id, title, affiliation_verified),
        )
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        conn.commit()
        return pid

    def paper_state(paper_id):
        cur.execute(
            'SELECT "ExcludedReason", "ExcludedAt" FROM "ResearchPaper" WHERE "PaperID" = %s',
            (paper_id,),
        )
        return cur.fetchone()

    results = {}

    # --- T1: fresh row, no prior ExcludedReason -> excluded ---
    p1 = create_paper('t1 workshop chairs')
    csv1 = write_csv([{'PaperID': p1, 'ExcludedReason': 'committee_or_editorial'}])
    with devnull_log() as log:
        counts1 = apply_fix(conn, csv1, True, log)
    state1 = paper_state(p1)
    results['t1_excluded'] = (
        counts1['excluded'] == 1
        and state1[0] == 'committee_or_editorial' and state1[1] is not None
    )

    # --- T2: AffiliationVerified = TRUE is NOT skipped (deliberate, per the review) ---
    p2 = create_paper('t2 verified true erratum', affiliation_verified=True)
    csv2 = write_csv([{'PaperID': p2, 'ExcludedReason': 'erratum'}])
    with devnull_log() as log:
        counts2 = apply_fix(conn, csv2, True, log)
    state2 = paper_state(p2)
    results['t2_verified_true_still_excluded'] = (
        counts2['excluded'] == 1 and state2[0] == 'erratum'
    )

    # --- T3: already-excluded row is skipped, not re-stamped ---
    csv3 = write_csv([{'PaperID': p1, 'ExcludedReason': 'garbled_record'}])
    with devnull_log() as log:
        counts3 = apply_fix(conn, csv3, True, log)
    state3 = paper_state(p1)
    results['t3_already_excluded_not_restamped'] = (
        counts3['excluded'] == 0 and counts3['skipped_already_excluded'] == 1
        and state3[0] == 'committee_or_editorial'  # unchanged, not overwritten to garbled_record
    )

    # --- T4: nonexistent PaperID -> skipped_not_found ---
    csv4 = write_csv([{'PaperID': 999999999, 'ExcludedReason': 'erratum'}])
    with devnull_log() as log:
        counts4 = apply_fix(conn, csv4, True, log)
    results['t4_not_found'] = (counts4['excluded'] == 0 and counts4['skipped_not_found'] == 1)

    # --- T5: dry run writes nothing ---
    p5 = create_paper('t5 dry run')
    csv5 = write_csv([{'PaperID': p5, 'ExcludedReason': 'proceedings_volume'}])
    with devnull_log() as log:
        counts5 = apply_fix(conn, csv5, False, log)
    state5 = paper_state(p5)
    results['t5_dry_run_no_writes'] = (
        counts5['would_exclude'] == 1 and counts5['excluded'] == 0 and state5[0] is None
    )

    # --- T6: revert restores T1's and T2's rows to NULL ---
    with devnull_log() as log:
        counts6 = revert_fix(conn, True, [p1, p2], log)
    state1_after = paper_state(p1)
    state2_after = paper_state(p2)
    results['t6_revert_restores'] = (
        counts6['reverted'] == 2
        and state1_after == (None, None) and state2_after == (None, None)
    )

    # --- T7: revert dry run writes nothing ---
    csv_tmp = write_csv([{'PaperID': p5, 'ExcludedReason': 'proceedings_volume'}])
    with devnull_log() as log:
        apply_fix(conn, csv_tmp, True, log)
    with devnull_log() as log:
        counts7 = revert_fix(conn, False, [p5], log)
    state5_after = paper_state(p5)
    results['t7_revert_dry_run_no_writes'] = (
        counts7['would_revert'] == 1 and counts7['reverted'] == 0
        and state5_after[0] == 'proceedings_volume'
    )

    # --- T8 (2026-12-09): 'preprint' works exactly like any other free-text
    # ExcludedReason -- no allowlist exists for this column. ---
    p8 = create_paper('t8 preprint research square')
    csv8 = write_csv([{'PaperID': p8, 'ExcludedReason': 'preprint'}])
    with devnull_log() as log:
        counts8 = apply_fix(conn, csv8, True, log)
    state8 = paper_state(p8)
    results['t8_preprint_reason_excluded'] = (
        counts8['excluded'] == 1 and state8[0] == 'preprint' and state8[1] is not None
    )

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Cleanup -- marker rows only.
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    conn.commit()
    for path in [csv1, csv2, csv3, csv4, csv5, csv_tmp, csv8]:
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
    print(f"\nVERDICT: {'APPLY_NON_PAPER_EXCLUSION_FIX TESTS PASSED' if verdict else 'FAILED'}")
    sys.exit(0 if verdict else 1)


if __name__ == '__main__':
    main()
