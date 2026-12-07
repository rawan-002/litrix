# Release 2026-12-07 — Citation-Counting Standard (Slice 1 of 3) + run_readonly_sql.py fix — Deploy Checklist

`main` fast-forwarded from `4ae7cdd` to `996fa73` (pushed by the user from PowerShell). Built by rebasing `citation-counting-standard-slice1` onto `readonly-sql-runner` (disjoint files, clean rebase, no conflicts), then fast-forwarding `main` onto the rebased tip:

```
git log --oneline 4ae7cdd..996fa73
996fa73 Rebuild citation-counting rollback verbatim from the production view dump
f3fc334 Citation-counting standard, Slice 1: department-level views + counting fixes
0837936 Skip empty/comment-only statements in run_readonly_sql.py
91b68ba Add tools/run_readonly_sql.py: read-only .sql file runner with a per-statement refusal guard
```

## 1. What changed in production

```
git diff --stat 4ae7cdd..996fa73
 9 files changed, 1246 insertions(+), 52 deletions(-)
```

**Citation-counting standard (Slice 1 of 3):**
- `v_department_stats`: `dept_papers` now requires `AffiliationVerified = TRUE`; `total_citations` comes from a `DISTINCT (department, PaperID)` per-paper sum via `department_for_paper()`, never `SUM(v_researcher_stats.total_citations)` (the old fan-out source). `total_researchers`/h-index columns unchanged.
- `v_publication_trends`: `DISTINCT (department, PaperID, year)` before aggregating; `LEFT JOIN LATERAL` for the latest journal ranking (Q1 test); verified-only.
- `v_researcher_stats`: the plain `JournalRankings` join (which fanned out `total_citations` across every ranking year) is now a `LEFT JOIN LATERAL (... ORDER BY "RankingYear" DESC NULLS LAST, "Source" LIMIT 1)`. Existing columns keep their prior meaning — `total_citations` is `SUM(v_paper_citations.citations)` over every linked paper, any affiliation/verification status (**not** a Google Scholar profile total — see note below). Two new trailing columns appended: `verified_total_papers`/`verified_total_citations` (per-paper, `AffiliationVerified = TRUE` only).
- `backend/analytics/views.py`: `classified_papers()` and `yearly_breakdown()` now count via `department_for_paper()`, verified-only; a cross-department paper counts once per department (not first-author-only, as before).
- `frontend/.../departments.component.ts`: the "all departments" header row now uses a university-level total from the backend (`overviewTotals()`, each paper counted once), never a client-side sum of department rows.

**`backend/tools/run_readonly_sql.py` fix (unrelated to the above, shipped in the same release):**
- A trailing comment block after a `.sql` file's last real statement's `;` (or a comment block followed by a stray bare `;`) used to reach `cur.execute()` as its own empty fragment, raising `can't execute an empty query` — surfaced by a real run of `20261208_citation_counting_standard_verify.sql`, which ends exactly that way. `is_empty_or_comment_only()` now filters both shapes out before they ever reach the cursor. New test suite `backend/tools/test_run_readonly_sql.py` (16 checks, subprocess-driven against `litrix_mt_test`).

## 2. Production migration — ALREADY APPLIED and verified by the user on Neon

`backend/analytics/migrations/20261208_citation_counting_standard.sql`, applied directly via `run_readonly_sql.py` against production, outside this session. User-confirmed corrected numbers (TRUE/verified-only):

| Unit | Papers | Citations | Q1 |
|---|---|---|---|
| CS | 814 | 18,733 | 204 |
| IT | 198 | 5,477 | 49 |
| NS | 70 | 811 | 13 |
| SE | 76 | 979 | 29 |
| **University total** | **1,091** | **23,584** | **284** |

This is the same migration's forward file that was fixture-tested locally (30/30 checks) before being applied to production. No other migration is part of this release.

### Rollback file

`backend/analytics/migrations/20261208_citation_counting_standard_rollback.sql` — rebuilt **verbatim** from a live production dump (`backend/reports/views_dump_before_citation_standard_2026-12-07.txt`, captured via `run_readonly_sql.py` before the migration was applied), not retyped from older repo migration files. Confirmed via `pg_depend` on production: the only dependency among the three views is `v_department_stats -> v_researcher_stats`; no other view depends on any of the three. Statement order (matches the confirmed dependency order exactly):

```
DROP VIEW IF EXISTS v_department_stats;
DROP VIEW IF EXISTS v_researcher_stats;

CREATE VIEW v_researcher_stats AS ...       -- loses verified_total_papers/verified_total_citations
CREATE VIEW v_department_stats AS ...       -- depends on v_researcher_stats, recreated after it
CREATE OR REPLACE VIEW v_publication_trends AS ...  -- column list never changes, plain REPLACE
```
`v_researcher_stats`/`v_department_stats` must be `DROP`+`CREATE`, not `CREATE OR REPLACE`, because Postgres refuses to drop trailing columns via `REPLACE` (confirmed empirically: `cannot drop columns from view`) — going back loses the two new `verified_total_*` columns.

### Terminology correction (no change to the fix itself)

`v_researcher_stats.total_citations` is `SUM(v_paper_citations.citations)` over every linked paper (inflated pre-fix by the plain `JournalRankings` join's fan-out) — a per-paper source, **not** a Google Scholar profile/lifetime total. The migration's own SQL comments stated this correctly throughout; an earlier commit message in this branch's history ("Scholar-sourced") mischaracterized it and was corrected in a later commit (`996fa73`).

## 3. Checks run (local, against `::1:5433/litrix_mt_test` only — never production/Neon)

| Check | Result |
|---|---|
| Rebase `citation-counting-standard-slice1` onto `readonly-sql-runner` | Clean, no conflicts (disjoint files) |
| `git diff --stat origin/main..HEAD` after rebase | Exactly the expected 9 files, nothing missing or duplicated |
| `py_compile` on `analytics/views.py` + `tools/run_readonly_sql.py` | OK |
| Fast-forward `main` onto rebased tip | Fast-forward, no merge commit |

### Test suites

| Suite | Result |
|---|---|
| `backend/tools/test_citation_counting_standard.py` (fixture: cross-dept paper, verified/unverified mix, multi-year rankings) | PASS — 30/30, including the 3 rollback-restores-byte-for-byte checks |
| `backend/tools/test_run_readonly_sql.py` (subprocess-driven: trailing comment, mid-file comment+stray `;`, comment-only file, happy path, write-keyword refusal, false-positive avoidance) | PASS — 16/16 |

Re-ran both suites after the rebase (not just before) to confirm nothing shifted when `run_readonly_sql.py`'s fix commit landed underneath the citation-counting commits.

## 4. Post-deploy smoke tests

1. **Departments page** — load `/departments` (or the equivalent authenticated route), confirm each department card shows the corrected TRUE-only numbers from §2 (CS 814/18,733/204, IT 198/5,477/49, NS 70/811/13, SE 76/979/29).
2. **Department header "all departments" row** — confirm it shows **1,091 papers / 23,584 citations** (the university-level, backend-computed total, not a client-side sum of the four department rows — the two already agree here, but the fix is in how it's computed, not just the displayed number).
3. **Trends chart** — open the publication-trends chart for at least one department, confirm Q1 counts and yearly paper/citation counts render without error and look consistent with the corrected totals (no sudden spike/drop from the old fan-out bug).
4. **Researcher profile** — spot-check one researcher's `total_citations` (any-paper, un-deduped — unchanged semantics) against their `verified_total_citations` (new column, verified-only) to confirm both are populated and the verified figure is ≤ the any-paper figure.
5. **Read-only check**:
   ```sql
   SELECT department_id, department_name, total_papers, total_citations, total_q1_papers
     FROM v_department_stats ORDER BY department_id;

   SELECT user_id, total_papers, total_citations, verified_total_papers, verified_total_citations
     FROM v_researcher_stats ORDER BY total_citations DESC LIMIT 5;
   ```

## 5. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous deploy (commit `4ae7cdd`).

Running the rollback SQL file (§2) restores the exact pre-release view definitions on Neon — required before or alongside a code rollback, since the pre-release code (`views.py`, `departments.component.ts`) does not expect the two new `verified_total_*` columns and the new counting semantics.

```bash
DATABASE_URL=postgres://... python backend/tools/run_readonly_sql.py backend/analytics/migrations/20261208_citation_counting_standard_rollback.sql
```
Note: despite the tool's name, the rollback file itself contains `DROP`/`CREATE VIEW` statements (not read-only `SELECT`s) — it is meant to be run directly via `psql`/Neon's SQL editor in one transaction, the same way the forward migration was applied. `run_readonly_sql.py` refuses `CREATE`/`DROP` as a matter of policy, so do not run the rollback file through it.

**Fallback (git-level, if this needs reverting after merge):**
```bash
git revert 996fa73      # Rebuild citation-counting rollback verbatim from the production view dump
git revert f3fc334      # Citation-counting standard, Slice 1: department-level views + counting fixes
```
(`0837936`/`91b68ba`, the `run_readonly_sql.py` tool and its fix, are independent of the citation-counting feature and do not need reverting alongside it.)
