"""
Phase 5D -- REAL PostgreSQL integration tests for the duplicate-merge HTTP
API layer (backend/analytics/duplicate_merge_views.py), run against the
local, disposable litrix_mt_test database (localhost:5433) -- never
Neon/production. Same safety model and harness pattern as
tools/test_merge_executor_integration.py: DATABASE_URL forced to '' before
django.setup(), DB identity verified immediately after, every scenario
wrapped in transaction.atomic() + set_rollback(True) unless it explicitly
needs a real commit (documented per test).

Unlike test_merge_executor_integration.py (which calls merge_executor.py's
functions directly with an explicit cursor), these tests call the actual
DRF view functions via django.test.RequestFactory + a real request.user,
exactly as backend/analytics/test_duplicate_merge_api.py's MOCKED tests
do -- the difference here is that django.db.connection is the real,
thread-local Django connection against litrix_mt_test, never mocked. This
is the one place in this phase's test suite that proves the HTTP view
layer itself -- permission decorators, serializers, URL/view wiring,
response translation -- behaves correctly against a real database, not
just that the protected merge_executor.py/merge_approval.py functions do
(already proven exhaustively by the existing suites).

Run: cd backend && python tools/test_duplicate_merge_api_integration.py -v
"""
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TOOLS_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(TOOLS_DIR))

TEST_DB_HOST = "localhost"
TEST_DB_PORT = "5433"
TEST_DB_NAME = "litrix_mt_test"
TEST_DB_USER = "postgres"


def _read_pgpass_password(host, port, db, user):
    pgpass_path = Path(os.environ.get("APPDATA", "")) / "postgresql" / "pgpass.conf"
    if not pgpass_path.exists():
        return None
    for line in pgpass_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) != 5:
            continue
        p_host, p_port, p_db, p_user, p_pass = parts
        if p_host == host and p_port == port and p_user == user and p_db in ("*", db):
            return p_pass
    return None


os.environ["DATABASE_URL"] = ""
os.environ["DB_HOST"] = TEST_DB_HOST
os.environ["DB_PORT"] = TEST_DB_PORT
os.environ["DB_NAME"] = TEST_DB_NAME
os.environ["DB_USER"] = TEST_DB_USER
_pw = _read_pgpass_password(TEST_DB_HOST, TEST_DB_PORT, TEST_DB_NAME, TEST_DB_USER)
if _pw is not None:
    os.environ["DB_PASSWORD"] = _pw
os.environ["DJANGO_DEBUG"] = "true"
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "litrix_backend.settings")

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402

with connection.cursor() as _c:
    _c.execute('SELECT inet_server_addr(), inet_server_port(), current_database()')
    _addr, _port, _dbname = _c.fetchone()
assert str(_addr) in ("127.0.0.1", "::1", "127.0.0.1/32", "::1/128"), f"unexpected host: {_addr}"
assert str(_port) == TEST_DB_PORT, f"unexpected port: {_port}"
assert _dbname == TEST_DB_NAME, f"unexpected database: {_dbname}"

from analytics import duplicate_merge_views as views  # noqa: E402
from analytics import duplicate_merge_service as svc  # noqa: E402
import dedup_papers as dp  # noqa: E402
import merge_approval as ma  # noqa: E402
import merge_plan_generator as mpg  # noqa: E402
from merge_execution_safety import _fetch_citations, compute_plan_fingerprint  # noqa: E402

BASE = 920000


class User:
    def __init__(self, user_id, tenant_id, is_admin=True, authenticated=True):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = authenticated
        # DRF's SessionAuthentication (the fallback authenticator here,
        # since no Authorization header is sent) checks user.is_active
        # before accepting request.user -- without this, EVERY view call
        # raises AttributeError before the view body ever runs, including
        # after fixture rows are already committed, which is exactly how
        # this file's first real run leaked PaperID 920000/920001.
        self.is_active = authenticated
        self.user_type = "Admin" if is_admin else "Researcher"

    def has_litrix_perm(self, code):
        return False


def _insert_user(cur, user_id, tenant_id):
    cur.execute(
        'INSERT INTO "Users" ("UserID","FirstName","LastName","UserType","Litrix_ID","TenantID") '
        'VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT ("UserID") DO NOTHING',
        (user_id, "Phase5DApi", f"User{user_id}", "Admin", f"Lit-{user_id}", tenant_id),
    )


def _insert_paper(cur, paper_id, tenant_id, title, doi, pub_year):
    cur.execute(
        'INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","TenantID","Source","IsVerified") '
        'VALUES (%s, %s, %s, %s, %s, %s, true) ON CONFLICT ("PaperID") DO NOTHING',
        (paper_id, title, doi, pub_year, tenant_id, "Scholar"),
    )


def _insert_author(cur, paper_id, user_id, raw_name):
    cur.execute('SELECT COALESCE(MAX("AuthorLinkID"), 0) + 1 FROM "Authors"')
    link_id = cur.fetchone()[0]
    cur.execute(
        'INSERT INTO "Authors" ("AuthorLinkID","UserID","PaperID","AuthorOrder","AuthorNameRaw") '
        'VALUES (%s, %s, %s, 1, %s)',
        (link_id, user_id, paper_id, raw_name),
    )


def _insert_report_campaign(cur, campaign_id, tenant_id):
    cur.execute(
        'INSERT INTO "ReportCampaign" '
        '("CampaignID","TenantID","Title","TargetYears","OpensAt","ClosesAt") '
        'VALUES (%s, %s, %s, %s, NOW(), NOW() + INTERVAL \'30 days\') '
        'ON CONFLICT ("CampaignID") DO NOTHING',
        (campaign_id, tenant_id, f"Phase5J API Test Campaign {campaign_id}", [2022]),
    )


def _insert_report_submission(cur, submission_id, campaign_id, user_id):
    cur.execute(
        'INSERT INTO "ReportSubmission" ("SubmissionID","CampaignID","UserID") '
        'VALUES (%s, %s, %s) ON CONFLICT ("SubmissionID") DO NOTHING',
        (submission_id, campaign_id, user_id),
    )


def _insert_report_decision(cur, decision_id, submission_id, paper_id, decision, note=None):
    cur.execute(
        'INSERT INTO "ReportPaperDecision" ("DecisionID","SubmissionID","PaperID","Decision","Note") '
        'VALUES (%s, %s, %s, %s, %s)',
        (decision_id, submission_id, paper_id, decision, note),
    )


def _standard_pair(cur, survivor_id, loser_id, tenant_id, user_id, author_user_id):
    # "ResearchPaper"."Title" has a real, global UNIQUE index
    # (researchpaper_title_unique, base_schema_from_dbml.sql) -- NOT
    # scoped per tenant or per PaperID. Every title here embeds
    # survivor_id so two tests (or a leaked prior run) can never collide
    # on title text even though they'd still collide fine on PaperID
    # (which IS the ON CONFLICT target below and would otherwise mask a
    # real problem by silently no-op'ing).
    _insert_user(cur, user_id, tenant_id)
    _insert_user(cur, author_user_id, tenant_id)
    _insert_paper(cur, survivor_id, tenant_id, f"Optimal deep learning model {survivor_id}",
                  f"10.1155/{survivor_id}/phase5d", 2022)
    _insert_paper(cur, loser_id, tenant_id,
                  f"Research Article Optimal deep learning model {survivor_id}", None, 2022)
    _insert_author(cur, survivor_id, author_user_id, "H Alshammari, K Gasmi")
    _insert_author(cur, loser_id, author_user_id, "H Alshammari, K Gasmi")


def _req(method, path, data=None, user=None):
    rf = RequestFactory()
    if data is not None:
        request = getattr(rf, method.lower())(path, data=json.dumps(data), content_type='application/json')
    else:
        request = getattr(rf, method.lower())(path)
    if user is not None:
        request.user = user
    request._dont_enforce_csrf_checks = True
    return request


class RealApiIntegrationTests(unittest.TestCase):
    _id_counter = BASE

    def setUp(self):
        pass

    def _next_ids(self, n):
        cls = type(self)
        ids = list(range(cls._id_counter, cls._id_counter + n))
        cls._id_counter += n
        return ids

    # 1. Full real flow through the HTTP view layer: plan -> create approval
    # -> approve -> execute -> verify real DB state, all via view functions
    # against the real litrix_mt_test database.
    def test_full_flow_through_views_real_merge_completes(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
            user = User(uid, 1)

            plan_resp = views.get_merge_plan(
                _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                paper_a=survivor, paper_b=loser,
            )
            self.assertEqual(plan_resp.status_code, 200)
            fp = plan_resp.data['plan_fingerprint']
            self.assertIsInstance(fp, str)
            self.assertTrue(len(fp) > 0)

            create_resp = views.approvals_list_create(_req(
                'POST', '/api/duplicates/approvals/', user=user,
                data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'phase5d-plan',
                      'plan_fingerprint': fp},
            ))
            self.assertEqual(create_resp.status_code, 201)
            approval_id = create_resp.data['approvalId']
            self.assertEqual(create_resp.data['status'], ma.STATUS_PENDING)

            approve_resp = views.approve_approval(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/approve/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(approve_resp.status_code, 200)
            self.assertEqual(approve_resp.data['status'], ma.STATUS_APPROVED)

            exec_resp = views.execute_merge(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(exec_resp.status_code, 200, exec_resp.data)
            self.assertTrue(exec_resp.data['ok'])
            self.assertIsNotNone(exec_resp.data['auditLogId'])

            with connection.cursor() as cur:
                cur.execute('SELECT 1 FROM "ResearchPaper" WHERE "PaperID" = %s', (survivor,))
                self.assertIsNotNone(cur.fetchone(), "survivor must exist")
                cur.execute('SELECT 1 FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))
                self.assertIsNone(cur.fetchone(), "loser must really be gone")
                cur.execute('SELECT "Status" FROM "MergeApproval" WHERE "ApprovalID" = %s', (approval_id,))
                self.assertEqual(cur.fetchone()[0], ma.STATUS_EXECUTED)

            detail_resp = views.get_approval(
                _req('GET', f'/api/duplicates/approvals/{approval_id}/', user=user), approval_id=approval_id,
            )
            self.assertEqual(detail_resp.status_code, 200)
            self.assertEqual(detail_resp.data['status'], ma.STATUS_EXECUTED)
            transaction.set_rollback(True)

    # 1b. Phase 5J API-path proof: the SAME unconditional call chain
    # (execute_merge view -> execute_approved_merge(), no alternate route,
    # confirmed by direct code read of duplicate_merge_views.py:362) really
    # reaches the new ReportPaperDecision guard when a genuine conflict
    # exists, through the real HTTP view layer against the real database --
    # not merely through merge_executor.py called directly, which every
    # other test in this phase already covers.
    def test_report_decision_conflict_blocks_through_the_real_execute_view(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        campaign_id, submission_id = self._next_ids(2)
        decision_a, decision_b = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
            user = User(uid, 1)

            plan_resp = views.get_merge_plan(
                _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                paper_a=survivor, paper_b=loser,
            )
            self.assertEqual(plan_resp.status_code, 200)
            fp = plan_resp.data['plan_fingerprint']

            create_resp = views.approvals_list_create(_req(
                'POST', '/api/duplicates/approvals/', user=user,
                data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'phase5j-plan',
                      'plan_fingerprint': fp},
            ))
            self.assertEqual(create_resp.status_code, 201)
            approval_id = create_resp.data['approvalId']

            approve_resp = views.approve_approval(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/approve/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(approve_resp.status_code, 200)

            # Only now, after the approval already exists and is already
            # APPROVED -- through the real HTTP-facing plan/approve flow --
            # does a genuine ReportPaperDecision conflict appear. Proves the
            # real view layer's execute endpoint cannot be bypassed by an
            # approval that predates the conflict, exactly as
            # test_merge_executor_integration.py's test_18 already proved
            # one layer down.
            with connection.cursor() as cur:
                _insert_report_campaign(cur, campaign_id, 1)
                _insert_report_submission(cur, submission_id, campaign_id, uid)
                _insert_report_decision(cur, decision_a, submission_id, survivor, "confirmed")
                _insert_report_decision(cur, decision_b, submission_id, loser, "not_mine")

            exec_resp = views.execute_merge(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(exec_resp.status_code, 409, exec_resp.data)
            self.assertFalse(exec_resp.data['ok'])
            self.assertEqual(exec_resp.data['blockedReason'], 'REPORT_DECISION_CONFLICT')
            self.assertEqual(len(exec_resp.data['detail']['conflicts']), 1)

            with connection.cursor() as cur:
                cur.execute('SELECT 1 FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))
                self.assertIsNotNone(cur.fetchone(), "loser must survive -- blocked through the real view, not just the engine")
                cur.execute('SELECT "Status" FROM "MergeApproval" WHERE "ApprovalID" = %s', (approval_id,))
                self.assertEqual(cur.fetchone()[0], ma.STATUS_APPROVED)
            transaction.set_rollback(True)

    # 1c. Phase 5L.1 API-path proof: a genuine Citations.CitesPerYear
    # conflict (a) is already visible in the GET plan endpoint's response,
    # and (b) still blocks the real execute endpoint with HTTP 409 and a
    # non-sensitive body (no raw CitesPerYear values), through the real
    # view layer against the real database.
    def test_citations_conflict_appears_in_plan_and_blocks_the_real_execute_view(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (survivor, 5, 3.0))
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (loser, 5, 9.0))
            user = User(uid, 1)

            plan_resp = views.get_merge_plan(
                _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                paper_a=survivor, paper_b=loser,
            )
            self.assertEqual(plan_resp.status_code, 200)
            self.assertEqual(len(plan_resp.data['citations_cites_per_year_conflicts']), 1)
            self.assertEqual(plan_resp.data['classification'], 'PLAN_REQUIRES_HUMAN_APPROVAL')
            fp = plan_resp.data['plan_fingerprint']

            create_resp = views.approvals_list_create(_req(
                'POST', '/api/duplicates/approvals/', user=user,
                data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'phase5l1-plan',
                      'plan_fingerprint': fp},
            ))
            self.assertEqual(create_resp.status_code, 201)
            approval_id = create_resp.data['approvalId']

            approve_resp = views.approve_approval(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/approve/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(approve_resp.status_code, 200)

            exec_resp = views.execute_merge(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(exec_resp.status_code, 409, exec_resp.data)
            self.assertFalse(exec_resp.data['ok'])
            self.assertEqual(exec_resp.data['blockedReason'], 'CITATIONS_CONFLICT')
            self.assertEqual(len(exec_resp.data['detail']['conflicts']), 1)
            self.assertEqual(exec_resp.data['detail']['conflicts'][0]['winner_paper_id'], survivor)
            self.assertEqual(exec_resp.data['detail']['conflicts'][0]['loser_paper_id'], loser)
            self.assertNotIn("3.0", str(exec_resp.data), "the raw CitesPerYear value must never reach the client")
            self.assertNotIn("9.0", str(exec_resp.data))

            with connection.cursor() as cur:
                cur.execute('SELECT 1 FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))
                self.assertIsNotNone(cur.fetchone(), "loser must survive -- blocked through the real view")
                cur.execute('SELECT "CitesPerYear" FROM "Citations" WHERE "PaperID" = %s', (loser,))
                self.assertEqual(cur.fetchone()[0], 9.0, "the loser's Citations row must be completely untouched")
                cur.execute('SELECT "Status" FROM "MergeApproval" WHERE "ApprovalID" = %s', (approval_id,))
                self.assertEqual(cur.fetchone()[0], ma.STATUS_APPROVED)
            transaction.set_rollback(True)

    # 1d. Phase 5L.1 user-authorized follow-up: proves the
    # duplicate_merge_service.get_plan_for_pair() fingerprint-sourcing fix
    # (see phase_5l1_citations_integrity_fix_report.md SS12) end-to-end
    # through the REAL HTTP execute endpoint -- a paper with a nonzero
    # "Citations"."CitationsCount" and no CitesPerYear conflict must reach
    # a successful 200/ok execution, not a false STALE_FINGERPRINT 409.
    # Before the fix, get_plan_for_pair() read "Citations"."CitationsCount"
    # directly for the fingerprint's winner_citations/loser_citations
    # input, while execute_approved_merge() (via
    # merge_execution_safety.fetch_current_state()) computes that same
    # input from the RawData_Log-derived expression -- the two coincided
    # only because every environment's Citations table was always empty
    # (Phase 5L's own finding). This test is the first in this suite to
    # give the loser a real, nonzero CitationsCount through the actual
    # plan->approve->execute HTTP flow, so it would have failed with
    # exec_resp.status_code == 409 / blockedReason == 'STALE_FINGERPRINT'
    # on the pre-fix code.
    def test_nonzero_citations_count_gets_correct_fingerprint_through_real_execute_view(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (loser, 7, None))
            user = User(uid, 1)

            plan_resp = views.get_merge_plan(
                _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                paper_a=survivor, paper_b=loser,
            )
            self.assertEqual(plan_resp.status_code, 200)
            self.assertEqual(len(plan_resp.data['citations_cites_per_year_conflicts']), 0,
                              "no CitesPerYear conflict in this scenario -- only CitationsCount is nonzero")
            fp = plan_resp.data['plan_fingerprint']

            create_resp = views.approvals_list_create(_req(
                'POST', '/api/duplicates/approvals/', user=user,
                data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'phase5l1-fp-fix-plan',
                      'plan_fingerprint': fp},
            ))
            self.assertEqual(create_resp.status_code, 201)
            approval_id = create_resp.data['approvalId']

            approve_resp = views.approve_approval(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/approve/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(approve_resp.status_code, 200)

            exec_resp = views.execute_merge(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertEqual(exec_resp.status_code, 200, exec_resp.data)
            self.assertTrue(exec_resp.data['ok'], exec_resp.data)
            self.assertNotEqual(exec_resp.data.get('blockedReason'), 'STALE_FINGERPRINT')

            with connection.cursor() as cur:
                cur.execute('SELECT 1 FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))
                self.assertIsNone(cur.fetchone(), "loser must really be gone -- the merge actually completed")
                cur.execute('SELECT "CitationsCount" FROM "Citations" WHERE "PaperID" = %s', (survivor,))
                self.assertEqual(cur.fetchone()[0], 7, "GREATEST() must have carried the loser's nonzero count forward")
            transaction.set_rollback(True)

    # 1e. Phase 5M.1 Task 1: structural proof, not just a value match --
    # get_plan_for_pair() must genuinely CALL the two shared helpers
    # (merge_execution_safety._fetch_citations and
    # merge_plan_generator.fetch_citations_row) rather than independently
    # re-deriving the same values with its own inline SQL. A wraps=... spy
    # still executes the real function (so the plan/fingerprint it returns
    # is for-real correct), but call-count assertions prove the code path
    # actually goes through the shared helper, closing the exact
    # structural gap Phase 5M's audit flagged (fixed in VALUE by Phase
    # 5L.1, not in STRUCTURE until this phase).
    def test_get_plan_for_pair_uses_the_shared_citation_helpers_not_inline_sql(self):
        from unittest import mock
        from analytics import duplicate_merge_service as svc
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (loser, 12, 4.5))
            user = User(uid, 1)

            with mock.patch.object(svc, "_fetch_citations", wraps=svc._fetch_citations) as spy_fetch_citations, \
                 mock.patch.object(svc.mpg, "fetch_citations_row", wraps=svc.mpg.fetch_citations_row) as spy_fetch_row:
                plan_resp = views.get_merge_plan(
                    _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                    paper_a=survivor, paper_b=loser,
                )
                self.assertEqual(plan_resp.status_code, 200)

                self.assertEqual(spy_fetch_citations.call_count, 2,
                                  "must call the shared _fetch_citations() helper once per side, "
                                  "not re-derive the RawData_Log expression inline")
                spy_fetch_citations.assert_any_call(mock.ANY, survivor)
                spy_fetch_citations.assert_any_call(mock.ANY, loser)

                self.assertGreaterEqual(
                    spy_fetch_row.call_count, 2,
                    "must call the shared fetch_citations_row() helper for each side's CitesPerYear, "
                    "not re-derive the \"Citations\" SELECT inline")
                called_pids = {c.args[1] for c in spy_fetch_row.call_args_list}
                self.assertEqual(called_pids, {survivor, loser})

            # The resulting fingerprint must still be the real, usable one
            # -- the spy wraps the real function, it does not stub it out.
            self.assertIsInstance(plan_resp.data['plan_fingerprint'], str)
            self.assertTrue(len(plan_resp.data['plan_fingerprint']) > 0)
            transaction.set_rollback(True)

    # 1e. Phase 5N.1 Task C: proves the exact query-elimination claim --
    # before this phase, fetch_paper_row()/fetch_authors_rows()/
    # fetch_citations_row() were each called twice inside
    # generate_plan_for_real_pair() (to build the plan body) AND twice
    # more inside get_plan_for_pair() (purely to re-derive
    # compute_plan_fingerprint()'s inputs) -- 4 calls each, 12 total, 6 of
    # them exact duplicates (Phase 5N's measured finding). Patching at the
    # merge_plan_generator module level catches BOTH call sites (a bare-
    # name call inside generate_plan_for_real_pair(), same module, resolves
    # through the same patched attribute), so this spy would have shown
    # call_count == 4 before this phase's fix and must show exactly 2 now
    # -- assertGreaterEqual alone (as the pre-existing test above uses)
    # would not have caught a regression back to 4, so this test uses
    # assertEqual deliberately.
    def test_get_plan_for_pair_fetches_paper_authors_citations_rows_exactly_once_per_side(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (loser, 9, 2.25))

                with mock.patch.object(mpg, "fetch_paper_row", wraps=mpg.fetch_paper_row) as spy_row, \
                     mock.patch.object(mpg, "fetch_authors_rows", wraps=mpg.fetch_authors_rows) as spy_authors, \
                     mock.patch.object(mpg, "fetch_citations_row", wraps=mpg.fetch_citations_row) as spy_cites:
                    plan, err = svc.get_plan_for_pair(cur, 1, survivor, loser)
                    self.assertIsNone(err)

                self.assertEqual(spy_row.call_count, 2,
                                  "fetch_paper_row() must be called exactly once per side (not twice per "
                                  "side -- once inside generate_plan_for_real_pair(), once more as a "
                                  "redundant re-fetch in get_plan_for_pair())")
                self.assertEqual({c.args[1] for c in spy_row.call_args_list}, {survivor, loser})

                self.assertEqual(spy_authors.call_count, 2,
                                  "fetch_authors_rows() must be called exactly once per side")
                self.assertEqual({c.args[1] for c in spy_authors.call_args_list}, {survivor, loser})

                self.assertEqual(spy_cites.call_count, 2,
                                  "fetch_citations_row() must be called exactly once per side")
                self.assertEqual({c.args[1] for c in spy_cites.call_args_list}, {survivor, loser})

                self.assertIsInstance(plan["plan_fingerprint"], str)
                self.assertTrue(len(plan["plan_fingerprint"]) > 0)
            transaction.set_rollback(True)

    # 1f. Phase 5N.1 Task C: fingerprint equivalence -- the NEW
    # (de-duplicated) get_plan_for_pair() must produce byte-identical
    # fingerprints to the OLD (pre-Phase-5N.1) double-fetch logic, for
    # three representative fixtures: zero citations, nonzero
    # CitationsCount, and differing CitesPerYear. The OLD logic is
    # reimplemented inline here exactly as it read before this phase's
    # edit (see the removed lines in duplicate_merge_service.py's own
    # diff) -- not imported, since that code no longer exists -- purely
    # as an independent oracle to compare against.
    def _old_style_fingerprint(self, cur, tenant_id, survivor, loser):
        plan = mpg.generate_plan_for_real_pair(cur, survivor, loser)
        winner_id, loser_id = plan["survivor"], plan["loser"]
        winner_row = mpg.fetch_paper_row(cur, winner_id)
        loser_row = mpg.fetch_paper_row(cur, loser_id)
        winner_authors = mpg.fetch_authors_rows(cur, winner_id)
        loser_authors = mpg.fetch_authors_rows(cur, loser_id)
        w_cit = _fetch_citations(cur, winner_id)
        l_cit = _fetch_citations(cur, loser_id)
        w_citations_row = mpg.fetch_citations_row(cur, winner_id)
        l_citations_row = mpg.fetch_citations_row(cur, loser_id)
        w_cites_per_year = w_citations_row.get("CitesPerYear") if w_citations_row else None
        l_cites_per_year = l_citations_row.get("CitesPerYear") if l_citations_row else None
        return compute_plan_fingerprint(
            winner_id, loser_id, winner_row, loser_row, winner_authors, loser_authors, w_cit, l_cit,
            winner_cites_per_year=w_cites_per_year, loser_cites_per_year=l_cites_per_year,
        )

    def test_fingerprint_unchanged_vs_old_double_fetch_logic_zero_citations(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                old_fp = self._old_style_fingerprint(cur, 1, survivor, loser)
                new_plan, err = svc.get_plan_for_pair(cur, 1, survivor, loser)
                self.assertIsNone(err)
                self.assertEqual(new_plan["plan_fingerprint"], old_fp)
            transaction.set_rollback(True)

    def test_fingerprint_unchanged_vs_old_double_fetch_logic_nonzero_citations_count(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (loser, 7, None))
                old_fp = self._old_style_fingerprint(cur, 1, survivor, loser)
                new_plan, err = svc.get_plan_for_pair(cur, 1, survivor, loser)
                self.assertIsNone(err)
                self.assertEqual(new_plan["plan_fingerprint"], old_fp)
            transaction.set_rollback(True)

    def test_fingerprint_unchanged_vs_old_double_fetch_logic_differing_cites_per_year(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (survivor, 3, 1.5))
                cur.execute(
                    'INSERT INTO "Citations" ("PaperID","CitationsCount","CitesPerYear","LastUpdate") '
                    'VALUES (%s, %s, %s, NOW())', (loser, 3, 8.0))
                old_fp = self._old_style_fingerprint(cur, 1, survivor, loser)
                new_plan, err = svc.get_plan_for_pair(cur, 1, survivor, loser)
                self.assertIsNone(err)
                self.assertEqual(new_plan["plan_fingerprint"], old_fp)
                self.assertEqual(len(new_plan["citations_cites_per_year_conflicts"]), 1,
                                  "the differing-CitesPerYear conflict must still be detected and reported "
                                  "in the plan even though the fingerprint-computation path changed")
            transaction.set_rollback(True)

    # 2. Real cross-tenant rejection at the API layer -- tenant A's
    # authenticated request must not be able to create an approval
    # referencing tenant B's own, real papers.
    def test_create_approval_rejects_real_cross_tenant_pair(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        other_uid, other_auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 2, other_uid, other_auid)  # tenant 2
            user = User(uid, 1)  # authenticated as tenant 1

            resp = views.approvals_list_create(_req(
                'POST', '/api/duplicates/approvals/', user=user,
                data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'p', 'plan_fingerprint': 'fp'},
            ))
            self.assertEqual(resp.status_code, 403)
            self.assertIn('cross_tenant_rejected', resp.data['error'])

            with connection.cursor() as cur:
                cur.execute('SELECT count(*) FROM "MergeApproval" WHERE "SurvivorPaperID" = %s', (survivor,))
                self.assertEqual(cur.fetchone()[0], 0, "no approval row must be created")
            transaction.set_rollback(True)

    # 3. Real idempotency through the view: a second execute call for an
    # already-EXECUTED approval must be blocked, never merge twice. This
    # needs a REAL commit (idempotency evidence is read back in a second,
    # separate transaction) -- cleaned up by exact ID afterward.
    def test_repeated_execute_through_view_blocked_after_real_commit(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        approval_id = None
        audit_log_id = None
        try:
            with transaction.atomic():
                with connection.cursor() as cur:
                    _standard_pair(cur, survivor, loser, 1, uid, auid)
                user = User(uid, 1)
                plan_resp = views.get_merge_plan(
                    _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                    paper_a=survivor, paper_b=loser,
                )
                fp = plan_resp.data['plan_fingerprint']
                create_resp = views.approvals_list_create(_req(
                    'POST', '/api/duplicates/approvals/', user=user,
                    data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'p', 'plan_fingerprint': fp},
                ))
                approval_id = create_resp.data['approvalId']
                views.approve_approval(
                    _req('POST', f'/api/duplicates/approvals/{approval_id}/approve/', user=user,
                         data={'expected_plan_fingerprint': fp}),
                    approval_id=approval_id,
                )
                exec_resp = views.execute_merge(
                    _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=user,
                         data={'expected_plan_fingerprint': fp}),
                    approval_id=approval_id,
                )
                self.assertTrue(exec_resp.data['ok'], exec_resp.data)
                audit_log_id = exec_resp.data['auditLogId']
            # transaction.atomic() above exits normally (no exception, no
            # set_rollback) -> this is a REAL commit.

            exec_resp_2 = views.execute_merge(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=User(uid, 1),
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            self.assertFalse(exec_resp_2.data['ok'])
            self.assertIn(exec_resp_2.data['blockedReason'],
                          (views.EXEC_BLOCKED_ALREADY_EXECUTED, 'APPROVAL_NOT_APPROVED'))
        finally:
            with connection.cursor() as cur:
                if approval_id is not None:
                    cur.execute('DELETE FROM "MergeApproval" WHERE "ApprovalID" = %s', (approval_id,))
                if audit_log_id is not None:
                    cur.execute('DELETE FROM "AuditLog" WHERE "LogID" = %s', (audit_log_id,))
                cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', ([survivor, loser],))
                cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', ([survivor, loser],))
                cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', ([uid, auid],))
            connection.commit()

    # 4. Real concurrent execution through TWO threads, each hitting the
    # view function. django.db.connection is thread-local, so each thread
    # transparently gets its own real connection to litrix_mt_test with no
    # manual connection plumbing -- the second caller must not also
    # succeed in executing the same approval. Needs a real commit for the
    # same cross-connection-visibility reason test_13 in
    # test_merge_executor_integration.py does; cleaned up by exact ID.
    def test_concurrent_execute_through_views_second_caller_blocked(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        approval_id = None
        results = {}
        created_log_ids = []

        # Whole body in try/finally -- any exception in fixture setup or
        # the plan/create/approve calls below (not just the threaded
        # execute calls) must still reach cleanup. This is exactly the
        # bug this test's own first run hit: a missing is_active attribute
        # on the test User raised before any cleanup code ran, leaking
        # the real-committed fixture rows permanently (see the
        # implementation report's "Issues found and fixed" section).
        try:
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)
            connection.commit()
            user = User(uid, 1)
            plan_resp = views.get_merge_plan(
                _req('GET', f'/api/duplicates/pairs/{survivor}/{loser}/plan/', user=user),
                paper_a=survivor, paper_b=loser,
            )
            fp = plan_resp.data['plan_fingerprint']
            create_resp = views.approvals_list_create(_req(
                'POST', '/api/duplicates/approvals/', user=user,
                data={'survivor_id': survivor, 'loser_id': loser, 'plan_id': 'p', 'plan_fingerprint': fp},
            ))
            approval_id = create_resp.data['approvalId']
            views.approve_approval(
                _req('POST', f'/api/duplicates/approvals/{approval_id}/approve/', user=user,
                     data={'expected_plan_fingerprint': fp}),
                approval_id=approval_id,
            )
            connection.commit()

            barrier = threading.Barrier(2)

            def runner(key, delay):
                try:
                    if delay:
                        barrier.wait(timeout=5)
                        time.sleep(0.3)
                    else:
                        barrier.wait(timeout=5)
                    resp = views.execute_merge(
                        _req('POST', f'/api/duplicates/approvals/{approval_id}/execute/', user=User(uid, 1),
                             data={'expected_plan_fingerprint': fp}),
                        approval_id=approval_id,
                    )
                    results[key] = resp
                    if resp.data.get('ok'):
                        connection.commit()
                        created_log_ids.append(resp.data['auditLogId'])
                    else:
                        connection.rollback()
                except Exception as e:
                    results[f'{key}_exc'] = e
                    connection.rollback()
                finally:
                    connection.close()

            t1 = threading.Thread(target=runner, args=('r1', False))
            t2 = threading.Thread(target=runner, args=('r2', True))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            self.assertIn('r1', results, results.get('r1_exc'))
            self.assertTrue(results['r1'].data.get('ok'), results['r1'].data)
            self.assertIn('r2', results, results.get('r2_exc'))
            self.assertFalse(results['r2'].data.get('ok'),
                              "second concurrent caller must not also execute the same approval")
        finally:
            with connection.cursor() as cur:
                for log_id in created_log_ids:
                    cur.execute('DELETE FROM "MergeApproval" WHERE "ExecutionAuditLogID" = %s', (log_id,))
                    cur.execute('DELETE FROM "AuditLog" WHERE "LogID" = %s', (log_id,))
                cur.execute('DELETE FROM "MergeApproval" WHERE "ApprovalID" = %s', (approval_id,))
                cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', ([survivor, loser],))
                cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', ([survivor, loser],))
                cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', ([uid, auid],))
            connection.commit()


class CandidateDiscoveryTenantScopingTests(unittest.TestCase):
    """Phase 5O -- candidate discovery (GET /api/duplicates/candidates/)
    tenant-scoping and correctness tests, against the REAL litrix_mt_test
    database via the real view function (views.list_candidates), same
    harness/conventions as RealApiIntegrationTests above."""

    # Deliberately far above every known protected ID range in this
    # database (900001/900002 -- Tenant 1/2 fixtures; 930001-930003 --
    # Phase 5G E2E fixtures; 940001/940002 -- the one real Phase 5H.1
    # merge execution's own IDs; live-confirmed max(PaperID)=940001,
    # max(UserID)=940002 before this class's own range starts) -- unlike
    # RealApiIntegrationTests' own BASE + 10000 above, which this class
    # used to share and would have collided with 930001-930003.
    _id_counter = 960000

    def _next_ids(self, n):
        cls = type(self)
        ids = list(range(cls._id_counter, cls._id_counter + n))
        cls._id_counter += n
        return ids

    # 1/2. Tenant isolation, both directions: each tenant sees only its
    # own candidate group, never the other tenant's PaperIDs, even though
    # both groups are built from the exact same shared-author/fuzzy-title
    # fixture shape (_standard_pair) that would trivially union-find
    # together if tenant filtering were ever skipped.
    def test_tenant_a_and_tenant_b_each_see_only_their_own_candidates(self):
        a_survivor, a_loser = self._next_ids(2)
        a_uid, a_auid = self._next_ids(2)
        b_survivor, b_loser = self._next_ids(2)
        b_uid, b_auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, a_survivor, a_loser, 1, a_uid, a_auid)
                _standard_pair(cur, b_survivor, b_loser, 2, b_uid, b_auid)

            resp_a = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(a_uid, 1)))
            self.assertEqual(resp_a.status_code, 200)
            a_ids = {pid for g in resp_a.data['results']
                     for pid in [g['kept']['paper_id']] + [l['paper_id'] for l in g['losers']]}
            self.assertEqual(a_ids, {a_survivor, a_loser})
            self.assertNotIn(b_survivor, a_ids)
            self.assertNotIn(b_loser, a_ids)

            resp_b = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(b_uid, 2)))
            self.assertEqual(resp_b.status_code, 200)
            b_ids = {pid for g in resp_b.data['results']
                     for pid in [g['kept']['paper_id']] + [l['paper_id'] for l in g['losers']]}
            self.assertEqual(b_ids, {b_survivor, b_loser})
            self.assertNotIn(a_survivor, b_ids)
            self.assertNotIn(a_loser, b_ids)
            transaction.set_rollback(True)

    # 3. The strongest cross-tenant proof: two papers that WOULD union-
    # find together under detect_groups()'s fuzzy-title path (shared
    # author UserID + >=95% title similarity, dedup_papers.py:235-265) if
    # they were ever loaded into the same papers{} dict, but belong to
    # DIFFERENT tenants, must never be grouped -- because each tenant-
    # scoped call only ever loads its own tenant's ResearchPaper/Authors
    # rows in the first place, so the other tenant's row is never even
    # fetched, let alone compared. (An exact DOI/NormalizedTitle/Title
    # match can't be used for this fixture: all three carry a real,
    # global -- not per-tenant -- UNIQUE index in this schema, confirmed
    # live via pg_indexes, so two rows can never share one in the first
    # place regardless of tenant; the fuzzy path is both the only
    # constructible fixture AND the more realistic risk surface, since
    # it's reached far more often in practice than an exact collision.)
    def test_cross_tenant_fuzzy_duplicate_looking_pair_is_never_grouped(self):
        a_paper, b_paper = self._next_ids(2)
        shared_uid = self._next_ids(1)[0]
        with transaction.atomic():
            with connection.cursor() as cur:
                _insert_user(cur, shared_uid, 1)
                _insert_paper(cur, a_paper, 1, f"Cross tenant fuzzy collision paper {a_paper}", None, 2022)
                _insert_paper(cur, b_paper, 2,
                              f"Research Article Cross tenant fuzzy collision paper {a_paper}", None, 2022)
                # Same UserID linked as an author on BOTH papers, across
                # tenants -- the worst case for the authorship-overlap
                # gate, deliberately constructed to make the fuzzy match
                # as likely as possible if tenant scoping were ever
                # skipped, so a pass here is a meaningful proof.
                _insert_author(cur, a_paper, shared_uid, "Shared Author")
                _insert_author(cur, b_paper, shared_uid, "Shared Author")

            resp_a = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(shared_uid, 1)))
            self.assertEqual(resp_a.status_code, 200)
            self.assertEqual(resp_a.data['results'], [],
                              "paper_a is alone within tenant 1's own candidate pool -- the "
                              "fuzzy-matching, shared-author paper belongs to tenant 2 and must "
                              "never be fetched, let alone grouped with it")

            resp_b = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(shared_uid, 2)))
            self.assertEqual(resp_b.status_code, 200)
            self.assertEqual(resp_b.data['results'], [])
            transaction.set_rollback(True)

    # 4. Missing tenant_id fails closed with an ordinary 400, never a
    # 500 from dp.load_papers_for_tenant()'s own ValueError guard, and
    # never silently falls back to global data.
    def test_missing_tenant_id_fails_closed(self):
        resp = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(1, None)))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data.get('error'), 'missing_tenant')

        resp_zero = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(1, 0)))
        self.assertEqual(resp_zero.status_code, 400)
        self.assertEqual(resp_zero.data.get('error'), 'missing_tenant')

    # 5. An invalid (real integer, but unused) tenant_id fails SAFELY --
    # an ordinary empty result, never an error and never another
    # tenant's data; dp.load_papers_for_tenant() itself only rejects a
    # FALSY tenant_id, not merely one that currently owns zero papers.
    def test_invalid_unused_tenant_id_returns_empty_safely(self):
        resp = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(1, 999999)))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, {'count': 0, 'limit': 25, 'offset': 0, 'results': []})

    # 6. A client-supplied tenant_id in the query string can never
    # override request.user's own tenant -- the view never reads
    # request.GET for any "tenant_id" key at all (grep-confirmed), so
    # this proves the absence of that vulnerability class, not merely
    # that one specific value is ignored.
    def test_client_supplied_tenant_id_query_param_is_ignored(self):
        a_survivor, a_loser = self._next_ids(2)
        a_uid, a_auid = self._next_ids(2)
        b_survivor, b_loser = self._next_ids(2)
        b_uid, b_auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, a_survivor, a_loser, 1, a_uid, a_auid)
                _standard_pair(cur, b_survivor, b_loser, 2, b_uid, b_auid)

            # Authenticated as tenant 1, but the query string claims tenant 2.
            resp = views.list_candidates(_req(
                'GET', '/api/duplicates/candidates/?tenant_id=2', user=User(a_uid, 1)))
            self.assertEqual(resp.status_code, 200)
            ids = {pid for g in resp.data['results']
                   for pid in [g['kept']['paper_id']] + [l['paper_id'] for l in g['losers']]}
            self.assertEqual(ids, {a_survivor, a_loser}, "a client-supplied ?tenant_id= must be "
                              "completely inert -- results must still reflect request.user's own "
                              "tenant (1), never the query string's claimed tenant (2)")
            self.assertNotIn(b_survivor, ids)
            transaction.set_rollback(True)

    # 7. No global-loading fallback is reachable from the API at all:
    # dp.load_papers() (the cross-tenant CLI function) must never be
    # called by this view, and dp.load_papers_for_tenant() must be
    # called exactly once, with the real authenticated tenant_id.
    def test_api_path_never_calls_the_global_load_papers_function(self):
        a_survivor, a_loser = self._next_ids(2)
        a_uid, a_auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, a_survivor, a_loser, 1, a_uid, a_auid)

            with mock.patch.object(dp, "load_papers") as spy_global, \
                 mock.patch.object(dp, "load_papers_for_tenant", wraps=dp.load_papers_for_tenant) as spy_scoped:
                resp = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(a_uid, 1)))
                self.assertEqual(resp.status_code, 200)

            spy_global.assert_not_called()
            spy_scoped.assert_called_once()
            self.assertEqual(spy_scoped.call_args.args[1], 1, "must be called with the real tenant_id (1)")
            transaction.set_rollback(True)

    # 8. Candidate-correctness regression: the existing fuzzy-title +
    # shared-author + asymmetric-DOI profile _standard_pair() builds must
    # still be found, with the same "high" confidence and keep/loser
    # roles as before this phase -- proves Task B's SQL-level tenant
    # filter changed WHERE rows come from, never WHICH rows are grouped
    # or how confident the plan is in them.
    def test_existing_duplicate_pair_still_discovered_with_unchanged_confidence(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)

            resp = views.list_candidates(_req('GET', '/api/duplicates/candidates/', user=User(uid, 1)))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.data['count'], 1)
            group = resp.data['results'][0]
            self.assertEqual(group['confidence'], 'high')
            self.assertEqual(group['kept']['paper_id'], survivor)
            self.assertEqual([l['paper_id'] for l in group['losers']], [loser])
            transaction.set_rollback(True)

    # 9. Confidence filtering still behaves correctly when scoped to one
    # tenant -- a "review"-only filter against a pair that is genuinely
    # "high" must come back empty, never silently ignore the filter.
    def test_confidence_filter_still_applies_correctly(self):
        survivor, loser = self._next_ids(2)
        uid, auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, survivor, loser, 1, uid, auid)

            resp_high = views.list_candidates(_req(
                'GET', '/api/duplicates/candidates/?confidence=high', user=User(uid, 1)))
            self.assertEqual(resp_high.data['count'], 1)

            resp_review = views.list_candidates(_req(
                'GET', '/api/duplicates/candidates/?confidence=review', user=User(uid, 1)))
            self.assertEqual(resp_review.data['count'], 0)
            transaction.set_rollback(True)

    # 10. A tenant with zero papers at all returns an empty result
    # safely -- not a 404, not an error, not another tenant's data.
    def test_empty_tenant_returns_empty_result_safely(self):
        # 888888 is confirmed live (information_schema / a direct COUNT,
        # see the Phase 5O report) to own zero ResearchPaper rows --
        # tenants 1-5 all already have real pre-existing rows in this
        # database, so a small integer here would not actually be empty.
        empty_tenant_id = 888888
        empty_tenant_uid = self._next_ids(1)[0]
        # No persisted "Users" row needed -- list_candidates() never
        # queries "Users" by request.user.user_id, only reads
        # request.user.tenant_id directly off this plain mock object
        # (same as the missing/invalid-tenant tests above). Avoids
        # "Users"."TenantID"'s real FK-to-"Tenant" constraint, which a
        # genuinely unused tenant id like this one would otherwise violate.
        resp = views.list_candidates(_req(
            'GET', '/api/duplicates/candidates/', user=User(empty_tenant_uid, empty_tenant_id)))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, {'count': 0, 'limit': 25, 'offset': 0, 'results': []})

    # 11. Direct, unmediated proof (no view/HTTP layer in between) that
    # load_papers_for_tenant() itself never returns a row belonging to
    # any other tenant, and that it refuses a falsy tenant_id outright --
    # the exact guarantee Tasks B/E ask for at the function's own level,
    # independent of whatever the view layer does on top of it.
    def test_load_papers_for_tenant_sql_level_isolation_and_fail_closed(self):
        a_survivor, a_loser = self._next_ids(2)
        a_uid, a_auid = self._next_ids(2)
        b_survivor, b_loser = self._next_ids(2)
        b_uid, b_auid = self._next_ids(2)
        with transaction.atomic():
            with connection.cursor() as cur:
                _standard_pair(cur, a_survivor, a_loser, 1, a_uid, a_auid)
                _standard_pair(cur, b_survivor, b_loser, 2, b_uid, b_auid)

                papers = dp.load_papers_for_tenant(cur, 1)
                self.assertTrue(set(papers) & {a_survivor, a_loser},
                                  "tenant 1's own papers must be present")
                self.assertFalse(set(papers) & {b_survivor, b_loser},
                                  "tenant 2's papers must never appear in a tenant-1-scoped load")
                self.assertTrue(all(p["tenant_id"] == 1 for p in papers.values()),
                                  "every returned row's own tenant_id field must be 1")

                for bad in (None, 0, ''):
                    with self.assertRaises(ValueError):
                        dp.load_papers_for_tenant(cur, bad)
            transaction.set_rollback(True)


if __name__ == "__main__":
    unittest.main()
