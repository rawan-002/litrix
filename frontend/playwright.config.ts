import { defineConfig, devices } from '@playwright/test';

// Phase 5G.2 E2E config. Deliberately hardcoded, literal local URLs -- no
// env-var override and no fallback path exists that could ever resolve to
// a production host. These tests assume the Django/Angular dev servers
// are already running locally (started by the operator per the Phase 5G
// isolation procedure in backend/reports/phase_5g_browser_e2e_results.md);
// this config does NOT start them itself, so there is no risk of it
// accidentally launching a server against a misconfigured DATABASE_URL.
export default defineConfig({
  testDir: './e2e',
  fullyParallel: false,
  workers: 1, // Scenarios C/D/negative-security share one real approval row created by C; must run single-worker, in file order (a < b < c < d < negative-security).
  retries: 0,
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'e2e-report' }]],
  use: {
    baseURL: 'http://localhost:4200',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    video: 'off',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
  ],
});
