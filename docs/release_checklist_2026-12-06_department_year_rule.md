# Release 2026-12-06 — Department Attribution (Year Rule) — Deploy Checklist

Branch `department-attribution`, built off `main`
(`23de38a502b7a7b79a7a7a73dd5e9192ba3fb99a`, confirmed == the branch's
own merge-base with `main` — a **strict fast-forward**, no merge commit
needed, no conflicts possible).

```
git rev-parse main
23de38a502b7a7b79a7a7a73dd5e9192ba3fb99a

git merge-base main department-attribution
23de38a502b7a7b79a7a7a73dd5e9192ba3fb99a   # == main's HEAD -> fast-forward confirmed

git merge-base --is-ancestor main department-attribution && echo "fast-forward possible"
fast-forward possible
```

Four commits ship on this branch:

| Commit | Summary |
|---|---|
| `6a2b7a3` | Department Attribution Slice 2: backfill (text capture only) + dry-run report |
| `f8a9f6d` | Department Attribution Slice 1 + Slice 3: matcher, migrations, Al-Baha OCR fix |
| `a7c6296` | Fix backfill/dry-run test suites writing to the real `backend/reports/` |
| `82112f2` | Department Attribution: pure year-rule scope change (2026-12-05) |

## 1. What changed

```
git diff --stat main...department-attribution
 backend/affiliation_verifier.py                                      |  22 +-
 backend/analytics/ai_tools.py                                        |  70 ++-
 backend/analytics/exports.py                                         |  54 ++-
 backend/analytics/migrations/20261204_department_attribution.sql     | 106 ++++
 backend/analytics/migrations/20261204_department_attribution_seed.sql|  70 +++
 .../20261204_department_attribution_seed_verify.sql                  |  30 ++
 .../migrations/20261204_department_attribution_verify.sql            |  46 ++
 .../migrations/20261204b_department_aliases_v2.sql                   |  63 +++
 .../20261204b_department_aliases_v2_verify.sql                       |  48 ++
 .../20261205b_department_attribution_year_rule.sql                   | 243 ++++++++++
 .../20261205b_department_attribution_year_rule_verify.sql            |  55 +++
 backend/analytics/public_views.py                                    | 117 +++--
 backend/analytics/stats.py                                           |  60 ++-
 .../tests/test_department_attribution_year_rule.py                   | 287 +++++++++++
 backend/analytics/views.py                                           | 119 +++--
 backend/department_attribution/__init__.py                           |   0
 backend/department_attribution/matcher.py                            | 324 +++++++++++++
 backend/department_attribution/test_matcher.py                       | 535 +++++++++++++++++++++
 backend/test_affiliation_verifier.py                                 |  19 +
 backend/tools/backfill_authors_affiliation.py                        | 328 +++++++++++++
 backend/tools/department_attribution_dry_run.py                      | 432 +++++++++++++++++
 backend/tools/test_backfill_authors_affiliation.py                   | 530 ++++++++++++++++++++
 backend/tools/test_department_attribution_dry_run.py                 | 430 +++++++++++++++++
 23 files changed, 3848 insertions(+), 140 deletions(-)
```

### The rule (this checklist's headline change, commit `82112f2`)

A paper's attributed department = the author's **current** `Works_In`
department, **unless** that department has **both** `EstablishedYear`
and `PredecessorDepartmentID` set **and** the paper's `PubYear` is
before `EstablishedYear` — in which case it redirects to
`PredecessorDepartmentID` instead. **One hop only** (no recursive
chain-walk; the real case is Software Engineering (4) → Computer
Science (3), nothing deeper). Entirely data-driven off
`Department.EstablishedYear`/`PredecessorDepartmentID` — no hardcoded
department IDs or years anywhere in the function or the call sites.

Implemented as `department_for_paper(p_current_department_id, p_pub_year)`
— `LANGUAGE sql STABLE PARALLEL SAFE`, single statement, NULL-safe
(a NULL department or year returns the input unchanged). Confirmed via
`EXPLAIN` to be inlined by the planner (no `Function Scan`/`SubPlan`/
`InitPlan` node) when called inside a `GROUP BY`.

**COUNTING only — access scoping is explicitly unchanged.** A Head of
Department must still see every paper of their CURRENT members,
regardless of this rule.

**Counting sites (changed — now call `department_for_paper()`):**
- `analytics/ai_tools.py:478` `get_department_stats()`, `:584` `compare_departments()`
- `analytics/views.py:696,712,800,813` — `overview()`'s `dept_citations`/`dept_papers`/`papers_q`/`cites_q` CTEs
- `analytics/public_views.py:245,264` `departments_list()`, `:642` `papers_list()`, `:964` `kpis()` (`dept_filter_papers`), `:1302` `export_excel()` Departments sheet
- `analytics/exports.py:399,406,409,424` `export_excel()` Departments sheet
- `analytics/stats.py:190,200,218` `_dept_cards_windowed()`
- Migration-level: `v_department_stats`, `v_publication_trends`, `v_paper_details`

**Access sites (unchanged — stay on the member's current department):**
- `analytics/ai_tools.py:67` `_dept_author_exists_clause()` (callers: `get_overview_stats()`, `get_publication_trend()`)
- `analytics/views.py:480,518,560,641` — `overview()`'s `kpi_sql`/`pend_sql`/`cit_sql`/`top_papers_sql` (structurally identical EXISTS fences)
- `analytics/exports.py:121` `_dept_paper_clause()` (callers at `:217`, `:333`)
- `analytics/public_views.py:964` `dept_filter_people` (plain headcount half of the `kpis()` split)
- `affiliation_verifier.py:1364` — left as-is; TODO comment added noting it is NOT year-aware (deliberately deferred — an operational/admin review filter, not a displayed statistic)

### Also shipping on this branch (Slices 1–3, commits `6a2b7a3`/`f8a9f6d`)

- **Schema** (`20261204_department_attribution.sql` + seed/verify): `Authors.AffiliationRaw`/`AttributedDepartmentID`/`DepartmentBasis`, `Department.EstablishedYear`/`PredecessorDepartmentID`, the `DepartmentAlias` table — **already applied on Neon, 2026-12-04**.
- **`department_attribution/matcher.py`**: pure-function affiliation-text matcher (Rule 1/2a/2b) + `find_our_authorship()`. Supports `department_attribution_dry_run.py --rules full` and `backfill_authors_affiliation.py`. **Unused at runtime by anything this release's code path reaches** — kept for a possible later admin-UI use, per the explicit scope-change decision that superseded affiliation-text matching for counting purposes with the year rule above.
- **`backfill_authors_affiliation.py`**: text-capture-only backfill of `Authors.AffiliationRaw` (never writes `AttributedDepartmentID`/`DepartmentBasis`). Not run against production in this release.
- **`affiliation_verifier.py` Al-Baha OCR fix** (`LOGIC_REVISION` bumped to `3.0.0-r3`): raw-affiliation-string matching path, independent of the year rule.
- **`20261204b_department_aliases_v2.sql`**: `DepartmentAlias` seed data for the matcher.

## 2. Database changes

| Migration | Status |
|---|---|
| `20261204_department_attribution.sql` (+ seed) | **Already applied on Neon, 2026-12-04** |
| `20261204b_department_aliases_v2.sql` | **Already applied on Neon, 2026-12-04** |
| `20261205b_department_attribution_year_rule.sql` | **Not yet applied** — creates `department_for_paper()`, replaces `v_department_stats`/`v_publication_trends`/`v_paper_details` |

Verified on 2026-12-06 that the production definitions of
`v_department_stats` / `v_publication_trends` / `v_paper_details` match
`20261205b`'s versions except for the `department_for_paper()`
substitution itself — column lists are identical (confirmed by diffing
the migration against `backend/reports/rollback_views_2026-12-06.sql`,
which captured the exact pre-migration `pg_get_viewdef()` output; the
only differences are that substitution, an alias rename `d`→`ad` in
`v_publication_trends`, and `pg_get_viewdef()`'s own cosmetic
canonicalization of `NOT IN (...)` to `<> ALL (ARRAY[...])`).

## 3. Checks run (local only — never production/Neon)

| Check | Result |
|---|---|
| `git status` before commit | Only the 10 intended files staged; pre-existing unrelated untracked WIP (benchmarks, phase-5 reports, etc.) left untouched |
| `backend/reports/*` never staged | Confirmed — `git status --short` shows none staged |
| CRLF check, every touched file | `public_views.py`'s working copy had drifted to CRLF (pre-existing corruption, not introduced by the edits — `git show HEAD` confirms the committed version was LF); converted back to LF before committing |
| `git diff --check main...department-attribution` | Clean |
| `main` == branch's merge-base | `23de38a` — fast-forward confirmed |

### Backend tests (real local DB `::1:5433/litrix_mt_test`, never Neon)

| Suite | Result |
|---|---|
| `analytics/tests/test_department_attribution_year_rule.py` (new — boundary redirect, no-predecessor fallthrough, department without the rule, multi-author single-count-per-department, tenant isolation, access scoping unchanged for a predecessor-department HoD, EXPLAIN proving the function inlines) | 10/10 |
| `department_attribution/test_matcher.py` (regression — Rule 1/2a/2b, normalization, Slice 3 Al-Baha faculty-name masking) | 49/49 |
| `tools/test_department_attribution_dry_run.py` (regression — `--rules full`) | 12/12 |
| `tools/test_backfill_authors_affiliation.py` (regression) | 20/20 |
| `test_affiliation_verifier.py` (regression — Al-Baha OCR fix, `LOGIC_REVISION 3.0.0-r3`) | 63/63 |

`--rules year-only` (the new independent mode added to
`department_attribution_dry_run.py` this release) was validated directly
against a fixture — a pre-`EstablishedYear` paper resolves to
`predecessor_by_year`, a post-`EstablishedYear` paper to
`current_department` — zero calls to `matcher.py`.

No rebase was needed (`main` had not moved since this branch was cut),
so no full regression re-run beyond the above was triggered by this
checklist's step 2.

## 4. Known pre-existing issue, not fixed here

`v_publication_trends` sums citations **per author row**, not per
distinct paper — a multi-author paper inflates a department's citation
total once per co-author in that department. Pre-existing, unrelated to
the year-rule substitution (which only changes *which* department a row
lands under, not the citation-sum shape). Follow-up, not part of this
release.

## 5. Deploy order

1. **Migration `20261205b_department_attribution_year_rule.sql` — applied
   on Neon first** (by the repo owner, not from this session).
2. **Code deployed immediately after.** The code never references
   `department_for_paper()` before it exists — it's additive
   (`CREATE OR REPLACE`) on top of already-applied Slice 1 schema
   (`Department.EstablishedYear`/`PredecessorDepartmentID`, already
   populated on production for DepartmentID 4 → 3).
3. **Push** — fast-forward `main` to this branch and push (exact
   commands below), once given the go-ahead.
4. **Confirm Render (backend) and Vercel (frontend) both redeploy** from
   the new `main`.
5. **Smoke test** — see below.

## 6. Post-deploy smoke test

(To be run once the migration is applied and Render/Vercel finish
building.)

- **Departments page / dashboard department cards**: Software
  Engineering's paper count is **lower** than before this release (its
  pre-2024 papers moved away), Computer Science's is **higher**
  (gained them); IT and Networks department cards are **unchanged**.
- **Public departments page** (`/u/<tenant>/departments/`): same
  SE-lower/CS-higher shift for the department(s) it exposes.
- **Excel export, Departments sheet**: same shift reflected in the
  exported numbers.
- **An SE Head of Department** still sees **all** of their current
  members' papers (including the pre-2024 ones now counted under CS) —
  confirms the access fence was correctly left untouched.

## 7. Rollback plan

**Database:** run `backend/reports/rollback_views_2026-12-06.sql` on
Neon — restores the exact pre-migration production definitions of
`v_department_stats`/`v_publication_trends`/`v_paper_details` and drops
`department_for_paper()`.

**Code:** revert the merge on `main`:
```bash
git revert 82112f2a15c6c1c8ea835e7711fe7cf325cc1e22   # year-rule scope change
```
(This branch fast-forwards onto `main` — a plain `merge --ff-only`, not
a merge commit — so reverting just this one commit is sufficient; the
earlier Slice 1-3 commits are additive/unused-at-runtime and don't need
reverting on their own.)

Order matters: roll back the **code** first if the migration has
already been applied and must stay (the old code never references
`department_for_paper()`, so it tolerates the function/views existing
unused); or run the **view rollback SQL** first if the DB must revert
immediately and the code can follow — either order is safe since
neither side errors on the other's absence.

## 8. Push commands (run only after explicit approval — gated on "MIGRATION APPLIED")

```bash
git push origin department-attribution
git checkout main
git merge --ff-only department-attribution
git push origin main
```

Then report, per the standing convention:
```bash
git log --oneline -5 main
git rev-parse main origin/main
git status --short
```
