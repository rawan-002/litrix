# Phase 3.5, Slice 1 -- Affiliation Attestation & Reviewer Queue:
# REVIEWER_DIRECT entry point (permission, conflict-of-interest guard,
# decision write, SUPERSEDED fan-out, tenant-scoped queue listing).
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_affiliation_review_reviewer_direct.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same
# Django bootstrap as test_approve_paper_submissions_permission.py:
# DJANGO_SETTINGS_MODULE is forced to litrix_backend.settings_local_test
# BEFORE importing django, and that settings module hard-guards the
# actual DB connection.
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test` or
# `pytest`.
#
# Same raw-SQL fixture + explicit-cleanup-by-captured-IDs style as
# test_approve_paper_submissions_permission.py. FakeUser.has_litrix_perm is
# driven by a configurable set (never real Role/RolePermission rows) --
# this file exercises the permission/conflict-of-interest/tenant-scoping
# LOGIC in affiliation_review_service.py, not the migration's own
# Permission/RolePermission grants (those are smoke-tested separately by
# 20261201_affiliation_attestation_verify.sql after a real apply).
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
from analytics import affiliation_review_views as views  # noqa: E402

TABLES = ["ResearchPaper", "Authors", "AffiliationAttestation", "AuditLog",
          "Notification", "Users", "Tenant"]

MARKER = "[TEST-AFFIL-REVIEW]"

PERM = "review_affiliation"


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
    def __init__(self, user_id, tenant_id, permissions=()):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True
        self._permissions = set(permissions)

    def has_litrix_perm(self, perm):
        return perm in self._permissions


def make_post(rf, url, body, user):
    req = rf.post(url, data=json.dumps(body), content_type='application/json')
    req.user = user
    return req


def make_get(rf, url, params, user):
    req = rf.get(url, data=params)
    req.user = user
    return req


def main():
    conn = raw_conn()
    cur = conn.cursor()
    rf = RequestFactory()

    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 2')
    tenant_rows = cur.fetchall()
    if len(tenant_rows) < 2:
        print("FAIL: need >=2 Tenant rows")
        sys.exit(1)
    tenant_a, tenant_b = tenant_rows[0][0], tenant_rows[1][0]
    print(f"Using tenant_a={tenant_a}, tenant_b={tenant_b}")

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_user_ids = []
    created_paper_ids = []
    created_attestation_ids = []  # fixture rows inserted directly, not via the view
    results = {}
    _counter = [0]

    def create_user(tenant_id):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID",
                                  "IsActive", "EmailVerified", "PasswordHash")
            VALUES (%s, %s, 'Researcher', %s, %s, TRUE, TRUE, 'x') RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-AFFILTEST{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        return uid

    def create_paper(title_suffix, pub_year=2025, doi=None, affiliation_verified=None):
        _counter[0] += 1
        cur.execute('''
            INSERT INTO "ResearchPaper" ("Title", "PubYear", "DOI", "AffiliationVerified")
            VALUES (%s, %s, %s, %s) RETURNING "PaperID"
        ''', (f"{MARKER} {title_suffix} {_counter[0]}", pub_year, doi, affiliation_verified))
        pid = cur.fetchone()[0]
        created_paper_ids.append(pid)
        return pid

    def link_author(paper_id, user_id, order=1):
        cur.execute('''
            INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "AuthorNameRaw")
            VALUES (%s, %s, %s, %s)
        ''', (user_id, paper_id, order, f"{MARKER} Author"))

    def insert_pending_attestation(paper_id, researcher_id, choice, tenant_id):
        cur.execute('''
            INSERT INTO "AffiliationAttestation"
                ("TenantID", "PaperID", "ResearcherUserID", "EntryPoint",
                 "AttestationChoice", "Status", "CreatedByUserID")
            VALUES (%s, %s, %s, 'RESEARCHER_ATTESTATION', %s, 'PENDING', %s)
            RETURNING "AttestationID"
        ''', (tenant_id, paper_id, researcher_id, choice, researcher_id))
        aid = cur.fetchone()[0]
        created_attestation_ids.append(aid)
        return aid

    def paper_state(paper_id):
        cur.execute('''
            SELECT "AffiliationVerified", "VerificationSource", "VerifiedAt", "VerificationDetails"
            FROM "ResearchPaper" WHERE "PaperID" = %s
        ''', (paper_id,))
        return cur.fetchone()

    def attestation_state(attestation_id):
        cur.execute('''
            SELECT "Status", "DecisionValue", "EntryPoint"
            FROM "AffiliationAttestation" WHERE "AttestationID" = %s
        ''', (attestation_id,))
        return cur.fetchone()

    def notification_count(user_id, ntype):
        cur.execute(
            'SELECT COUNT(*) FROM "Notification" WHERE "UserID" = %s AND "Type" = %s',
            (user_id, ntype))
        return cur.fetchone()[0]

    def attestation_count_for_paper(paper_id):
        cur.execute('SELECT COUNT(*) FROM "AffiliationAttestation" WHERE "PaperID" = %s', (paper_id,))
        return cur.fetchone()[0]

    def audit_count_for_paper(paper_id):
        cur.execute(
            '''SELECT COUNT(*) FROM "AuditLog"
               WHERE "Action" = 'affiliation_review.reviewer_direct_decision'
                 AND "TargetType" = 'ResearchPaper' AND "TargetID" = %s''',
            (paper_id,))
        return cur.fetchone()[0]

    conn.commit()

    # ------------------------------------------------------------------
    # Test 1: non-holder is blocked, unconditionally, by permission_denied.
    # ------------------------------------------------------------------
    reviewer_a = create_user(tenant_a)
    paper1 = create_paper("T1 permission denied")
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper1}/decide/',
                     {"decision": True, "reason": "test"},
                     FakeUser(reviewer_a, tenant_a, permissions=[]))
    resp1 = views.decide_reviewer_direct(req, paper1)
    state1 = paper_state(paper1)

    t1_pass = (resp1.status_code == 403 and resp1.data.get("error") == "permission_denied"
               and state1[0] is None)
    results['1_non_holder_blocked'] = t1_pass
    print(f"\nTest 1 (non-holder blocked): status={resp1.status_code} "
          f"error={resp1.data.get('error')} -> {'PASS' if t1_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 2: conflict of interest -- a holder who is themselves linked as
    # an author of the paper is blocked, even though they hold the
    # permission. Checked BEFORE the permission check.
    # ------------------------------------------------------------------
    author_reviewer = create_user(tenant_a)
    paper2 = create_paper("T2 conflict of interest")
    link_author(paper2, author_reviewer)
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper2}/decide/',
                     {"decision": True, "reason": "test"},
                     FakeUser(author_reviewer, tenant_a, permissions=[PERM]))
    resp2 = views.decide_reviewer_direct(req, paper2)
    state2 = paper_state(paper2)

    t2_pass = (resp2.status_code == 403 and resp2.data.get("error") == "conflict_of_interest"
               and state2[0] is None)
    results['2_conflict_of_interest_blocked'] = t2_pass
    print(f"\nTest 2 (conflict of interest blocked, even WITH the permission): "
          f"status={resp2.status_code} error={resp2.data.get('error')} -> {'PASS' if t2_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 3: successful TRUE decision -- writes AffiliationVerified,
    # VerificationSource, VerifiedAt, VerificationDetails.manual_decision;
    # inserts an APPROVED/REVIEWER_DIRECT AffiliationAttestation row;
    # notifies the paper's linked author (decision is TRUE).
    # ------------------------------------------------------------------
    holder_a = create_user(tenant_a)
    author3 = create_user(tenant_a)
    paper3 = create_paper("T3 true decision")
    link_author(paper3, author3)
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper3}/decide/',
                     {"decision": True, "reason": "Confirmed via OpenAlex institution match."},
                     FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp3 = views.decide_reviewer_direct(req, paper3)
    state3 = paper_state(paper3)
    attestation3_id = resp3.data.get("attestationId") if resp3.status_code == 200 else None
    att3 = attestation_state(attestation3_id) if attestation3_id else None

    import time
    time.sleep(0.05)  # transaction.on_commit fires synchronously once the
                       # outer atomic() block exits -- no real async wait
                       # needed, but the request/response cycle above is
                       # itself inside Django's own atomic() via the view,
                       # already closed by the time we read here.
    notif3 = notification_count(author3, "affiliation_review.reviewer_direct_decided")

    t3_pass = (
        resp3.status_code == 200
        and state3[0] is True and state3[1] == 'manual-review' and state3[2] is not None
        and state3[3] is not None and 'manual_decision' in state3[3]
        and att3 == ('APPROVED', True, 'REVIEWER_DIRECT')
        and notif3 == 1
    )
    results['3_true_decision_full_write'] = t3_pass
    print(f"\nTest 3 (TRUE decision): status={resp3.status_code} paper_state={state3[:3]} "
          f"attestation={att3} notified_author={notif3} -> {'PASS' if t3_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 4: successful FALSE decision -- same write path, but the
    # linked author is NOT notified (explicit per the brief: only a TRUE
    # decision notifies).
    # ------------------------------------------------------------------
    author4 = create_user(tenant_a)
    paper4 = create_paper("T4 false decision")
    link_author(paper4, author4)
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper4}/decide/',
                     {"decision": False, "reason": "No Al-Baha institution match found."},
                     FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp4 = views.decide_reviewer_direct(req, paper4)
    state4 = paper_state(paper4)
    notif4 = notification_count(author4, "affiliation_review.reviewer_direct_decided")

    t4_pass = (resp4.status_code == 200 and state4[0] is False
               and state4[1] == 'manual-review' and notif4 == 0)
    results['4_false_decision_no_notification'] = t4_pass
    print(f"\nTest 4 (FALSE decision, no notification): status={resp4.status_code} "
          f"paper_state={state4[:2]} notified_author={notif4} -> {'PASS' if t4_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 5: illegal transition -- a paper whose AffiliationVerified is
    # already TRUE/FALSE cannot be decided again via REVIEWER_DIRECT.
    # ------------------------------------------------------------------
    author5 = create_user(tenant_a)
    paper5 = create_paper("T5 illegal transition", affiliation_verified=True)
    link_author(paper5, author5)  # must be tenant-linked -- the Test 10
                                   # tenant check (fix 1) would otherwise
                                   # return not_found before ever reaching
                                   # the illegal_transition check this test
                                   # is actually about.
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper5}/decide/',
                     {"decision": False, "reason": "test"},
                     FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp5 = views.decide_reviewer_direct(req, paper5)
    state5 = paper_state(paper5)

    t5_pass = (resp5.status_code == 409 and resp5.data.get("error") == "illegal_transition"
               and state5[0] is True)  # unchanged
    results['5_illegal_transition_blocked'] = t5_pass
    print(f"\nTest 5 (illegal transition, already decided): status={resp5.status_code} "
          f"error={resp5.data.get('error')} -> {'PASS' if t5_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 6: reason is mandatory.
    # ------------------------------------------------------------------
    paper6 = create_paper("T6 reason required")
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper6}/decide/',
                     {"decision": True, "reason": ""},
                     FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp6 = views.decide_reviewer_direct(req, paper6)
    state6 = paper_state(paper6)

    t6_pass = (resp6.status_code == 400 and state6[0] is None)
    results['6_reason_required'] = t6_pass
    print(f"\nTest 6 (empty reason rejected): status={resp6.status_code} "
          f"body={resp6.data} -> {'PASS' if t6_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 7: SUPERSEDED fan-out. A PENDING ALBAHA attestation for the
    # SAME paper (from a different researcher) is marked SUPERSEDED, and
    # that researcher is notified. A PENDING NOT_MY_PAPER attestation for
    # the same paper is left untouched (per the brief: NOT_MY_PAPER
    # attestations are per-researcher and are not superseded by an
    # affiliation decision).
    # ------------------------------------------------------------------
    paper7 = create_paper("T7 superseded fanout")
    researcher7a = create_user(tenant_a)  # submitted ALBAHA -- should be superseded
    researcher7b = create_user(tenant_a)  # submitted NOT_MY_PAPER -- should NOT be superseded
    link_author(paper7, researcher7a)  # tenant-linked -- see Test 5's own comment (fix 1)
    pending7a = insert_pending_attestation(paper7, researcher7a, 'ALBAHA', tenant_a)
    pending7b = insert_pending_attestation(paper7, researcher7b, 'NOT_MY_PAPER', tenant_a)
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper7}/decide/',
                     {"decision": True, "reason": "test"},
                     FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp7 = views.decide_reviewer_direct(req, paper7)
    status7a = attestation_state(pending7a)[0]
    status7b = attestation_state(pending7b)[0]
    notif7a = notification_count(researcher7a, "affiliation_review.attestation_superseded")

    t7_pass = (
        resp7.status_code == 200
        and status7a == 'SUPERSEDED' and status7b == 'PENDING'
        and sorted(resp7.data.get('supersededAttestationIds', [])) == sorted([pending7a])
        and notif7a == 1
    )
    results['7_superseded_fanout'] = t7_pass
    print(f"\nTest 7 (SUPERSEDED fan-out): status={resp7.status_code} "
          f"albaha_status={status7a} not_my_paper_status={status7b} "
          f"notified={notif7a} superseded_ids={resp7.data.get('supersededAttestationIds')} "
          f"-> {'PASS' if t7_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 8: tenant scoping on the queue listing -- Authors -> Users.TenantID,
    # NEVER ResearchPaper.TenantID (docs/phase3_known_issues.md (b)). A
    # paper authored only by a tenant-B researcher never appears in
    # tenant-A's queue; a paper authored by a tenant-A researcher does.
    # ------------------------------------------------------------------
    researcher_b = create_user(tenant_b)
    paper8_other_tenant = create_paper("T8 other tenant only", pub_year=2025)
    link_author(paper8_other_tenant, researcher_b)

    researcher_a8 = create_user(tenant_a)
    paper8_own_tenant = create_paper("T8 own tenant", pub_year=2025)
    link_author(paper8_own_tenant, researcher_a8)
    conn.commit()

    req = make_get(rf, '/api/affiliation-review/papers/', {'yearMin': '2024'},
                    FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp8 = views.null_affiliation_papers(req)
    returned_ids8 = {p['paperId'] for p in resp8.data.get('papers', [])}

    t8_pass = (resp8.status_code == 200
               and paper8_own_tenant in returned_ids8
               and paper8_other_tenant not in returned_ids8)
    results['8_tenant_scoped_queue'] = t8_pass
    print(f"\nTest 8 (tenant-scoped queue): status={resp8.status_code} "
          f"own_tenant_included={paper8_own_tenant in returned_ids8} "
          f"other_tenant_excluded={paper8_other_tenant not in returned_ids8} "
          f"-> {'PASS' if t8_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 9: default year_min=2024 excludes an older NULL paper; passing
    # yearMin=2020 (or omitting the filter) includes it.
    # ------------------------------------------------------------------
    researcher_a9 = create_user(tenant_a)
    paper9_old = create_paper("T9 old year", pub_year=2020)
    link_author(paper9_old, researcher_a9)
    conn.commit()

    req_default = make_get(rf, '/api/affiliation-review/papers/', {}, FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp9_default = views.null_affiliation_papers(req_default)
    included_default = paper9_old in {p['paperId'] for p in resp9_default.data.get('papers', [])}

    req_2020 = make_get(rf, '/api/affiliation-review/papers/', {'yearMin': '2020'},
                         FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp9_2020 = views.null_affiliation_papers(req_2020)
    included_2020 = paper9_old in {p['paperId'] for p in resp9_2020.data.get('papers', [])}

    t9_pass = (not included_default) and included_2020
    results['9_year_min_default_2024'] = t9_pass
    print(f"\nTest 9 (year_min default excludes 2020, explicit 2020 includes it): "
          f"included_default={included_default} included_2020={included_2020} "
          f"-> {'PASS' if t9_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 9b: the frontend's "All years" filter sends an EXPLICIT empty
    # yearMin ('yearMin=') to bypass the 2024 default entirely -- distinct
    # from omitting the param, which falls back to the default (Test 9
    # above). Reuses paper9_old.
    # ------------------------------------------------------------------
    req_all_years = make_get(rf, '/api/affiliation-review/papers/', {'yearMin': ''},
                              FakeUser(holder_a, tenant_a, permissions=[PERM]))
    resp9b = views.null_affiliation_papers(req_all_years)
    included_all_years = paper9_old in {p['paperId'] for p in resp9b.data.get('papers', [])}

    t9b_pass = (resp9b.status_code == 200 and included_all_years)
    results['9b_year_min_all_years_sentinel'] = t9b_pass
    print(f"\nTest 9b (explicit empty yearMin = 'All years'): status={resp9b.status_code} "
          f"included={included_all_years} -> {'PASS' if t9b_pass else 'FAIL'}")

    # ------------------------------------------------------------------
    # Test 10: a review_affiliation holder in ANOTHER tenant cannot decide
    # a paper whose only author is in tenant_a -- 404 not_found (never a
    # distinguishing error), and NO changes of any kind: ResearchPaper
    # unchanged, zero AffiliationAttestation rows for this paper, zero
    # AuditLog rows for this paper.
    # ------------------------------------------------------------------
    holder_b = create_user(tenant_b)
    researcher_a10 = create_user(tenant_a)
    paper10 = create_paper("T10 cross tenant decision blocked")
    link_author(paper10, researcher_a10)
    conn.commit()

    req = make_post(rf, f'/api/affiliation-review/papers/{paper10}/decide/',
                     {"decision": True, "reason": "test"},
                     FakeUser(holder_b, tenant_b, permissions=[PERM]))
    resp10 = views.decide_reviewer_direct(req, paper10)
    state10 = paper_state(paper10)

    t10_pass = (
        resp10.status_code == 404 and resp10.data.get("error") == "not_found"
        and state10[0] is None
        and attestation_count_for_paper(paper10) == 0
        and audit_count_for_paper(paper10) == 0
    )
    results['10_cross_tenant_decision_blocked'] = t10_pass
    print(f"\nTest 10 (cross-tenant holder blocked, not_found): status={resp10.status_code} "
          f"error={resp10.data.get('error')} paper_unchanged={state10[0] is None} "
          f"attestation_rows={attestation_count_for_paper(paper10)} "
          f"audit_rows={audit_count_for_paper(paper10)} -> {'PASS' if t10_pass else 'FAIL'}")

    conn.commit()

    # ------------------------------------------------------------------
    # Cleanup (by captured IDs, strict FK order).
    # ------------------------------------------------------------------
    print("\n=== Cleanup (by captured IDs) ===")
    if created_paper_ids:
        cur.execute('DELETE FROM "AffiliationAttestation" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_attestation_ids:
        cur.execute('DELETE FROM "AffiliationAttestation" WHERE "AttestationID" = ANY(%s)',
                    (created_attestation_ids,))
    if created_paper_ids:
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_paper_ids:
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    if created_user_ids:
        cur.execute('DELETE FROM "Notification" WHERE "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "AuditLog" WHERE "Action" LIKE \'affiliation_review.%%\' '
                    'AND "UserID" = ANY(%s)', (created_user_ids,))
        cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()
    print(f"Deleted by ID: {len(created_paper_ids)} papers, {len(created_attestation_ids)} "
          f"fixture attestations, {len(created_user_ids)} users.")

    # Marker-based safety sweep.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" LIKE %s', (f'{MARKER}%',))
    leftover_papers = cur.fetchall()
    cur.execute('SELECT "UserID" FROM "Users" WHERE "FirstName" = %s', (MARKER,))
    leftover_users = cur.fetchall()
    if leftover_papers or leftover_users:
        print(f"WARNING: marker rows still present -- papers={leftover_papers} users={leftover_users}")
    else:
        print("Marker-based safety sweep: clean.")

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER (should match BEFORE) ===")
    all_restored = True
    for t in TABLES:
        match = after[t] == before[t]
        all_restored = all_restored and match
        print(f"  {t}: {after[t]} (before: {before[t]}) {'OK' if match else 'MISMATCH'}")

    cur.close()
    conn.close()

    print("\n=== Summary ===")
    all_pass = all(results.values()) and all_restored
    for name, passed in results.items():
        print(f"  {name}: {'PASS' if passed else 'FAIL'}")
    print(f"  row_counts_restored: {'PASS' if all_restored else 'FAIL'}")
    print(f"\n{'ALL TESTS PASSED' if all_pass else 'SOME TESTS FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == '__main__':
    main()
