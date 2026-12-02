# Release 2026-12-02 — Deploy Checklist

Branch `phase-3.6-auto-verify`, built off `main`
(`b2e89ca3082e312b72ef01c702466154b1bb4de2`, confirmed == the branch's
own merge-base with `main` — a **strict fast-forward**, no merge commit
needed, no conflicts possible).

```
git rev-parse main
b2e89ca3082e312b72ef01c702466154b1bb4de2

git merge-base main phase-3.6-auto-verify
b2e89ca3082e312b72ef01c702466154b1bb4de2   # == main's HEAD -> fast-forward confirmed

git merge-base --is-ancestor main phase-3.6-auto-verify && echo "fast-forward possible"
fast-forward possible
```

Three commits:

| Commit | Summary |
|---|---|
| `513d1b454eecc11446210c05ad707ff58b497de6` | Phase 3.6 Slice 1 — `--import-run`/`--paper-id` selectors on `affiliation_verifier.py` |
| `1d67fbfff7150a6fbc641aaf53260d2f0786bcf5` | Phase 3.6 Slice 2 — auto-trigger affiliation verification on Manual Entry + DOI-submission approval |
| `f4b4827fdd2fa869c794f87c187e10d710c579ba` | Phase 3.6 Slice 3 — per-researcher ORCID/Scholar sync auto-verify + `manual.py` in-process verify |

## 1. What changes in production

```
git diff --stat main...phase-3.6-auto-verify
 backend/accounts/sync_views.py                                             | 137 ++++++-
 backend/accounts/test_sync_views_auto_verify.py                            | new file
 backend/accounts/views.py                                                  |  11 +-
 backend/affiliation_verifier.py                                            |  45 +++
 backend/analytics/affiliation_auto_verify.py                               | new file
 backend/analytics/manual_paper_views.py                                    |   6 +
 backend/analytics/paper_submission_views.py                                |  10 +
 backend/analytics/test_manual_paper_api.py                                 |  81 +++-
 backend/analytics/tests/test_affiliation_auto_verify_integration.py        | new file
 backend/analytics/tests/test_affiliation_auto_verify_trigger.py            | new file
 backend/analytics/tests/test_approve_paper_submissions_permission.py       |  10 +-
 backend/analytics/tests/test_import_provenance_doi_submission.py          |  10 +-
 backend/analytics/tests/test_import_provenance_manual_entry.py            |  10 +-
 backend/analytics/tests/test_import_provenance_manual_scrape.py           | 115 ++++++
 backend/analytics/tests/test_import_provenance_orcid.py                   |  27 ++
 backend/analytics/tests/test_import_provenance_scholar.py                 |  38 +-
 backend/analytics/tests/test_manual_auto_verify_trigger.py                | new file
 backend/analytics/tests/test_paper_submission_claim_and_author_position.py |  15 +-
 backend/analytics/tests/test_paper_submission_notifications.py            |   8 +-
 backend/analytics/tests/test_paper_submission_reviewer_queue.py           |  10 +-
 backend/scrapers/manual.py                                                 | 109 +++++
 backend/scrapers/orcid.py                                                  |  11 +
 backend/scrapers/scholar.py                                                |  19 +-
 backend/test_affiliation_verifier.py                                       |  67 +++
 24 files changed, 1938 insertions(+), 25 deletions(-)
```

**No frontend changes in this release** — Phase 3.6 is entirely
backend/scraper logic; no new API endpoint, no new route, no UI change.

### Problem this closes

`affiliation_verifier.py` previously only ran inside the tenant-wide
"Scrape New Papers" chain. Every OTHER path that creates or touches a
`ResearchPaper` row left it `AffiliationVerified IS NULL` indefinitely —
hidden from the official KPIs — until someone happened to run a manual
sweep: a per-researcher ORCID/Scholar sync, Manual Entry, a DOI-submission
approval, and `scrapers/manual.py`'s own batch runs. This release closes
all of those gaps.

**Slice 1 — `affiliation_verifier.py` selectors (no behavior change by
itself):**
- New `--import-run <id>` (papers touched by one `ImportRun`, via
  `PaperImportRecord.OperationType IN ('CREATED','UPDATED')`) and
  `--paper-id <id>` (repeatable) selectors, ANDed with every existing
  filter. Default selection (neither flag) is byte-for-byte unchanged.
  The existing manual-review exclusion (`VerificationSource = 'manual-review'`
  rows are never auto-reprocessed) applies to both automatically.

**Slice 2 — Manual Entry + DOI-submission approval:**
- New `analytics/affiliation_auto_verify.py`:
  `trigger_verify_for_paper(paper_id)` — a fire-and-forget daemon thread
  running `affiliation_verifier.py --apply --paper-id <id>` as a
  subprocess, `connection.close()`-bracketed before/after (same pattern
  as `accounts/sync_views.py`'s existing chain runners). Scheduled via
  `transaction.on_commit()` from `manual_paper_views.create_paper()` and
  `paper_submission_views.approve_submission()` (both `NEW`- and
  `CLAIM`-type submissions — a `CLAIM` is a safe no-op when the existing
  paper is already verified).
- A completed run logs its outcome (PaperID + exit code + stderr/stdout
  tails on failure; PaperID + the verifier's own one-line verdict, or
  `"completed"`, on success) — never raised back into the caller, never
  logs env/secrets.
- Six sibling test files that exercise the real `approve_submission()`/
  `create_paper()` views disable the trigger (it has its own dedicated
  tests) so they never spawn a real background subprocess.

**Slice 3 — per-researcher ORCID/Scholar sync + `manual.py`:**
- `trigger_sync()`/`_kickoff_initial_sync()` (registration-approval
  auto-sync) each generate one `--run-token <uuid>` per invocation,
  passed through to `scrapers/orcid.py`/`scrapers/scholar.py` and stored
  in `ImportRun.ConfigurationSnapshot.run_token`. `accounts/sync_views.
  _run_scraper()` looks up that run's own `ImportRunID` by token
  afterwards — never "the most recent `ImportRun` for this user", which a
  concurrent sync for the same researcher could race.
- `_run_scraper()` writes the scrape's own `Status`/`FinishedAt`/
  `ErrorMessage`/`stdout_tail` in **one** update as soon as the scrape
  subprocess finishes — a `SyncJob` is never held at `'running'` for the
  (up to 30 min) duration of the verifier step that may follow. Only
  then, for `source` in `('scholar', 'orcid')` and only when that
  `ImportRun` actually has ≥1 `CREATED`/`UPDATED` `PaperImportRecord`,
  does it run `affiliation_verifier.py --import-run <id>`; the result
  lands in a **separate**, later update that touches only
  `Metadata.verification` — a verification timeout/error can never flip
  an already-correct `'completed'` `Status` to `'failed'`.
- `scrapers/manual.py` verifies itself **in-process** (no subprocess, no
  run-token lookup — it already holds its own `import_run_id`), called
  strictly *outside* its own `try`/`except`/`finally` so the same
  guarantee holds. `affiliation_verifier` is imported **lazily**, inside
  that one function, with both `ImportError` and `SystemExit` (its
  module-level DB-config loader can call `sys.exit()`) caught — `manual.py`
  keeps working even when the verifier can't be imported at all.
  `ConfigurationSnapshot`'s key is unified to `'user'` (keeping the
  original `'uid'` alongside it, for backward compatibility).

## 2. Database migration

**None.** Confirmed by diffing the branch against `main` for
`backend/migrations/` and `backend/analytics/migrations/` —
zero files touched. Every Slice 3/2/1 change is application/scraper
logic against existing columns (`ImportRun.ConfigurationSnapshot`,
`PaperImportRecord.OperationType`, `ResearchPaper.AffiliationVerified`)
and existing tables. **No Neon step is required before pushing.**

## 3. Render environment variables

None new. `OPENALEX_API_KEY` (already set) continues to reach every
subprocess this release spawns via `env = os.environ.copy()`, same as
every existing scraper trigger.

## 4. Checks run (local only — never production/Neon)

| Check | Result |
|---|---|
| `git status` before each commit | Only that round's intended files; pre-existing unrelated untracked WIP left untouched |
| 0 CR bytes in every new/changed file, every commit | Confirmed |
| `git diff --check`, every commit | Clean |
| `main` == branch's merge-base | `b2e89ca` — fast-forward confirmed |
| Migration files touched | **Zero** (see §2) |

### Backend tests (mocked + local-DB `::1:5433/litrix_mt_test`, never Neon)

| Suite | Result |
|---|---|
| `test_affiliation_verifier.py` + `test_affiliation_institution_crosscheck.py` (Slice 1 regression) | 106/106 |
| `analytics/tests/test_affiliation_auto_verify_trigger.py` (Slice 2, mocked) | 15/15 |
| `analytics/tests/test_affiliation_auto_verify_integration.py` (Slice 2, real DB) | 6/6, row counts restored |
| `analytics/test_manual_paper_api.py` | 13/15 — 2 failures are **pre-existing and unrelated** (confirmed via `git stash`: a DRF/`SimpleNamespace.is_active` issue and a `check_duplicates` fixture issue, both present before this branch existed) |
| `accounts/test_sync_views_auto_verify.py` (Slice 3, mocked) | 13/13 |
| `analytics/tests/test_manual_auto_verify_trigger.py` (Slice 3, mocked) | 6/6 |
| `analytics/tests/test_import_provenance_orcid.py` (+Test 14) | 14/14 |
| `analytics/tests/test_import_provenance_scholar.py` (+Test 10) | 10/10 |
| `analytics/tests/test_import_provenance_manual_scrape.py` (+Tests 15–17) | 17/17, row counts restored |
| `test_affiliation_review_reviewer_direct.py` (Phase 3.5 regression) | all pass |
| `test_paper_submission_notifications.py` / `test_paper_submission_claim_and_author_position.py` / `test_approve_paper_submissions_permission.py` / `test_import_provenance_doi_submission.py` / `test_paper_submission_reviewer_queue.py` / `test_import_provenance_manual_entry.py` (regression) | all pass |

No frontend changes — `npm run build`/`npm test` not re-run for this
release (nothing under `frontend/` is touched).

## 5. Deploy order

1. **No migration step** — see §2.
2. **Push** — fast-forward `main` to this branch and push (exact commands
   below), once you give the go-ahead.
3. **Confirm Render (backend) redeploys** from the new `main` (auto-build,
   per `CLAUDE.md`). No frontend/Vercel redeploy is strictly needed, but
   it will also auto-build since `main` moved.
4. **Smoke test** (no UI surface changed — this is a backend-only,
   log/metadata-level check):
   - Trigger a per-researcher sync (`POST /api/auth/sync/trigger/`,
     `source: 'scholar'` or `'orcid'`, for a researcher who will actually
     get ≥1 new/updated paper) and, once the job finishes, check:
     ```sql
     SELECT "Status", "Metadata"->'verification' AS verification
       FROM "SyncJob" ORDER BY "JobID" DESC LIMIT 1;
     -- expect: Status = 'completed', Metadata.verification either
     -- {"ran": true, "import_run_id": <id>, "returncode": 0} or a
     -- documented {"ran": false, "reason": "..."} -- never {"status":"queued"}
     -- left stuck (that would mean _run_scraper's follow-up update never ran)
     ```
   - Create one paper via Manual Entry (`POST /api/manual-papers/`) or
     approve one DOI submission, wait a few seconds, then:
     ```sql
     SELECT "AffiliationVerified", "VerificationSource"
       FROM "ResearchPaper" WHERE "PaperID" = <the new paper's id>;
     -- expect: no longer NULL (unless OpenAlex/Crossref/PDF/publisher-HTML
     -- genuinely can't resolve it, in which case it's still a correct
     -- "pending-review" outcome, not a bug)
     ```
   - Run `scrapers/manual.py --uid <a configured researcher>` directly on
     Render (or watch its next scheduled/manual invocation) and confirm
     in its own stdout a `[verify] ImportRun <id>: ...` line appears, and
     that the run's own `ImportRun.Status` is `'COMPLETED'` regardless of
     what that line says.

## 6. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous
deploy (commit `b2e89ca3082e312b72ef01c702466154b1bb4de2`).

No migration to reconcile (§2) — rolling the code back is a complete,
clean rollback. Any extra verification work this release's background
threads already queued/ran before a rollback is harmless: it only ever
writes `AffiliationVerified`/`VerificationSource` the same way the
existing tenant-wide sweep already could, and `SyncJob.Metadata.verification`
is purely informational.

**Fallback (git-level, if this branch is merged into `main` and then
needs reverting):**
```bash
git revert f4b4827fdd2fa869c794f87c187e10d710c579ba   # Slice 3
git revert 1d67fbfff7150a6fbc641aaf53260d2f0786bcf5   # Slice 2
git revert 513d1b454eecc11446210c05ad707ff58b497de6   # Slice 1
```
(Revert in reverse commit order. This branch fast-forwards onto `main` —
a plain `merge --ff-only`, not a merge commit — so no `-m 1` mainline
flag is needed.)

## 7. Push commands (wait for explicit approval before running)

```bash
git checkout main
git merge --ff-only phase-3.6-auto-verify
git tag release-2026-12-02
git push origin main
git push origin release-2026-12-02
```

Then report, per the standing convention:
```bash
git rev-parse main origin/main
git ls-remote --tags origin release-2026-12-02
git status --short
```
