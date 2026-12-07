# Release 2026-12-07 — "Add Paper by DOI" Deploy Checklist

Branch `add-paper-by-doi`, built off `origin/main`
(`8a8bfb56602d19f2b03208174f76e65ce807a8d4` — confirmed == the branch's own
merge-base with `origin/main`, a **strict fast-forward**, no merge commit
needed, no conflicts possible).

```
git merge-base origin/main add-paper-by-doi
8a8bfb56602d19f2b03208174f76e65ce807a8d4   # == origin/main's HEAD -> fast-forward confirmed

git merge-base --is-ancestor origin/main add-paper-by-doi && echo "fast-forward possible"
fast-forward possible
```

Two commits:

| Commit | Summary |
|---|---|
| `da87e8e` | Phase 3.3 frontend — Add paper by DOI (researcher UI + reviewer queue): researcher "Add paper by DOI" dialog + My submissions list on the profile page; `/admin/paper-submissions` queue + detail pages gated by `approve_paper_submissions`; two small backend touches (reviewer-only `researcherName` enrichment, the submission-created notification's deep link); 5 frontend spec files + 1 backend smoke test |
| `fd2dedf` | Security fix — stop httpx from logging the OpenAlex `api_key`/`mailto` at INFO (see §1b below) |

## 1. What changes in production

```
git diff --stat origin/main...add-paper-by-doi
 backend/affiliation_verifier.py                                           |  32 +-
 backend/analytics/paper_submission_notifications.py                      |  14 +-
 backend/analytics/paper_submission_views.py                              |  35 ++
 backend/analytics/tests/test_paper_submission_frontend_contract.py       | 434 +++++++++++
 backend/citations/openalex_client.py                                     |  13 +
 backend/citations/per_paper.py                                           |   8 +
 backend/citations/test_openalex_logging_redaction.py                     | 116 +++
 frontend/src/app/app.routes.ts                                           |  19 +
 frontend/.../add-paper-by-doi/add-paper-by-doi-dialog.component.{html,ts,spec.ts}  | 698 +++
 frontend/.../my-submissions-list/my-submissions-list.component.{html,ts,spec.ts}   | 243 +++
 frontend/.../researcher-profile/researcher-profile.component.{html,ts}   |  88 +-
 frontend/.../core/paper-submission/*.{ts,spec.ts}                        | 372 +++
 frontend/.../admin/paper-submissions/paper-submission-detail.component.{html,ts,spec.ts}   | 459 +++
 frontend/.../admin/paper-submissions/paper-submissions-queue.component.{html,ts,spec.ts}   | 300 +++
 frontend/src/app/shared/layout/layout.component.ts                       |   9 +
 27 files changed, 2801 insertions(+), 39 deletions(-)
```

No migration files touched (confirmed below). No `.env` touched. Never
connected to production/Neon at any point while building this.

### 1a. Feature — Add Paper by DOI

**Researcher side** (own profile only — `ResearcherProfileComponent`,
gated to viewing your own profile):
- "Add paper by DOI" dialog: checks the DOI, fetches metadata (CrossRef/
  OpenAlex via the existing `/api/paper-metadata/jobs/` job), lets the
  researcher pick their author position (or "I'm not in this list"), and
  submits via `/api/paper-submissions/`. Handles the NEW-paper vs
  claim-an-existing-paper cases, polling for a slow metadata job, and every
  documented error code (blocked vs retryable).
- "My submissions" list: shows status, and lazily fetches the rejection
  reason for rejected rows.

**Reviewer side** (new routes, gated by `approve_paper_submissions` —
reused rather than a new permission, since `resolve_reviewer()` only ever
resolves a Dean/HoD and both roles already hold it):
- `/admin/paper-submissions` — Active/History queue.
- `/admin/paper-submissions/:id` — detail page with Approve/Reject.
- Nav entry in the sidebar, same gating.

**Two small backend touches** (both reviewer-side only, additive):
- `paper_submission_views.py`: batch-enriches list/detail responses with
  `researcherUserId`/`researcherName` for `role=reviewer` (never for
  `role=researcher` — the existing `_hide_reviewer_identity` isolation is
  untouched).
- `paper_submission_notifications.py`: `notify_new_submission()` now sets
  `target_url=f"/admin/paper-submissions/{submission_id}"` instead of
  leaving it `None` — the notification bell's "new submission" entry now
  actually opens the review page.

**Bug found and fixed during testing** (not shipped, caught before this
release): the detail page's `approve()` originally set the success-banner
signal *before* reloading the submission, but `load()` unconditionally
clears that signal at its own start — the banner would have flashed and
vanished immediately. Fixed by reordering (reload first, then set the
banner).

### 1b. Security fix — OpenAlex key/email could leak into logs

Requested separately before push, same branch. `affiliation_verifier.py`
called `logging.basicConfig(level=INFO)` at **module import time**, not
just under its own CLI entry point. Since it's imported in-process by
`researcher_views.py`'s `openalex-live-affiliation-check` test endpoint
(and lazily by `scrapers/manual.py`), merely importing it silently turned
on INFO-level logging for every third-party logger in that same process,
for the rest of its lifetime — including httpx, whose default INFO
request-log line embeds the full request URL. `citations/
openalex_client.py`'s `OpenAlexClient` (used by `refresh_hybrid.py`,
`scholar.py`, `orcid.py`, `manual.py`) and `citations/per_paper.py` both
put `api_key`/`mailto` into that URL's query string — so once triggered,
this could leak the OpenAlex key and the contact email into whatever
captures that process's stdout/stderr: Render's live log stream for the
web process, or a `SyncJob.Metadata` stdout/stderr tail for a pipeline
subprocess.

This is exactly the kind of issue this release's own exposure made worth
closing now: `affiliation_verifier.py` already runs automatically on
**every DOI-submission approval** (Phase 3.6's auto-verify trigger), a
path every researcher using this new feature now exercises indirectly.

**Fix:**
- Moved `affiliation_verifier.py`'s `basicConfig()` into `main()` —
  importing the module now has no logging side effect at all; only a real
  `python affiliation_verifier.py ...` CLI run enables it.
- Pinned the `"httpx"`/`"httpcore"` loggers to `WARNING` at import, in
  both `citations/openalex_client.py` and `citations/per_paper.py` — so
  the key/email can never be logged regardless of what the root logger is
  later configured to (defense in depth, independent of the fix above).
- New `citations/test_openalex_logging_redaction.py` (4 tests): proves
  both of the above, including a mocked request made with root logging
  forced to INFO that never emits the key, the email, or even an
  `"HTTP Request: ..."` line.
- **Audited** other places that could echo a full OpenAlex URL
  (`ImportRun.ErrorSummary`, `SyncJob.Metadata`, JSONL reports):
  `OpenAlexClient._get()` and `per_paper.py`'s `openalex_get()` already
  swallow every request exception internally without logging or
  re-raising it, so no URL reaches those paths today regardless of this
  fix. `affiliation_institution_crosscheck.py`'s own OpenAlex calls
  already redact the key from exception/response text via its existing
  `_redact()` helper — no change needed there.

### 1c. Pre-existing test failure investigated (not fixed — not a production bug)

`backend/analytics/test_paper_submission_api.py` fails the same way with
or without this branch's changes (confirmed via `git stash`): two of its
six tests —

| Test | Symptom |
|---|---|
| `test_job_not_found_returns_404` | **ERROR**: `psycopg2.errors.ForeignKeyViolation` — insert on `"ImportRun"` violates `ImportRun_TenantID_fkey` (`TenantID=101` not in `"Tenant"`) |
| `test_approve_by_non_reviewer_returns_403` | **FAIL**: `404 != 403` |

**Root cause (confirmed by reading the actual view code, not guessed):**
this file's own docstring says it was written to run against a **fully
mocked** `django.db.connection` (`patch('django.db.connection', ...)`) and
was "NOT RUN in this phase's sandbox... correctness against the real view
code is unverified by execution." It has a real, previously-undetected
test-authoring bug: `analytics/paper_submission_views.py` does
`from django.db import connection` at its own module's top level (line
55), which binds a local `connection` name into that module's namespace
**at import time**. Patching the attribute `django.db.connection` later
has no effect on that already-bound local reference — classic "patch
where it's used, not where it's defined." As a result, both tests
silently fall through to a **real** database connection instead of the
scripted fake:
- `test_job_not_found_returns_404` hits `_create_submission()`'s call to
  `import_provenance.create_and_commit_import_run()`, which performs a
  real `INSERT INTO "ImportRun"` with the test's made-up `TenantID=101` —
  raising an uncaught FK violation (shown as a test ERROR, not a graceful
  404) because this local/dev database has no `Tenant` row with that id.
- `test_approve_by_non_reviewer_returns_403` reaches a real
  `_lock_submission_for_tenant()` query for a submission that doesn't
  really exist (id `900`, tenant `101`), which legitimately returns
  "not found" (404) *before* the code ever reaches the permission check
  that would have returned 403 against the test's intended fake row.

**Is this a real bug in the live `/api/paper-submissions/` endpoints this
frontend now exposes to every researcher? No.** Authenticated production
users always have a real `Tenant` row (enforced at account creation), so
the FK-violation path is unreachable in practice — it's purely an
artifact of this test file's made-up `TenantID=101` meeting a database
that has no such tenant. The 403-vs-404 mismatch is the same
mock-patching bug, not a permission-check defect in `approve_submission()`
itself (its real permission check is exercised and passes elsewhere, e.g.
`analytics/tests/test_approve_paper_submissions_permission.py`).

**Not fixed in this release**, per the instruction to fix only a real
production bug. Left as a known issue; the one-line fix, if wanted later,
is to patch `'analytics.paper_submission_views.connection'` (where it's
actually looked up) instead of `'django.db.connection'`.

## 2. Database migration

**None.** Confirmed by diffing the branch against `origin/main` for
`backend/migrations/` and `backend/analytics/migrations/` — zero files
touched.

## 3. Render environment variables

None new. `OPENALEX_API_KEY` (already set) is read exactly as before —
this release only changes where/whether its value can be *logged*, never
how it's obtained or used.

## 4. Checks run (local only — never production/Neon)

| Check | Result |
|---|---|
| `git status` before each commit | Only that round's intended files staged; the large pre-existing unrelated untracked pile in the working tree left untouched |
| LF-only (no CR bytes) across every file in the branch diff | Confirmed, 27/27 files |
| `origin/main` == branch's merge-base | `8a8bfb5` — fast-forward confirmed |
| Migration files touched | **Zero** (see §2) |
| `python manage.py check` | 0 issues |

### Backend tests (mocked + local `::1:5433/litrix_mt_test`, never Neon)

| Suite | Result |
|---|---|
| `analytics/tests/test_paper_submission_frontend_contract.py` (new, Phase 3.3 smoke test) | 4/4, row counts restored |
| `citations/test_openalex_logging_redaction.py` (new, security fix) | 4/4 |
| `citations/test_openalex_budget_cap.py` (regression — shares `openalex_client.py`) | 8/8 |
| `analytics/tests/test_manual_auto_verify_trigger.py` (regression — imports `affiliation_verifier`) | 6/6 |
| `analytics/tests/test_import_provenance_manual_scrape.py` (regression — lazily imports `affiliation_verifier`) | 17/17, row counts restored |
| `analytics/test_paper_submission_api.py` | 4/6 — 2 failures **pre-existing and unrelated**, confirmed via `git stash` and fully explained in §1c; not caused by this branch |

### Frontend

| Check | Result |
|---|---|
| `npm run build` | Clean (only pre-existing, unrelated SCSS budget warnings on `welcome`/`network` pages) |
| `npx ng test --watch=false` | 131/132 passed — the 1 failure is `app.spec.ts`'s default Angular-scaffold title check, confirmed pre-existing and unrelated via `git stash` |

## 5. Deploy order

1. **No migration step** — see §2.
2. **Push** — fast-forward `main` to this branch and push (exact commands
   in §7), once you give the go-ahead.
3. **Confirm Render (backend) and Vercel (frontend) both redeploy** from
   the new `main` (auto-build, per `CLAUDE.md`).
4. **Smoke test** (as requested):
   - As a researcher, open your own profile, use "Add paper by DOI" with a
     real DOI, confirm it appears in "My submissions" with a sensible
     status.
   - As a reviewer/approver (holds `approve_paper_submissions`), open
     `/admin/paper-submissions`, find that submission in the Active tab,
     open its detail page, and **Approve** it.
   - Confirm the submitting researcher's notification bell entry for this
     submission's creation deep-links to `/admin/paper-submissions/<id>`
     and actually opens the detail page (this was previously a dead link
     — `target_url` was `None`).
   - Check Render's live logs for the backend service immediately after
     the approval (which triggers `affiliation_verifier.py`'s auto-verify
     subprocess) and confirm no line contains `api_key=` or the OpenAlex
     contact email — i.e. no `HTTP Request: GET https://api.openalex.org/...`
     line appears at all.

## 6. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous
deploy (commit `8a8bfb56602d19f2b03208174f76e65ce807a8d4`); same for
Vercel on the frontend side.

No migration to reconcile (§2) — rolling the code back is a complete,
clean rollback.

**Fallback (git-level, if this branch is merged into `main` and then
needs reverting):**
```bash
git revert fd2dedf   # security fix
git revert da87e8e   # Phase 3.3 frontend feature
```
(Revert in reverse commit order. This branch fast-forwards onto `main` —
a plain `merge --ff-only`, not a merge commit — so no `-m 1` mainline flag
is needed.)

## 7. Push commands (wait for explicit approval before running)

```bash
git checkout main
git merge --ff-only add-paper-by-doi
git push origin main
```

Then report, per the standing convention:
```bash
git rev-parse main origin/main
git status --short
```
