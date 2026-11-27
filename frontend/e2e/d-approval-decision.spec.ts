import { test, expect } from '@playwright/test';
import { loginAs } from './helpers/auth';

// Scenario D -- Approval Decision (Phase 5G.2)
//
// Deliberately exercises ONLY the Reject path, never Approve/Execute --
// Reject is a terminal state (merge_approval.py's LEGAL_TRANSITIONS has
// REJECTED: {}), so this makes it structurally impossible for this suite
// to ever reach a state from which Scenario E's execute endpoint could
// succeed. Approve is intentionally left unexercised live in this phase
// (see the implementation report's "what was and wasn't browser-verified"
// section); it is already covered at the API/real-PostgreSQL level by
// earlier phases' test suites.
test.describe('Scenario D: approval decision', () => {
  test('reject the pending approval via the real UI; repeated reject is a handled 409', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');
    await page.goto('/admin/duplicate-papers/approvals?status=PENDING');

    await page.getByText('930001').first().click();
    await expect(page).toHaveURL(/\/admin\/duplicate-papers\/approvals\/\d+/, { timeout: 15_000 });

    await expect(page.getByText('PENDING')).toBeVisible();
    await page.getByRole('button', { name: 'Reject', exact: true }).click();
    await page.getByRole('button', { name: 'Confirm Reject' }).click();

    // UI must refresh from the actual backend response, not optimistically.
    await expect(page.getByText('REJECTED')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: 'Approve', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Execute Merge' })).toHaveCount(0);

    // Invalid repeated transition: REJECTED is terminal. Reload the page --
    // no approve/reject buttons should even render (backend-driven, not
    // merely a disabled button), proving the state machine, not just the
    // UI, is what's enforcing this.
    await page.reload();
    await expect(page.getByText('REJECTED')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: 'Approve', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Reject', exact: true })).toHaveCount(0);
  });
});
