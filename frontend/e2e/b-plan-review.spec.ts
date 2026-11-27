import { test, expect } from '@playwright/test';
import { loginAs } from './helpers/auth';

// Scenario B -- Merge Plan Review (Phase 5G.2)
test.describe('Scenario B: merge plan review', () => {
  test('shows survivor/loser details, and route changes clear stale data', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');

    await page.goto('/admin/duplicate-papers/plan/930001/930002');
    await expect(page.getByText('Paper #930001')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText('Paper #930002')).toBeVisible();
    await expect(page.getByRole('button', { name: /Request Approval/ })).toBeVisible();

    // Navigate to a pair that doesn't exist (same component instance,
    // reactive paramMap route) -- the real Phase 5F.1 fix under test.
    await page.goto('/admin/duplicate-papers/plan/930001/999999');
    await expect(page.getByText("This pair no longer exists or isn't yours")).toBeVisible({ timeout: 15_000 });
    // The PREVIOUS pair's data must not still be visible underneath/behind it.
    await expect(page.getByText('Paper #930002')).toHaveCount(0);

    // Navigate back to the real pair -- must re-render correctly, not get
    // stuck showing the "not found" state from the previous navigation.
    await page.goto('/admin/duplicate-papers/plan/930001/930002');
    await expect(page.getByText('Paper #930001')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText('Paper #930002')).toBeVisible();
    await expect(page.getByText("This pair no longer exists or isn't yours")).toHaveCount(0);
  });

  test('cross-tenant pair is rejected, not exposed', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');
    // 930003 belongs to Tenant B; Tenant A's session must not see it.
    await page.goto('/admin/duplicate-papers/plan/930001/930003');
    await expect(page.getByText("This pair no longer exists or isn't yours")).toBeVisible({ timeout: 15_000 });
  });
});
