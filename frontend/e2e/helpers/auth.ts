import { Page, expect } from '@playwright/test';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as crypto from 'crypto';

/**
 * Logs in through the REAL Angular login form (never bypasses route
 * guards or injects a token directly) using credentials passed via
 * environment variables only. No credential is ever hardcoded here or
 * written to any file in this repository -- see
 * backend/reports/phase_5g_browser_e2e_results.md for how they were
 * generated and where they're kept (outside the repo).
 *
 * Caches the real login response per credential pair on disk, OUTSIDE
 * this repository (the OS temp directory), for the lifetime of this
 * Playwright run. The backend throttles anonymous login attempts
 * (auth_anon: 5/min, litrix_backend/settings.py) -- this suite calls
 * loginAs() far more than 5 times total across several spec files, and
 * Playwright does not guarantee a single Node process (and therefore not
 * a single in-memory cache) across different test FILES even with
 * workers: 1 -- confirmed directly: an in-memory Map cache stopped a
 * cross-file reuse from working (Phase 5G.2 resume, 2026-11-14), while a
 * same-file reuse worked fine. A plain JSON file on disk survives that
 * boundary reliably. The real form flow is still exercised once per
 * distinct identity (the first call across the whole run); every later
 * call for that same identity replays the exact tokens/user object the
 * real /login response already returned, writing them into this fresh
 * page's localStorage -- same storage shape AuthService.persistSession()
 * itself writes, nothing invented. The cache file holds live session
 * tokens, not the account password, but is still kept out of the repo
 * and the OS temp dir as a matter of hygiene.
 */
const CACHE_FILE = path.join(os.tmpdir(), 'litrix-e2e-session-cache.json');

type CachedSession = { access: string; refresh: string; user: unknown };

function readCache(): Record<string, CachedSession> {
  try {
    return JSON.parse(fs.readFileSync(CACHE_FILE, 'utf-8'));
  } catch {
    return {};
  }
}

function writeCacheEntry(email: string, session: CachedSession) {
  const all = readCache();
  all[email] = session;
  fs.writeFileSync(CACHE_FILE, JSON.stringify(all), 'utf-8');
}

export async function loginAs(page: Page, emailEnvVar: string, passwordEnvVar: string) {
  const email = process.env[emailEnvVar];
  const password = process.env[passwordEnvVar];
  if (!email || !password) {
    throw new Error(
      `Missing E2E credential env vars ${emailEnvVar}/${passwordEnvVar} -- ` +
      `refusing to fall back to any hardcoded or default value.`,
    );
  }

  const cached = readCache()[email];
  if (cached) {
    // Establish the app's origin first (localStorage is origin-scoped),
    // then replay the cached session and land on the authenticated shell.
    await page.goto('/welcome');
    await page.evaluate((session) => {
      localStorage.setItem('litrix_access', session.access);
      localStorage.setItem('litrix_refresh', session.refresh);
      localStorage.setItem('litrix_user', JSON.stringify(session.user));
    }, cached);
    await page.goto('/');
    await expect(page).not.toHaveURL(/\/(login|welcome)(\?|$)/, { timeout: 10_000 });
    return;
  }

  await page.goto('/login');
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.url().includes('/api/auth/login/') && r.request().method() === 'POST',
    ),
    page.locator('input[type="email"]').fill(email).then(() =>
      page.locator('input[type="password"]').fill(password),
    ).then(() => page.getByRole('button', { name: 'Sign In' }).click()),
  ]);
  // Successful login redirects away from /login into the authenticated shell.
  await expect(page).not.toHaveURL(/\/login$/, { timeout: 10_000 });

  if (response.ok()) {
    const body = (await response.json()) as CachedSession;
    writeCacheEntry(email, body);
  }
}

/** Call once from a global setup/teardown if a clean slate is ever needed
 * mid-run; not wired into any config hook today (not required by this
 * phase) -- kept for whoever maintains this suite next. */
export function clearSessionCache() {
  try { fs.unlinkSync(CACHE_FILE); } catch { /* ignore if absent */ }
}
