# Phase 3 — Known Issues from the Shared-Paper Policy Decision

**Decision (2026-11-25):** `ResearchPaper` rows are **shared across tenants**,
matching the table's existing global unique indexes (`researchpaper_title_unique`,
`uq_paper_normalized_title`, `uq_paper_doi_normalized` — none of them include
`TenantID`). `scrapers/scholar.py`'s existing-paper dedup lookup stays global
and was NOT changed to be tenant-scoped.

Resulting convention: `ResearchPaper.TenantID` = the first tenant that
imported the paper. `PaperImportRecord.TenantID` = the tenant that performed
*that particular* import (may differ from `ResearchPaper.TenantID` when a
later tenant's import reuses an earlier tenant's paper). Verified live via
`test_import_provenance_scholar.py`'s Test 8.

This document records the consequences of that decision elsewhere in the
codebase. None of the items below have been fixed — they are deliberately
left as-is pending separate, explicit authorization.

## (a) Manual Entry's duplicate check can race the global unique index

`manual_paper_service.py`'s `find_doi_exact_match(cur, tenant_id, doi)` and
`find_title_candidates(cur, tenant_id, title)` both filter by `tenant_id` —
i.e. Manual Entry's own duplicate check is tenant-scoped. Under the
shared-paper policy, this means: if tenant B has already imported a paper
that tenant A's user now enters manually, tenant A's duplicate check finds
nothing (it only looks within tenant A's own papers), the code proceeds to
`INSERT`, and that `INSERT` then collides with `ResearchPaper`'s global
unique index (`researchpaper_title_unique` / `uq_paper_normalized_title` /
`uq_paper_doi_normalized`) — surfacing as an unhandled `UniqueViolation` /
HTTP 500, rather than the duplicate-candidate response Manual Entry's own
tenant-scoped check was designed to give the user.

`scrapers/scholar.py` does not have this problem: its dedup lookup is
already global (by policy), so it catches the same case as a normal
duplicate (`operation_type='SKIPPED'`) before ever reaching the `INSERT`.

## (b) Tenant paper counts must be computed via `Authors` → `Users.TenantID`

Because `ResearchPaper.TenantID` only records the *first* importing tenant,
any report that counts "how many papers does tenant X have" by filtering
`ResearchPaper.TenantID = X` directly will **undercount** — it misses every
paper tenant X's researchers are credited on (via an `Authors` row) that
some other tenant happened to import first. The correct join is
`Authors.UserID → Users.TenantID`, not `ResearchPaper.TenantID`.

## (c) A per-tenant paper model is a separate, larger decision

Making `ResearchPaper` genuinely per-tenant (so (a) and (b) above would not
arise) would require migrating `ResearchPaper`'s unique indexes to include
`TenantID` (and deciding what happens to papers already shared across
tenants under the current schema — duplicate per tenant? keep one row with a
new join table?). That is a distinct, larger architectural decision, out of
scope for Phase 3.2 and not attempted here.
