# Release 2026-11-28 — Deploy Checklist

Branch `release-2026-11-28`, built off `main` (`7891af0d4a10af017522c7eb0b163b7cd3986bbf`, the currently-deployed commit). Contains, via three clean `--no-ff` merges with zero conflicts:

1. `fetch-scholar-interests-tenant-gate` (`4fa1d33`)
2. `phase2b-serpapi-client` (`20f790b`)
3. `slice6-manual-provenance` (`44e6303`) — itself containing `openalex-consolidation` (`5eace97`) + Phase 3.2 Slice 5 (`d7e98db`) + Phase 3.2 Slice 6 (`22a432b`) + `.gitattributes`

`frontend-manual-entry-duplicates` is **deliberately excluded** — on hold pending manual UI testing.

## 1. What changes in production (plain language)

```
git diff --stat main..release-2026-11-28
 .gitattributes                                     |   7 +
 backend/analytics/import_provenance.py             |  20 +-
 .../management/commands/fetch_scholar_interests.py |  30 +
 .../commands/test_fetch_scholar_interests.py       | 127 ++
 .../tests/test_import_provenance_manual_scrape.py  | 814 ++++++++++
 .../tests/test_import_provenance_orcid.py          | 845 +++++++++++
 backend/citations/backfill_scholar_names.py        |   7 +-
 backend/citations/openalex_client.py               |  24 +-
 backend/citations/refresh_hybrid.py                |   9 +-
 backend/citations/researcher.py                    |   7 +-
 backend/citations/serpapi_client.py                |  70 ++
 backend/scrapers/manual.py                         | 480 ++++++--
 backend/scrapers/openalex_new_papers.py            | 201 ++++-
 backend/scrapers/orcid.py                          | 449 ++++++---
 backend/scrapers/scholar.py                        |   6 +-
 15 files changed, 2872 insertions(+), 224 deletions(-)
```

- **`fetch_scholar_interests` management command** gets a required `--tenant-id`/`--all-tenants` gate — no more accidentally running it against every tenant at once.
- **SerpAPI calls** across `scholar.py`, `refresh_hybrid.py`, `researcher.py`, `backfill_scholar_names.py` now go through one shared `serpapi_client.SerpApiClient` wrapper instead of calling `serpapi.GoogleSearch` directly in 4 places. No behavior change to what gets scraped.
- **`openalex_client.py`** gains a generic `request()` method, used by `orcid.py`'s OpenAlex calls (consolidation, not new functionality).
- **`orcid.py` and `openalex_new_papers.py`** (ORCID sync + the OpenAlex-only "new papers" batch script) now write `ImportRun`/`PaperImportRecord`/`PaperFieldProvenance` rows for every paper they touch, and `ResearchPaper.TenantID` is now always set correctly — never `NULL` — on every insert either script performs.
- **`manual.py`** (the hardcoded ~6-researcher backfill script, wired to the admin "Manual sync" button) gets the same `ImportRun`/provenance wiring, a DOI-ownership guard (never risks a duplicate-DOI constraint violation), a fix for a mismatched `'enriched'` status label, and accepts `--force` without crashing.
- **Two new, large test files** (`test_import_provenance_orcid.py`, `test_import_provenance_manual_scrape.py`) — test-only, zero production code impact.
- **`.gitattributes`** — normalizes text files to LF going forward; marks `.png`/`.ico`/`.svg` as binary. No content changes (verified: the actual git history already had zero real CRLF content — this only governs future checkouts/commits).

## 2. User-visible behavior changes

- `manual.py --uid <id>` where `<id>` isn't in the hardcoded config now **exits 1** (was a silent `return`, exit 0) → the admin "Manual sync" button will now correctly show **failed** for this case, where it used to show success for a no-op.
- ORCID sync, OpenAlex-batch sync, and Manual sync for a user whose `TenantID` is `NULL` (or who doesn't exist) now **fail the sync** instead of silently inserting a paper with a `NULL` tenant.
- `--force` on a Manual sync now works (was previously rejected by argparse with `unrecognized arguments: --force`, crashing that specific sync).
- `scopus.py`'s `mode_sync()` call (unchanged file, but it shares `orcid.py`'s `upsert_work`/`mode_sync` functions) now **raises** if the target user is missing, instead of silently returning — a Scopus sync for a bad UID will now show an error in its own script output instead of silently doing nothing.

## 3. Production pre-checks (Neon) — run manually, READ-ONLY, BEFORE the push

```sql
-- 1. ResearchPaper.TenantID column definition (nullable? any default?)
SELECT column_name, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 'ResearchPaper' AND column_name = 'TenantID';

-- 2. How many existing ResearchPaper rows have a NULL TenantID today?
SELECT COUNT(*) AS research_paper_null_tenant
FROM "ResearchPaper" WHERE "TenantID" IS NULL;

-- 3. How many Users rows have a NULL TenantID today?
SELECT COUNT(*) AS users_null_tenant
FROM "Users" WHERE "TenantID" IS NULL;
```
These tell you the current blast radius: any researcher whose `Users.TenantID` is `NULL` will, after this deploy, get a **failed** sync (ORCID/Manual/OpenAlex-batch) instead of a silent `NULL`-tenant insert — know ahead of time how many users that affects.

## 4. Post-deploy smoke tests

1. **Manual paper entry** (the admin UI form) — submit one paper, confirm it saves.
2. **DOI submission**: submit a DOI, then approve it as a reviewer — confirm the paper is created.
3. **Scholar sync** — trigger for one researcher with a `Scholar_ID`, confirm papers land.
4. **ORCID sync** — trigger for one researcher with an ORCID, confirm papers land and `TenantID` is set.
5. **Manual sync with `--force`** (or via the admin UI's force-sync toggle, source=`manual`) — confirm it runs instead of crashing.
6. **Read-only provenance check** — after any of the above, run:
   ```sql
   SELECT "ImportRunID", "TenantID", "ImportType", "Status", "TotalRecords",
          "SuccessfulRecords", "FailedRecords", "StartedAt", "CompletedAt"
   FROM "ImportRun" ORDER BY "ImportRunID" DESC LIMIT 5;

   SELECT "RecordID", "ImportRunID", "TenantID", "OperationType", "SourceRecordID"
   FROM "PaperImportRecord" ORDER BY "RecordID" DESC LIMIT 10;
   ```
   Confirm `TenantID` is populated (never `NULL`) and `Status`/counts look sane for the run just triggered.

## 5. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous deploy (commit `7891af0d4a10af017522c7eb0b163b7cd3986bbf`).

**Fallback (git-level, if you need to revert on `main` after merging this release branch in):**
```bash
# Revert in REVERSE order of merge (last merged, first reverted):
git revert -m 1 4e0e6ef5e2a9462b9e3b0cb14911a34c3fc9efeb   # slice6-manual-provenance merge
git revert -m 1 878676835d89fcd678840d0f54e3dfaede9d6b5b   # phase2b-serpapi-client merge
git revert -m 1 cc0e34c551b8027b63602d8e2c51634ea7981134   # fetch-scholar-interests-tenant-gate merge
```
(`-m 1` tells git which parent side of the merge is the "mainline" to revert against — each of these commits has exactly 2 parents, with parent 1 being the branch being reverted onto.)
