import { test, expect } from '@playwright/test';
import { loginAs } from './helpers/auth';

// Scenario A -- Duplicate Candidates (Phase 5G.2)
test.describe('Scenario A: duplicate candidates', () => {
  test('authenticated admin can load candidates, filter, and open a pair', async ({ page }) => {
    await loginAs(page, 'E2E_USER_A_EMAIL', 'E2E_USER_A_PASSWORD');

    await page.goto('/admin/duplicate-papers');
    await expect(page.getByRole('heading', { name: 'Duplicate Paper Candidates' })).toBeVisible();

    // Loading state resolves to either results or the empty state -- never
    // an indefinite spinner.
    await expect(page.getByText('Loading...')).toHaveCount(0, { timeout: 15_000 });

    // Confidence filter: switching to "High confidence" must not error.
    await page.getByRole('button', { name: 'High confidence' }).click();
    await expect(page.getByText("Couldn't load duplicate candidates")).toHaveCount(0);

    await page.getByRole('button', { name: 'All' }).click();

    // Our synthetic E2E pair (930001 keep / 930002 loser, "Research Article"
    // prefix match) must appear as a high-confidence candidate.
    const row = page.locator('div').filter({ hasText: 'E2E_PHASE5G Optimal Deep Learning Model' }).first();
    await expect(row).toBeVisible({ timeout: 15_000 });

    await page.getByRole('button', { name: 'Review merge plan' }).first().click();
    await expect(page).toHaveURL(/\/admin\/duplicate-papers\/plan\/\d+\/\d+/);
  });

  test('unauthorized user cannot see the admin nav entry or load the page', async ({ page }) => {
    await loginAs(page, 'E2E_USER_C_EMAIL', 'E2E_USER_C_PASSWORD');
    await expect(page.getByRole('link', { name: 'Duplicate Papers' })).toHaveCount(0);

    // Direct URL access despite hidden navigation -- route guard must still
    // block it; the backend remains authoritative either way.
    await page.goto('/admin/duplicate-papers');
    await expect(page).not.toHaveURL(/\/admin\/duplicate-papers$/, { timeout: 10_000 });
  });

  test('unauthenticated access redirects to welcome, not into the page', async ({ page }) => {
    // Auth tokens live in localStorage (litrix_access/litrix_refresh/
    // litrix_user), not cookies -- confirmed by reading auth.service.ts.
    // Corrected expectation (Phase 5G.2 resume): authGuard (core/guards/
    // auth.guard.ts) sends a signed-out visitor to /welcome?returnUrl=...,
    // never to /login directly -- confirmed by reading the real guard.
    // The original assertion here was simply wrong about this app's
    // actual redirect target, not a defect in the app.
    await page.goto('/login'); // establish origin before touching storage
    await page.evaluate(() => localStorage.clear());
    await page.goto('/admin/duplicate-papers');
    await expect(page).toHaveURL(/\/welcome\?returnUrl=/, { timeout: 10_000 });
  });
});
