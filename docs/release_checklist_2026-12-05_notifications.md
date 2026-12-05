# Release 2026-12-05 — Notifications Overhaul — Deploy Checklist

Branch `notifications-overhaul`, built off `main`
(`70d8a01b2e2492c9fa720bfd4d027485c9f32868`, confirmed == the branch's
own merge-base with `main` — a **strict fast-forward**, no merge commit
needed, no conflicts possible).

```
git rev-parse main
70d8a01b2e2492c9fa720bfd4d027485c9f32868

git merge-base main notifications-overhaul
70d8a01b2e2492c9fa720bfd4d027485c9f32868   # == main's HEAD -> fast-forward confirmed

git merge-base --is-ancestor main notifications-overhaul && echo "fast-forward possible"
fast-forward possible
```

Two commits:

| Commit | Summary |
|---|---|
| `a3d84ed048da16284b74c24242fffab2c5d8c13b` | Notifications overhaul: expiry, precision, dedupe, English-only, deep links |
| `7005fc4996a88c6c7e2b79120755b042902712fd` | Recipient eligibility also requires a set password |

## 1. What changed

```
git diff --stat main...notifications-overhaul
 backend/accounts/management/commands/purge_expired_notifications.py        |  74 +++
 backend/accounts/management/commands/send_due_notifications.py            | 101 ++--
 backend/accounts/notification_helpers.py                                  |  53 +++
 backend/accounts/notification_views.py                                    |   7 +-
 backend/accounts/notifications.py                                         | 201 ++++++++
 backend/accounts/test_notifications.py                                    | 515 +++++++++++++++++++++
 backend/accounts/views.py                                                 |  22 +-
 backend/analytics/affiliation_review_notifications.py                     |  44 +-
 backend/analytics/campaign_views.py                                       |   5 +
 backend/analytics/migrations/20261205_notification_expiry.sql             |  83 ++++
 backend/analytics/migrations/20261205_notification_expiry_verify.sql      |  45 ++
 backend/analytics/my_reports_views.py                                     |  39 +-
 backend/analytics/paper_submission_notifications.py                       |  58 +--
 backend/analytics/tests/test_affiliation_review_reviewer_direct.py        |   5 +-
 backend/analytics/tests/test_notification_precision.py                    | 362 +++++++++++++++
 backend/analytics/tests/test_paper_submission_notifications.py            |  55 ++-
 frontend/src/app/core/services/notifications.service.ts                   |   7 +-
 frontend/src/app/pages/notifications/notifications.component.html        |  15 +-
 frontend/src/app/pages/notifications/notifications.component.ts          |  39 +-
 19 files changed, 1587 insertions(+), 143 deletions(-)
```

### Problem this closes

Production (TenantID 1) had 106 `Notification` rows, 103 of them legacy
Arabic `campaign_open` rows for `CampaignID 1` (archived since
2026-05-11, 99 still unread) that a user received months before they
could even log in — the notification system had no expiry concept at
all, and every write path built its own raw `INSERT`. It also fanned
campaign reminders out to researchers who had already submitted, and the
original recipient filter (`AccountStatus`) didn't match "can this user
actually log in" (`accounts.views.login()` only checks `IsActive` +
`EmailVerified` + a set `PasswordHash` — it never reads `AccountStatus`).

**What changed:**
- `Notification.ExpiresAt` (new column) + one shared `create_notification()`
  write path (`backend/accounts/notifications.py`) replacing 6 separate
  raw `INSERT INTO "Notification"` call sites. Expiry rules: campaign
  types expire at the campaign's own close/archive time (or 30 days out
  while still active, pulled forward the moment the campaign actually
  closes/archives, or the researcher submits); everything else expires
  30 days after creation. A management command,
  `purge_expired_notifications` (dry-run by default, `--apply`), deletes
  rows expired >90 days ago. **Not scheduled anywhere** — see §5.
- Every list/unread-count reader filters `ExpiresAt IS NULL OR
  ExpiresAt > NOW()` via one shared SQL fragment
  (`accounts/notification_helpers.py`), so the list and the bell count
  can never drift apart.
- Campaign reminders/finals exclude researchers whose `ReportSubmission`
  is already `'submitted'`.
- Recipient eligibility ("can receive a notification") is now **exactly**
  "can actually log in" — `IsActive = TRUE AND EmailVerified = TRUE AND
  PasswordHash IS NOT NULL` — never `AccountStatus`, confirmed by reading
  `login()` directly (and by production data: TenantID 1 has real,
  log-in-capable accounts at `AccountStatus` values `Pending`/
  `PendingProfile`, and a separate real account that's `IsActive`+
  `EmailVerified` but has no password set and genuinely cannot log in).
  One shared helper used by both `send_due_notifications.py`'s
  `_resolve_audience()` and as a defense-in-depth guard inside
  `create_notification()` itself.
- Campaign-type dedupe: a partial unique index
  (`uniq_notif_campaign_dedupe` on `(UserID, Type, campaign_id)`) plus a
  pre-insert check inside `create_notification()` that works even when
  the migration had to skip creating that index (dirty legacy data) —
  a target-less `ON CONFLICT DO NOTHING`, never one naming the index.
- Frontend: notifications now deep-link via a server-computed, validated
  `target_url` (click = mark read + navigate), `dir="auto"` on
  title/message, real `<app-icon>` per type instead of text glyphs,
  absolute-date tooltip, keyboard/touch-accessible delete button. All
  notification text is English for every type (audited every create path
  for Arabic strings — none found outside the untouched legacy rows).

## 2. Database migration — ALREADY APPLIED to production (Neon)

Applied by the user directly (not by this session) and verified against
`20261205_notification_expiry_verify.sql`'s read-only checks:

| Check | Result |
|---|---|
| Rows still `ExpiresAt IS NULL` | `0` |
| Legacy `CampaignID 1` `campaign_open` rows | `103`, all expired (`campaign1_all_expired = true`) |
| Rows still visible (not yet expired) | `1` |
| `idx_notif_user_expiry` | present |
| `uniq_notif_campaign_dedupe` | present (no legacy duplicate groups — the index was created, not skipped) |

Files: `backend/analytics/migrations/20261205_notification_expiry.sql`
(the migration, wrapped in `BEGIN; ... COMMIT;`, idempotent — every
statement is `IF NOT EXISTS`/`ExpiresAt IS NULL`-guarded) and
`20261205_notification_expiry_verify.sql` (the 5 read-only queries
above). No further DB step is needed before pushing code — **DB came
first, by design**, so the new `ExpiresAt`-aware code paths never had to
run against a column that didn't exist yet, and the old code (pre-this-
release) ran unaffected against the new nullable column in the interim
(see §4 — additive, backward-compatible).

## 3. Render environment variables

None new.

## 4. Checks run (local only — never production/Neon)

| Check | Result |
|---|---|
| `git status` before each commit | Only that round's intended files; pre-existing unrelated untracked WIP left untouched |
| 0 CR bytes in every new/changed file, every commit | Confirmed |
| `git diff --check`, every commit | Clean |
| `main` == branch's merge-base | `70d8a01` — fast-forward confirmed |

### Backend tests (real local DB `::1:5433/litrix_mt_test`, never Neon)

| Suite | Result |
|---|---|
| `accounts/test_notifications.py` (new — `create_notification()`, expiry rules, dedupe-without-the-index, eligibility incl. the `PasswordHash`-NULL case, `purge_expired_notifications`) | 12/12 |
| `analytics/tests/test_notification_precision.py` (new — submitted-researcher exclusion, eligibility ignoring `AccountStatus`, campaign close/archive/submit expiry) | 5/5 |
| `analytics/tests/test_paper_submission_notifications.py` (regression + new Test 7: approval expires the reviewer's "needs review" notice) | 7/7 |
| `analytics/tests/test_affiliation_review_reviewer_direct.py` (regression) | 12/12 |
| `analytics/tests/test_approve_paper_submissions_permission.py` / `test_paper_submission_reviewer_queue.py` / `test_paper_submission_claim_and_author_position.py` (regression) | all pass |
| `accounts/test_sync_views_auto_verify.py` / `test_affiliation_verifier.py` (regression, unrelated code path) | all pass |

### Frontend

`tsc -p tsconfig.app.json --noEmit` — clean.

## 5. Deploy order

1. **Database — already done** (§2). This was deliberately sequenced
   first: the new column is additive (`ALTER TABLE ... ADD COLUMN IF NOT
   EXISTS`, nullable), so the *old* code already running in production
   was unaffected by its presence while this release's code finished
   rolling out.
2. **Push** — fast-forward `main` to this branch and push (exact commands
   below), once given the go-ahead.
3. **Confirm Render (backend) and Vercel (frontend) both redeploy** from
   the new `main` (auto-build, per `CLAUDE.md`).
4. **Smoke test** — see below.

`send_due_notifications` and the new `purge_expired_notifications` are
**not scheduled anywhere in the repo** (confirmed: neither appears in
`render.yaml` or `backend/Procfile`). Proposed, not created: a **Render
Cron Job** running each on its own schedule (e.g. `send_due_notifications`
hourly or daily depending on how time-sensitive campaign reminders need
to be; `purge_expired_notifications --apply` weekly). No scheduling
config is part of this release.

## 6. Post-deploy smoke test

(To be run in the browser once Render + Vercel finish building.)

- `/notifications`: the old Arabic campaign notification is gone (expired
  by the already-applied migration); unread count in the bell equals the
  page's own unread count.
- The welcome notification (`invitation_accepted`/`registration_approved`)
  shows a real icon (not a text glyph), an absolute date on hover, and
  clicking it navigates (or stays on the page, for types with no
  `target_url`) without a console error.
- Render logs: no errors from `list_notifications`.

## 7. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous
deploy (commit `70d8a01b2e2492c9fa720bfd4d027485c9f32868`), and the
equivalent on Vercel for the frontend.

The `ExpiresAt` column is **additive and harmless to the old code**: it
only adds a nullable column and two indexes, and the old code never
references `ExpiresAt` at all, so a code-only rollback needs no matching
DB rollback — the column simply sits unused until/unless this release is
re-deployed. No data is deleted by the migration (the 103 legacy rows are
left exactly as they were, now expired/hidden — not removed).

**Fallback (git-level, if this branch is merged into `main` and then
needs reverting):**
```bash
git revert 7005fc4996a88c6c7e2b79120755b042902712fd   # password-eligibility fix
git revert a3d84ed048da16284b74c24242fffab2c5d8c13b   # the overhaul itself
```
(Revert in reverse commit order. This branch fast-forwards onto `main` —
a plain `merge --ff-only`, not a merge commit — so no `-m 1` mainline
flag is needed.)

## 8. Push commands (run only after explicit approval)

```bash
git push origin notifications-overhaul
git checkout main
git merge --ff-only notifications-overhaul
git push origin main
```

Then report, per the standing convention:
```bash
git log --oneline -5 main
git rev-parse main origin/main
git status --short
```
