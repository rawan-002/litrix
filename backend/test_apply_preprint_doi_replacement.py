# 2026-12-10 -- real-DB tests for apply_preprint_doi_replacement.py's
# apply_fix()/revert_fix(), exercised against actual "ResearchPaper"/
# "WrongDoiAudit" rows. The only network call this script makes
# (fetch_crossref_fallback, re-checking the proposed DOI's identity at
# apply time) is monkeypatched here -- no real Crossref traffic.
#
# How to run this file:
#   cd backend
#   python test_apply_preprint_doi_replacement.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Requires
# migrations/20261208_wrong_doi_audit.sql already applied to that DB.
import csv
import os
import sys
import tempfile

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apply_preprint_doi_replacement as m  # noqa: E402
from apply_preprint_doi_replacement import apply_fix, revert_fix  # noqa: E402

TABLES = ["ResearchPaper", "Authors", "WrongDoiAudit"]
MARKER_DOI_PREFIX = "10.9999/test-preprintrepl-"
MARKER_TITLE = "[TEST-PREPRINTREPL]"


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


CSV_FIELDS = ['PaperID', 'CurrentDOI', 'CurrentScrapedVenue', 'ProposedDOI',
              'ProposedVenue', 'ProposedYear', 'TitleJaccard', 'Note']


def write_csv(rows):
    f = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                     encoding='utf-8', newline='')
    writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    f.close()
    return f.name


def csv_row(paper_id, current_doi, proposed_doi, venue='arXiv', proposed_venue='Real Journal',
            proposed_year=2020, note=''):
    return {'PaperID': paper_id, 'CurrentDOI': current_doi, 'CurrentScrapedVenue': venue,
            'ProposedDOI': proposed_doi, 'ProposedVenue': proposed_venue,
            'ProposedYear': proposed_year, 'TitleJaccard': 1.0 if proposed_doi else '',
            'Note': note}


def devnull_log():
    return open(os.devnull, 'w', encoding='utf-8')


def patch_crossref(result):
    """result: None, or (year, title, names) -- same shape
    fetch_crossref_fallback() returns."""
    m.fetch_crossref_fallback = lambda doi: result


def main():
    conn = raw_conn()
    cur = conn.cursor()
    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 1')
    row = cur.fetchone()
    if row is None:
        print("FAIL: need >=1 Tenant row")
        sys.exit(1)
    tenant_id = row[0]

    real_fetch_crossref_fallback = m.fetch_crossref_fallback

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t, n in before.items():
        print(f"  {t}: {n}")

    created_paper_ids = []

    def create_paper(doi, title, pub_year=2020, author_raw='John Smith'):
        cur.execute(
            'INSERT INTO "ResearchPaper" ("TenantID", "Title", "PubYear", "DOI", "Source", '
            '"AffiliationVerified") VALUES (%s, %s, %s, %s, \'Scholar\', TRUE) '
            'RETURNING "PaperID"',
            (tenant_id, f'{MARKER_TITLE} {title}', pub_year, doi),
        )
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        if author_raw:
            cur.execute(
                'INSERT INTO "Authors" ("PaperID", "AuthorNameRaw", "Is_Verified") '
                "VALUES (%s, %s, TRUE)",
                (pid, author_raw),
            )
        conn.commit()
        return pid

    def paper_state(paper_id):
        cur.execute(
            'SELECT "DOI", "DoiResolvedBy", "DoiResolvedAt", "AffiliationVerified" '
            'FROM "ResearchPaper" WHERE "PaperID" = %s',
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
    csv_paths = []

    # --- T1: happy path -- identity re-check passes, proposed DOI real,
    # not already owned -> replaced, WrongDoiAudit logged.
    doi1 = MARKER_DOI_PREFIX + 't1-preprint'
    new_doi1 = MARKER_DOI_PREFIX + 't1-real'
    p1 = create_paper(doi1, 'blockchain healthcare study')
    csv1 = write_csv([csv_row(p1, doi1, new_doi1)])
    csv_paths.append(csv1)
    patch_crossref((2020, f'{MARKER_TITLE} blockchain healthcare study', ['John Smith']))
    with devnull_log() as log:
        counts1 = apply_fix(conn, csv1, True, log)
    state1 = paper_state(p1)
    audit1 = wrongdoiaudit_for(p1)
    results['t1_replaced'] = (
        counts1['replaced'] == 1
        and state1[0] == new_doi1 and state1[1] == m.DOI_RESOLVED_BY and state1[2] is not None
        and state1[3] is True  # AffiliationVerified untouched
        and len(audit1) == 1 and audit1[0][1] == doi1 and audit1[0][2] == m.VERDICT
        and audit1[0][3] is None
    )

    # --- T2: NO_CONFIDENT_MATCH row (empty ProposedDOI) -> skipped, untouched ---
    doi2 = MARKER_DOI_PREFIX + 't2-preprint'
    p2 = create_paper(doi2, 'unrelated study two')
    csv2 = write_csv([csv_row(p2, doi2, '', note='NO_CONFIDENT_MATCH')])
    csv_paths.append(csv2)
    with devnull_log() as log:
        counts2 = apply_fix(conn, csv2, True, log)
    state2 = paper_state(p2)
    results['t2_no_confident_match_skipped'] = (
        counts2['replaced'] == 0 and counts2['skipped_no_confident_match'] == 1
        and state2[0] == doi2
    )

    # --- T3: CSV CurrentDOI no longer matches the paper's actual DOI ---
    doi3_original = MARKER_DOI_PREFIX + 't3-original'
    doi3_changed = MARKER_DOI_PREFIX + 't3-changed'
    new_doi3 = MARKER_DOI_PREFIX + 't3-real'
    p3 = create_paper(doi3_changed, 'study three')
    csv3 = write_csv([csv_row(p3, doi3_original, new_doi3)])
    csv_paths.append(csv3)
    with devnull_log() as log:
        counts3 = apply_fix(conn, csv3, True, log)
    state3 = paper_state(p3)
    results['t3_doi_changed_since_proposal_skipped'] = (
        counts3['replaced'] == 0 and counts3['skipped_doi_changed_since_proposal'] == 1
        and state3[0] == doi3_changed
    )

    # --- T4: proposed DOI is itself on a preprint prefix -> refused ---
    doi4 = MARKER_DOI_PREFIX + 't4-preprint'
    bad_proposed4 = '10.48550/arXiv.2001.00004'
    p4 = create_paper(doi4, 'study four')
    csv4 = write_csv([csv_row(p4, doi4, bad_proposed4)])
    csv_paths.append(csv4)
    with devnull_log() as log:
        counts4 = apply_fix(conn, csv4, True, log)
    state4 = paper_state(p4)
    results['t4_proposed_doi_is_preprint_refused'] = (
        counts4['replaced'] == 0 and counts4['skipped_proposed_doi_is_preprint'] == 1
        and state4[0] == doi4
    )

    # --- T5: proposed DOI already owned by a different PaperID -> refused ---
    doi5 = MARKER_DOI_PREFIX + 't5-preprint'
    owned_doi5 = MARKER_DOI_PREFIX + 't5-owned-by-other'
    p5 = create_paper(doi5, 'study five')
    p5_other = create_paper(owned_doi5, 'study five owner')
    csv5 = write_csv([csv_row(p5, doi5, owned_doi5)])
    csv_paths.append(csv5)
    with devnull_log() as log:
        counts5 = apply_fix(conn, csv5, True, log)
    state5 = paper_state(p5)
    results['t5_proposed_doi_already_owned_refused'] = (
        counts5['replaced'] == 0 and counts5['skipped_proposed_doi_already_owned'] == 1
        and state5[0] == doi5
    )

    # --- T6: fresh Crossref re-check fails identity_match -> refused ---
    doi6 = MARKER_DOI_PREFIX + 't6-preprint'
    new_doi6 = MARKER_DOI_PREFIX + 't6-real'
    p6 = create_paper(doi6, 'study six', author_raw='John Smith')
    csv6 = write_csv([csv_row(p6, doi6, new_doi6)])
    csv_paths.append(csv6)
    patch_crossref((1990, 'Completely unrelated title', ['Someone Else']))
    with devnull_log() as log:
        counts6 = apply_fix(conn, csv6, True, log)
    state6 = paper_state(p6)
    results['t6_identity_recheck_failed_refused'] = (
        counts6['replaced'] == 0 and counts6['skipped_identity_recheck_failed'] == 1
        and state6[0] == doi6
    )

    # --- T6b: Crossref fetch itself returns None (DOI unresolvable now) ---
    doi6b = MARKER_DOI_PREFIX + 't6b-preprint'
    new_doi6b = MARKER_DOI_PREFIX + 't6b-real'
    p6b = create_paper(doi6b, 'study six b')
    csv6b = write_csv([csv_row(p6b, doi6b, new_doi6b)])
    csv_paths.append(csv6b)
    patch_crossref(None)
    with devnull_log() as log:
        counts6b = apply_fix(conn, csv6b, True, log)
    state6b = paper_state(p6b)
    results['t6b_crossref_none_refused'] = (
        counts6b['replaced'] == 0 and counts6b['skipped_identity_recheck_failed'] == 1
        and state6b[0] == doi6b
    )

    # --- T7: dry run writes nothing ---
    doi7 = MARKER_DOI_PREFIX + 't7-preprint'
    new_doi7 = MARKER_DOI_PREFIX + 't7-real'
    p7 = create_paper(doi7, 'study seven')
    csv7 = write_csv([csv_row(p7, doi7, new_doi7)])
    csv_paths.append(csv7)
    patch_crossref((2020, f'{MARKER_TITLE} study seven', ['John Smith']))
    with devnull_log() as log:
        counts7 = apply_fix(conn, csv7, False, log)
    state7 = paper_state(p7)
    results['t7_dry_run_no_writes'] = (
        counts7['would_replace'] == 1 and counts7['replaced'] == 0
        and state7[0] == doi7 and len(wrongdoiaudit_for(p7)) == 0
    )

    # --- T8: revert restores T1's paper exactly ---
    with devnull_log() as log:
        counts8 = revert_fix(conn, True, [p1], log)
    state1_after_revert = paper_state(p1)
    audit1_after = wrongdoiaudit_for(p1)
    results['t8_revert_restores'] = (
        counts8['reverted'] == 1
        and state1_after_revert[0] == doi1
        and state1_after_revert[1] is None and state1_after_revert[2] is None
        and audit1_after[0][3] is not None  # RevertedAt now set
    )

    # --- T9: revert skips a paper whose DOI was reassigned since the fix ---
    doi9 = MARKER_DOI_PREFIX + 't9-preprint'
    new_doi9 = MARKER_DOI_PREFIX + 't9-real'
    reassigned_doi9 = MARKER_DOI_PREFIX + 't9-reassigned'
    p9 = create_paper(doi9, 'study nine')
    csv9 = write_csv([csv_row(p9, doi9, new_doi9)])
    csv_paths.append(csv9)
    patch_crossref((2020, f'{MARKER_TITLE} study nine', ['John Smith']))
    with devnull_log() as log:
        apply_fix(conn, csv9, True, log)
    # Simulate something else (e.g. affiliation_verifier.py's resolver)
    # re-resolving a brand-new DOI after the fix -- a real reassignment
    # overwrites "DoiResolvedBy" with ITS OWN provenance value too, never
    # leaves this fix's marker in place.
    cur.execute(
        'UPDATE "ResearchPaper" SET "DOI" = %s, "DoiResolvedBy" = %s WHERE "PaperID" = %s',
        (reassigned_doi9, 'live-verifier', p9))
    conn.commit()
    with devnull_log() as log:
        counts9 = revert_fix(conn, True, [p9], log)
    state9 = paper_state(p9)
    results['t9_revert_skips_reassigned_doi'] = (
        counts9['reverted'] == 0
        and state9[0] == reassigned_doi9
    )

    # --- T10: revert is scoped to Verdict='PREPRINT_DOI_REPLACED' only --
    # must never touch an unrelated BOTH-verdict WrongDoiAudit row from
    # apply_wrong_doi_fix.py sharing the same table. ---
    doi10 = MARKER_DOI_PREFIX + 't10-unrelated-wrongdoi'
    p10 = create_paper(doi10, 'study ten')
    cur.execute(
        'UPDATE "ResearchPaper" SET "DOI" = NULL WHERE "PaperID" = %s', (p10,))
    cur.execute(
        'INSERT INTO "WrongDoiAudit" ("PaperID", "WrongDoi", "Verdict", "AuditRunFile") '
        "VALUES (%s, %s, 'BOTH', 'unrelated-run.csv') RETURNING \"WrongDoiAuditID\"",
        (p10, doi10),
    )
    other_audit_id = cur.fetchone()[0]
    conn.commit()
    with devnull_log() as log:
        counts10 = revert_fix(conn, True, None, log)
    cur.execute('SELECT "RevertedAt" FROM "WrongDoiAudit" WHERE "WrongDoiAuditID" = %s',
                (other_audit_id,))
    other_reverted_at = cur.fetchone()[0]
    results['t10_revert_scoped_to_own_verdict_only'] = (
        other_reverted_at is None  # untouched by OUR revert_fix()
    )

    print("\n=== Results ===")
    all_pass = True
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
        all_pass = all_pass and ok

    # Restore the real network function before anything else can call it.
    m.fetch_crossref_fallback = real_fetch_crossref_fallback

    # Cleanup -- marker rows only.
    cur.execute('DELETE FROM "WrongDoiAudit" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    conn.commit()
    for path in csv_paths:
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
    print(f"\nVERDICT: {'APPLY_PREPRINT_DOI_REPLACEMENT TESTS PASSED' if verdict else 'FAILED'}")
    sys.exit(0 if verdict else 1)


if __name__ == '__main__':
    main()
