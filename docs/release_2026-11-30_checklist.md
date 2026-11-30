# Release 2026-11-30 — Deploy Checklist

Branch `affiliation-verifier-fix`, built off `main` (`103b9dce93794fa824ea775180b6ae5b0b72dc04`, the currently-deployed commit, confirmed == `origin/main`). A strict fast-forward descendant of `main` — no merge needed, no conflicts possible.

```
git merge-base main affiliation-verifier-fix
103b9dce93794fa824ea775180b6ae5b0b72dc04   # == main, confirms fast-forward is possible
```

Four commits, in order:

| Commit | Summary |
|---|---|
| `0f22545de0cb6ec8e32c67f1674a6fa5479eedef` | Phase 3.4 Slice 1 — supporting-tier override of authoritative negatives, OpenAlex `raw_affiliation_strings`, Unicode dash/space normalization, `LOGIC_REVISION` stamp, `--only-status` filter |
| `55f51c92581e2c0cf5db00d86320277e7cde6ce1` | Phase 3.4 Slice 1b — manual-review protection and resumable targeted re-verify |
| `d7d8ba006a7944a2ebb2d52660b23b197d220b52` | Phase 3.4 Slice 2 — `ALBAHA_IDENTIFIERS` fix (removed unverified ROR `0270eb240`, added verified `0403jak37`/`I52207611`), quiet third-party `pypdf`/`PyPDF2` logs, XML-aware publisher-HTML parsing, new read-only `affiliation_institution_crosscheck.py` |
| `4511e9b73057d3d7d6d501173615e496c6c51346` | Phase 3.4 Slice 2b — `OPENALEX_API_KEY` support in `affiliation_institution_crosscheck.py`, with basic-paging fallback, key redaction, no-retry on 401/429, no partial cache |

## 1. What changes in production

```
git diff --stat main..affiliation-verifier-fix
 backend/affiliation_institution_crosscheck.py      | 550 +++++++++++++++++++++
 backend/affiliation_verifier.py                    | 323 ++++++++++--
 backend/test_affiliation_institution_crosscheck.py | 470 ++++++++++++++++++
 backend/test_affiliation_verifier.py               | 545 ++++++++++++++++++++
 4 files changed, 1855 insertions(+), 33 deletions(-)
```

Only these 4 files change, all under `backend/`. No Django app code, no views, no URLs, no migrations, no frontend files.

**`affiliation_verifier.py`:**
- `ALBAHA_IDENTIFIERS`: removed ROR `0270eb240` (traced via `git log -S` to commit `d405c5e`, 2026-06-09 — introduced with no source citation, never verified against OpenAlex/ROR across two subsequent rewrites). Added OpenAlex-verified `0403jak37` (ROR suffix) and `I52207611` (OpenAlex institution ID) for Al-Baha University. Kept `60104698` (Scopus AF-ID) and `grid.449644` (legacy GRID ID).
- `LOGIC_REVISION` bumped `'3.0.0-r1'` → `'3.0.0-r2'` (decision-logic change marker; never read by the automated sync chain's resume logic, so this does not retrigger a mass re-verify).
- `pypdf`/`PyPDF2` loggers set to `ERROR` (quiets noisy third-party warnings; the module's own `'verifier'` logger is unaffected).
- New `_looks_like_xml()` helper — `verify_via_publisher_html()` now parses JATS/PMC-style XML publisher pages with BeautifulSoup's `'xml'` feature instead of `'lxml'`/`'html.parser'`, avoiding `XMLParsedAsHTMLWarning` and using the correct parser.
- `verify_via_openalex` and `OPENALEX_DELAY` (the two symbols `analytics/researcher_views.py`'s `openalex_live_affiliation_check` endpoint imports) are **unchanged** — confirmed by diff.
- Slice 1/1b (already deployed to this branch, unchanged in this release round): supporting-tier override logic, OpenAlex `raw_affiliation_strings` capture, Unicode dash/space normalization, `--only-status` filter, manual-review protection (`include_manual_review` defaults `False`, excludes `VerificationSource='manual-review'` rows from both fetch and write paths), resumable targeted re-verify.

**New file `affiliation_institution_crosscheck.py`** (read-only, report-only — never called by any production code path; a standalone script the user runs manually):
- Cross-checks OpenAlex's full institution-filtered work list for Al-Baha (`I52207611`) against `ResearchPaper` by DOI (exact) or title+year (Jaccard token match, `MIN_TITLE_TOKENS=4` on both sides — titles under 4 tokens, e.g. "Editorial", are never title-matched).
- `OPENALEX_API_KEY` read from environment: sent as `api_key` on every request when set (enables cursor paging, now required by OpenAlex beyond page 1). When unset, falls back to basic `page=1..N` paging (works without a key up to 10,000 results — Al-Baha's ~8.4k fits); aborts with a clear `OPENALEX_API_KEY`-naming message if `meta.count` exceeds that cap.
- On HTTP 401/429: raises immediately, no retry loop, message names `OPENALEX_API_KEY`. The key is never logged/printed — `_redact()` strips it from any response body or exception text before it's used in a message.
- Cache (`backend/reports/openalex_albaha_works_<date>.json`) is written only after a complete, successful fetch — any exception propagates before the cache-write line, so a partial/failed fetch is never cached.
- DB access is `DATABASE_URL`-only by design (checked and `sys.exit(1)` if unset, before importing `affiliation_verifier`, so that module's own Django-settings fallback never runs) and read-only (`SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY`, rolled back, never committed).
- Outputs CSV + JSON summary, cross-tabbed by current `AffiliationVerified` × match type × evidence strength, plus a `no_doi_empty_title_tokens_count` (DOI-less rows whose title produces zero normalized tokens — e.g. Arabic-only titles — entirely out of title matching's reach).

**Survey of every other `api.openalex.org` caller in `backend/`** (report only — nothing else changed):

| File | Cursor paging? | `OPENALEX_API_KEY` support |
|---|---|---|
| `affiliation_verifier.py`, `analytics/lookups/core.py`, `backfill_missing_dois.py`, `verify_venue_authoritative.py`, management commands | No (single-item or bounded lookups) | N/A |
| `citations/per_paper.py` | No | N/A |
| `citations/openalex_client.py` (shared `OpenAlexClient`, used by `scrapers/orcid.py`/`scholar.py`/`manual.py`/`refresh_hybrid.py`, transitively by `scrapers/openalex_new_papers.py`/`scrapers/scopus.py`) | Yes | **Already supported** — client already takes and sends `api_key`. Minor gap: a 401 falls into its generic retry loop (up to 5 attempts) instead of failing fast — not a correctness bug since the key is already sent when set. |
| `flag_contamination.py` (`openalex_works()`) | Yes | **No support, and a real gap** — on any non-200 (incl. 401) it silently `break`s and returns the partial result as if complete. Flagged for the user to decide on in a later slice; not touched here. |
| `analytics/researcher_views.py` (`openalex_live_affiliation_check`) | No (per-paper DOI lookup) | N/A — imports `verify_via_openalex`/`OPENALEX_DELAY`, both unchanged this release |
| `accounts/sync_views.py` | N/A — invokes `affiliation_verifier.py` as a subprocess, not a Python import | Unaffected; file itself is byte-for-byte unchanged on this branch (confirmed via `git diff main..affiliation-verifier-fix -- backend/accounts/sync_views.py` → empty) |

## 2. Production data corrections already applied (by the user, outside this session)

These were run directly against Neon by the user with the fixed verifier/cross-check logic, before this release branch was finalized. This session never connects to production or Neon.

- **34 FALSE → TRUE** via `--apply --re-verify --only-status false --skip-current-revision` (re-verify of previously-FALSE rows under the corrected `ALBAHA_IDENTIFIERS`/logic).
- **7 pending → TRUE** and **7 pending → FALSE** (resolution of previously-NULL/pending rows).
- **11 NULL → TRUE** via the OpenAlex institution cross-check (13 candidates found total, including 2 that had already been flipped by the re-verify run above).
- **PaperID 6065** — manual override (outside the automated chain).
- Backups taken before applying: `_bak_affiliation_false_20261129` and `_bak_affiliation_null13_20261130`.

Current production totals (as of the last report in this engagement): TRUE 1043 / FALSE 799 / NULL 502.

## 3. Checks run (local only — no network, no DB, `DATABASE_URL` set to a dummy value; never Django settings, never production/Neon)

| Check | Result |
|---|---|
| `git status` before starting | Only the two Slice 2b files modified (plus pre-existing unrelated untracked WIP, left untouched) |
| `main` == `origin/main` == `affiliation-verifier-fix`'s merge-base | `103b9dce93794fa824ea775180b6ae5b0b72dc04` — fast-forward confirmed possible |
| 0 CR bytes in both Slice 2b files | 0 |
| `git diff --check` on both Slice 2b files | Clean (exit 0) |
| `requirements.txt` | Unchanged on branch; already has `requests`, `pypdf`, `beautifulsoup4`, `lxml`, `selenium` — no new dependency needed |
| BeautifulSoup `'xml'` feature needs only `lxml` | Confirmed empirically (`BeautifulSoup(markup, 'xml')` parses correctly with only `lxml` importable, no separate package) |
| `accounts/sync_views.py` unchanged, default verifier selection | Confirmed unchanged (empty diff vs `main`); its subprocess calls (`--apply --source Scholar`/`OpenAlex`, no `--include-manual-review`) rely on `affiliation_verifier.py`'s `include_manual_review=False` default (from Slice 1b) — the only change to "default selection" on this branch, and it was already shipped before this round |

### Backend test suites (mocked — no network, no DB; `DATABASE_URL` set to a dummy psycopg2 DSN so neither module falls back to Django settings)

| Suite | Result |
|---|---|
| `test_affiliation_verifier.py` | PASS |
| `test_affiliation_institution_crosscheck.py` | PASS |
| Combined (`python -m unittest test_affiliation_verifier test_affiliation_institution_crosscheck`) | **98/98 PASS** |

These are the only two suites in the repo that import `affiliation_verifier` (directly or via `affiliation_institution_crosscheck`) with actual test coverage. `analytics/researcher_views.py` imports `verify_via_openalex`/`OPENALEX_DELAY` lazily inside its endpoint function, but has no dedicated test file, and both symbols are unchanged this release. `accounts/sync_views.py` calls the script as a subprocess, not an import, and is itself unchanged.

## 4. Render environment variable requirement

**`OPENALEX_API_KEY`** should be set on Render for the backend service before (or as part of) deploying this release, so `affiliation_institution_crosscheck.py` — and any future script adopting the same pattern — can use cursor paging instead of being limited to the 10,000-result basic-paging cap. Without it, the script still works for Al-Baha's current ~8.4k works via the basic-paging fallback, so this is **not a hard blocker**, but it should be set before Al-Baha's OpenAlex work count approaches 10,000, or before this is extended to any institution/query already past that size.

No other new environment variable is introduced by this release.

## 5. Post-deploy checks

1. **Sync chain smoke test** — trigger the existing Scholar/OpenAlex sync chain (`accounts/sync_views.py`) for one researcher and confirm both `affiliation-verify` steps (`--source Scholar`, `--source OpenAlex`) still complete normally; confirm no `manual-review` rows were touched (unchanged behavior from Slice 1b, just re-verifying it survived this release's `ALBAHA_IDENTIFIERS`/logging changes).
2. **`openalex_live_affiliation_check` endpoint** — hit `GET /api/researchers/{id}/openalex-live-affiliation-check/` for the test profile (Moez Krichen) and confirm it still returns `{"results": {...}}` with no error (exercises the unchanged `verify_via_openalex` import path).
3. **Publisher-HTML XML parsing** — if feasible, re-run (or spot-check logs from) a verification against a known JATS/PMC-style publisher page and confirm no `XMLParsedAsHTMLWarning` appears and the result is unchanged from before.
4. **`affiliation_institution_crosscheck.py` dry run** — run it once against production read-only (`DATABASE_URL` pointed at Neon, no `--apply` exists in this script — it never writes) with `OPENALEX_API_KEY` set on Render, confirm it completes and the JSON summary's totals are consistent with the corrections already applied (§2) — i.e., the NULL-row candidate count should now be much smaller than the 13 found before those corrections.
5. **Spot-check the `ALBAHA_IDENTIFIERS` fix in production data** — confirm no row's `AffiliationVerified` flipped unexpectedly due to the `0270eb240` removal (it was never a real Al-Baha identifier, so this should be a no-op for any row that wasn't already relying on a false positive).
6. **Log noise check** — tail Render logs during the next sync run and confirm `pypdf`/`PyPDF2` no longer emit INFO/DEBUG-level noise, while the verifier's own `'verifier'`-logger lines are still present.

## 6. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous deploy (commit `103b9dce93794fa824ea775180b6ae5b0b72dc04`).

No schema/migration changes are part of this release, so rollback is purely a code revert — no down-migration needed. The production data corrections in §2 were applied as data, not schema, and remain valid under the old code (the old, incorrect `ALBAHA_IDENTIFIERS` entry `0270eb240` was already unused/non-matching, so its removal doesn't change what the old code would have matched going forward).

**Fallback (git-level, if this branch is merged into `main` and then needs reverting):**
```bash
git revert 4511e9b73057d3d7d6d501173615e496c6c51346   # Slice 2b
git revert d7d8ba006a7944a2ebb2d52660b23b197d220b52   # Slice 2
git revert 55f51c92581e2c0cf5db00d86320277e7cde6ce1   # Slice 1b
git revert 0f22545de0cb6ec8e32c67f1674a6fa5479eedef   # Slice 1
```
(Revert in reverse commit order. This branch fast-forwards onto `main` — a plain `merge --ff-only`, not a merge commit — so no `-m 1` mainline flag is needed, unlike a `--no-ff` merge revert.)
