# Release 2026-11-29 — Deploy Checklist

Branch `rel-2026-11-29`, built off `main` (`83daa77c248064880c4399540d91001a4c0e504e`, the currently-deployed commit). Contains, via two clean `--no-ff` merges with **zero conflicts**:

1. `doi-submission-backend` (merge `478b56f`) — Phase 3.3 Slices 1–4: DOI-submission review/approval backend (permission, claim flow, inline metadata processing, reviewer queue, notifications).
2. `frontend-manual-entry-duplicates` (merge `3a2b0ab`, single commit `b6cd703`) — new Manual Paper Entry + Duplicate Papers admin UI, Playwright e2e coverage, and a full conversion of `app.routes.ts` to lazy-loaded routes.

## 1. What changes in production

```
git diff --stat main..rel-2026-11-29
 56 files changed, 8412 insertions(+), 243 deletions(-)
```

**Backend (DOI-submission workflow, Phase 3.3 Slices 1–4):**
- `approve_paper_submissions` permission: lets a holder approve/reject ANY submission in their tenant, not just the one resolved reviewer; also the only way out of `REVIEWER_UNASSIGNED`.
- `PaperSubmissionReview.DecisionCapacity` (`REVIEWER` | `PERMISSION`) records which capacity a decision was made in.
- CLAIM flow: a submission is now `NEW` (DOI unknown — approval creates a `ResearchPaper`) or `CLAIM` (DOI already belongs to an existing paper, anywhere — approval only links the researcher into that paper's `Authors`, via `ClaimedAuthorID`). `ResearcherAuthorOrder` (NEW-only) / `ClaimedAuthorID` (CLAIM-only) let the researcher say where they are in the author list, or that they're missing from it.
- Inline metadata processing: `create_job`/`get_job` now process a due QUEUED job inline (claim → provider call outside any transaction → complete), so the client gets the result without waiting on the periodic worker; the worker (`process_paper_metadata_jobs.py`) is unchanged and still runs independently.
- Reviewer queue: `GET /api/paper-submissions/?role=reviewer` for a permission holder now returns ALL active submissions tenant-wide (not just their own resolved ones); the researcher's own list/detail view never exposes the reviewer's identity.
- Provider fallback fix: CrossRef/OpenAlex lookups now fail independently — one provider's timeout/5xx/429 no longer discards the other's good data or blocks a valid DOI from resolving; NOT_FOUND is terminal only when *every* provider answered definitively.
- In-app notifications: submitting a paper notifies the resolved reviewer + all `approve_paper_submissions` holders in the tenant (never the submitter); a decision notifies only the submitting researcher (with the reason, on rejection) and never reveals the reviewer's identity. Written after the main transaction commits, best-effort — a notification failure never fails or rolls back the submission/decision.
- Small fix: the Retry-After-derived retry delay is now clamped to `[1, 900]` seconds, same cap as ordinary backoff.

**Frontend (new admin pages, unrelated to the DOI-submission feature above — no UI for that yet):**
- **Add Paper** (`/admin/papers/new`, gated by `trigger_sync`) — manual paper entry form.
- **Duplicate Papers** (`/admin/duplicate-papers*`, gated by `manage_users`) — candidate discovery, merge-plan review, and an approvals list/detail flow for duplicate-paper merges.
- **Every route in `app.routes.ts` is now lazy-loaded** (`loadComponent` instead of eager `component`) — not just the two new pages. First visit now only pays for the page it lands on, instead of all ~25 pages (plus Chart.js/d3) bundled into one eager chunk. Purely a bundling change; no route path, guard, or behavior changed for any existing page.
- Playwright e2e scaffolding (`frontend/e2e/`, `playwright.config.ts`, `@playwright/test` devDependency) — test-only, not run as part of this checklist (see §3).

## 2. Production migrations — ALREADY APPLIED on Neon

The user applied all of the following directly on Neon, in one transaction, before this release branch was built, and verified the result:

| Migration file | What it does |
|---|---|
| `20261201_approve_paper_submissions_permission.sql` | Grants `approve_paper_submissions` to Admin(1), Dean(2), HoD(3), Researcher/Super Admin(431) in tenant 1. Deliberately not granted to plain Researcher(4). |
| `20261201_paper_submission_review_capacity.sql` | Adds `PaperSubmissionReview.DecisionCapacity` (default `'REVIEWER'`, CHECK `IN ('REVIEWER','PERMISSION')`) + `idx_paper_submission_tenant_status` on `PaperSubmission`. |
| `20261202_paper_submission_claim_and_author_order.sql` | Adds `PaperSubmission.SubmissionType`/`ExistingPaperID`/`ResearcherAuthorOrder`/`ClaimedAuthorID`, `chk_submission_type_fields`, re-scopes `uq_paper_submission_active_doi` to `SubmissionType='NEW'` only, adds `uq_paper_submission_active_claim` for CLAIM. Applied as one `BEGIN`/`COMMIT` block. |

All three are **additive** (new nullable/defaulted columns, new indexes/constraints, new permission grants) — the schema stays fully compatible with the code currently running in production (pre-this-release), which is exactly why rollback (§5) needs no down-migration.

No other migration is part of this release. This checklist does not re-verify the Neon state — that was done by the user directly, outside this session, which never connects to production or Neon.

## 3. Checks run (local, against `::1:5433/litrix_mt_test` only — never production/Neon)

| Check | Result |
|---|---|
| `git status` before starting | Clean — no tracked changes (only pre-existing untracked scratch/report files, unrelated to this release) |
| Merge `doi-submission-backend` → `rel-2026-11-29` | Clean, no conflicts |
| Merge `frontend-manual-entry-duplicates` → `rel-2026-11-29` | Clean, no conflicts |
| `git status` after both merges | Clean |
| 0 CR bytes in every changed blob vs `main` (56 files) | 0 files with CR bytes |
| `py_compile` on every changed `.py` file (21 files) | All OK |
| `python manage.py check` (`DJANGO_DEBUG=true` + dummy `DATABASE_URL`) | `System check identified no issues (0 silenced)` |
| `npm run build` (frontend, production config) | Succeeded — only pre-existing SCSS `darken()`-deprecation and two component style-budget warnings (unrelated to this release's files), zero errors |

### Backend test suites (all against `::1:5433/litrix_mt_test`; `DJANGO_SETTINGS_MODULE=litrix_backend.settings_local_test` set wherever `dedup_papers` is imported, directly or transitively through `paper_submission_service.py`)

| Suite | Result |
|---|---|
| Phase 3.3 Slice 1 — permission (`tests/test_approve_paper_submissions_permission.py`) | PASS |
| Phase 3.3 Slice 2 — claim/author position (`tests/test_paper_submission_claim_and_author_position.py`) | PASS |
| Phase 3.3 Slice 3 — inline processing (`tests/test_paper_metadata_inline_processing.py`) | PASS |
| Phase 3.3 Slice 3 — reviewer queue (`tests/test_paper_submission_reviewer_queue.py`) | PASS |
| Phase 3.3 Slice 4 — notifications (`tests/test_paper_submission_notifications.py`) | PASS |
| Slice 4 DOI-submission provenance suite (`tests/test_import_provenance_doi_submission.py`) | PASS |
| `test_paper_submission_service.py` | PASS — 28/28 |
| `test_paper_metadata_job_queue.py` | PASS — 38/38 |
| `lookups/test_doi_metadata.py` | PASS — 25/25 |
| Phase 3.2 Slice 1 — manual entry provenance (`tests/test_import_provenance_manual_entry.py`) | PASS |
| Phase 3.2 Slice 2 — scholar provenance (`tests/test_import_provenance_scholar.py`) | PASS |
| Phase 3.2 Slice 3 — scholar_new_papers provenance (`tests/test_import_provenance_scholar_new_papers.py`) | PASS |
| Phase 3.2 Slice 5 — orcid provenance (`tests/test_import_provenance_orcid.py`) | PASS |
| Phase 3.2 Slice 6 — manual scrape provenance (`tests/test_import_provenance_manual_scrape.py`) | PASS |

(Phase 3.2 Slice 4 is the same DOI-submission provenance suite counted above.) All 14 suites: exit code 0, zero `FAIL`/`ERROR` lines. `test_paper_metadata_api.py` is **not** in this release's required suite list and was not run as part of it — it is a mocked-connection API test file that is a separate, pre-existing item outside this release's scope.

### Frontend unit specs (new components only)

The Angular 21 `ng test` runner (Vitest + jsdom) works fully offline — no browser download or network access needed — so this ran, not skipped:

```
npx ng test --watch=false \
  --include="src/app/pages/admin/manual-paper-entry/**/*.spec.ts" \
  --include="src/app/pages/admin/duplicate-papers/**/*.spec.ts"

Test Files  6 passed (6)
     Tests  62 passed (62)
```

Playwright e2e specs (`frontend/e2e/*.spec.ts`) were **not** run — they drive a real running app + database (`e2e/helpers/auth.ts` does a real login) and are out of scope for this local-only, no-push checklist.

## 4. Post-deploy smoke tests

1. **DOI submission (NEW)** — submit a new DOI as a researcher, confirm the job resolves and the submission reaches `PENDING_REVIEW` or `REVIEWER_UNASSIGNED`.
2. **DOI submission (CLAIM)** — submit a DOI that already belongs to an existing paper, confirm `SubmissionType='CLAIM'` and `ExistingPaperID` is set.
3. **Reviewer queue** — as a holder of `approve_paper_submissions` (Admin/Dean/HoD/Researcher-Super-Admin in tenant 1), `GET /api/paper-submissions/?role=reviewer` and confirm it lists tenant-wide active submissions, oldest first.
4. **Approve → decision notification** — approve one submission, confirm the researcher gets an in-app notification and (for NEW) a `ResearchPaper` now exists, or (for CLAIM) a new `Authors` row links them to the existing paper.
5. **Reject with reason** — reject one submission, confirm the researcher's notification includes the reason and never the reviewer's identity.
6. **Manual Paper Entry** (`/admin/papers/new`) — submit one paper as a `trigger_sync` holder, confirm it saves.
7. **Duplicate Papers** (`/admin/duplicate-papers`) — open the candidates list, review a merge plan for one pair, confirm the approvals list/detail flow renders.
8. **General navigation** — click through a handful of existing, unrelated pages (dashboard, profile, settings) to confirm the lazy-loading route conversion didn't break anything.
9. **Read-only check**:
   ```sql
   SELECT "SubmissionID", "TenantID", "SubmissionType", "Status", "ExistingPaperID",
          "ResearcherAuthorOrder", "ClaimedAuthorID", "CreatedAt"
   FROM "PaperSubmission" ORDER BY "SubmissionID" DESC LIMIT 5;

   SELECT "ReviewID", "SubmissionID", "Decision", "DecisionCapacity", "DecidedAt"
   FROM "PaperSubmissionReview" ORDER BY "ReviewID" DESC LIMIT 5;
   ```
   Confirm `DecisionCapacity` is populated and matches who actually decided (the resolved reviewer vs. a permission holder).

## 5. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous deploy (commit `83daa77c248064880c4399540d91001a4c0e504e`).

The three Neon migrations in §2 are additive and stay fully compatible with the rolled-back (pre-this-release) code — no down-migration is needed for a rollback.

**Fallback (git-level, if this branch is merged into `main` and then needs reverting):**
```bash
# Revert in REVERSE order of merge (last merged, first reverted):
git revert -m 1 3a2b0ab13050fe3c5c9d2008550b49cc1a1d8e40   # frontend-manual-entry-duplicates merge
git revert -m 1 478b56fc6de18eebdd409325f29419941d65064f   # doi-submission-backend merge
```
(`-m 1` tells git which parent side of the merge is the "mainline" to revert against — each merge commit has exactly 2 parents, with parent 1 being `main`/the branch being reverted onto.)
