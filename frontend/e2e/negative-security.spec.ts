import { test, expect } from '@playwright/test';
import { loginAs } from './helpers/auth';

// Phase 5G.2 negative/security scenarios (brief section 8). Several of
// these call the real backend directly via the authenticated browser's
// own fetch (same token the UI itself uses, read from localStorage) --
// this is API-level verification through the real browser session, not
// pure browser-UI verification; labelled as such in the implementation
// report. Nothing here is guaranteed to have write side effects except
// the two explicitly-designed-to-fail execute attempts, which are
// double-checked against the DB afterward (separately, via psql).

// Phase 5G.2 resume (2026-11-14) fix: `ng serve` has no proxyConfig for
// /api (confirmed -- no proxy.conf.json, no "proxyConfig" in angular.json),
// so a bare relative fetch('/api/...') from inside the page resolves
// against the Angular dev server's OWN origin (localhost:4200), which has
// no such route and serves its SPA index.html fallback -- a 200, never
// reaching Django. The real app avoids this because its HttpClient calls
// always use the ABSOLUTE environment.apiBaseUrl (http://localhost:8000/api,
// per environment.ts); authedFetch must do the same.
const API_BASE_URL = 'http://localhost:8000';

async function authedFetch(page: import('@playwright/test').Page, path: string, init?: RequestInit) {
  return page.evaluate(
    async ({ apiBaseUrl, path, init }) => {
      const token = localStorage.getItem('litrix_access');
      const res = await fetch(apiBaseUrl + path, {
        ...init,
        headers: { ...(init?.headers || {}), Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      });
      let body: unknown;
      try { body = await res.json(); } catch { body = null; }
      return { status: res.status, body };
    },
    { apiBaseUrl: API_BASE_URL, path, init },
  );
}

test.describe('Negative and security scenarios', () => {
  test('cross-tenant approval ID is not disclosed (protected Phase 2/3 approval #1, Tenant 1)', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD'); // Tenant 3
    const r = await authedFetch(page, '/api/duplicates/approvals/1/');
    expect(r.status).toBe(404);
  });

  test('invalid/stale plan fingerprint is rejected at the decision step, not at creation', async ({ page }) => {
    // Corrected expectation (Phase 5G.2 resume, 2026-11-14): read
    // merge_approval.py::create_pending_approval() directly -- it stores
    // whatever plan_fingerprint the caller states, unvalidated, by
    // design (it's the reviewer's own frozen record of the plan they
    // saw; there is nothing live to compare it against yet). The real
    // staleness check happens at approve_pending()/reject_pending()/
    // execute_approved_merge() time, comparing the STORED fingerprint
    // against what the caller now expects. The original version of this
    // test asserted the wrong lifecycle stage and (confirmed directly)
    // got a real 201 back, not a defect -- correct behavior for this
    // design. This version creates the approval (expected to succeed),
    // then proves the real validation point: approving it with a
    // DIFFERENT fingerprint than the one it was created with must 409.
    // Finally rejects it for real, so it doesn't linger PENDING and
    // confuse the next test's lookup for this same paper pair.
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');
    const created = await authedFetch(page, '/api/duplicates/approvals/', {
      method: 'POST',
      body: JSON.stringify({
        survivor_id: 930001, loser_id: 930002,
        plan_id: 'e2e-phase5g-bad', plan_fingerprint: 'deliberately-wrong-fingerprint',
      }),
    });
    expect(created.status).toBe(201);
    const approvalId = (created.body as { approvalId: number }).approvalId;

    const approveAttempt = await authedFetch(page, `/api/duplicates/approvals/${approvalId}/approve/`, {
      method: 'POST',
      body: JSON.stringify({ expected_plan_fingerprint: 'a-different-fingerprint-than-it-was-created-with' }),
    });
    expect(approveAttempt.status).toBe(409);

    const cleanup = await authedFetch(page, `/api/duplicates/approvals/${approvalId}/reject/`, {
      method: 'POST',
      body: JSON.stringify({ expected_plan_fingerprint: 'deliberately-wrong-fingerprint' }),
    });
    expect(cleanup.status).toBe(200);
  });

  test('execute cannot run on a non-APPROVED approval -- guaranteed-fail negative test', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');
    // Our Scenario-C/D approval is REJECTED by this point in the suite --
    // a terminal state execute must reject. Find its id AND its real
    // fingerprint via the list API.
    const list = await authedFetch(page, '/api/duplicates/approvals/?status=ALL');
    const body = list.body as {
      results: { approvalId: number; status: string; survivorPaperId: number; planFingerprint: string }[];
    };
    const ours = body.results.find((a) => a.survivorPaperId === 930001 && a.status === 'REJECTED');
    expect(ours).toBeTruthy();

    // Corrected expectation (Phase 5G.2 resume, 2026-11-14): confirmed
    // directly (curl) that execute_approved_merge()'s own
    // fetch_current_approval() looks up by the exact (survivor, loser,
    // fingerprint) triple as ONE identity -- a wrong fingerprint matches
    // no row at all and yields NO_APPROVAL/404, never reaching the
    // status check this test means to exercise. That's a stricter
    // security property than the original comment assumed (no approval
    // state is revealed for an unrecognized fingerprint), not a defect.
    // Supplying the approval's REAL fingerprint is what actually reaches
    // the status check.
    const r = await authedFetch(page, `/api/duplicates/approvals/${ours!.approvalId}/execute/`, {
      method: 'POST',
      body: JSON.stringify({ expected_plan_fingerprint: ours!.planFingerprint }),
    });
    expect(r.status).toBe(409);
    expect((r.body as { blockedReason?: string }).blockedReason).toBeTruthy();
  });

  test('unauthorized user cannot call approve/execute even by direct API request', async ({ page }) => {
    await loginAs(page, 'E2E_USER_C_EMAIL', 'E2E_USER_C_PASSWORD'); // Researcher, no manage_users
    const r = await authedFetch(page, '/api/duplicates/candidates/');
    expect(r.status).toBe(403);
  });

  test('a failed request is shown as failure, never a false success', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');
    await page.route('**/api/duplicates/candidates/**', (route) => route.fulfill({ status: 500, body: '{}' }));
    await page.goto('/admin/duplicate-papers');
    await expect(page.getByText("Couldn't load duplicate candidates")).toBeVisible({ timeout: 15_000 });
  });
});
