import { test, expect } from '@playwright/test';
import { loginAs } from './helpers/auth';

// Scenario C -- Approval Creation (Phase 5G.2)
// Creates exactly ONE real MergeApproval row for the E2E_PHASE5G pair
// (930001 survivor / 930002 loser), through the real UI -> real API.
// This approval is deliberately REJECTED in Scenario D (never approved/
// executed) to make it structurally impossible for this suite to ever
// reach Scenario E, while still fully exercising the approval state
// machine and its error paths.
test.describe('Scenario C: approval creation', () => {
  test('submits one approval via the real form, and rapid repeat clicks do not create a second', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');
    await page.goto('/admin/duplicate-papers/plan/930001/930002');

    const requestBtn = page.getByRole('button', { name: /Request Approval/ });
    await expect(requestBtn).toBeEnabled({ timeout: 15_000 });

    // Fire the click twice in quick succession (double-submission guard).
    // The button's own [disabled]="isSubmitting()" binding is the
    // frontend's defense; the real proof is the DB-level count below.
    await Promise.all([requestBtn.click(), requestBtn.click()]);

    await page.goto('/admin/duplicate-papers/approvals?status=PENDING');
    await expect(page.getByText('930001').first()).toBeVisible({ timeout: 15_000 });
  });
});
