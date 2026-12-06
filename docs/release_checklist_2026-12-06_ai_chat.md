# Release 2026-12-06 — Litrix AI Chat: Scope/Identity/Self-Stats Fix — Deploy Checklist

Branch `ai-chat-scope-fix`, built off `main` at `e2a183c3bd840791b9d7ce6c5558e4aa39cf6cec`
(the Department Attribution Year Rule release, already merged/pushed/applied
on Neon).

## 1. What changed

```
backend/analytics/ai_tools.py       | new _dept_attributed_exists_clause(),
                                       get_overview_stats()/get_publication_trend()
                                       rewired to it, find_researcher() gains
                                       q1_papers, new get_my_stats()/
                                       get_public_institution_totals()
backend/analytics/ai_views.py       | _SELF_SCOPED_TOOLS/_NONE_SCOPE_ONLY_TOOLS,
                                       _caller_identity(), identity always
                                       injected into the system prompt,
                                       'none'-scope refusal rewording,
                                       user_id threaded through
                                       _run_tool_call/answer_question/chat
backend/analytics/public_views.py   | _compute_kpis() extracted out of
                                       kpis() (shared, no SQL duplication)
backend/analytics/views.py          | overview()'s kpi_sql/cit_sql HoD
                                       filter made attribution-aware
                                       (department_for_paper()); pend_sql/
                                       top_papers_sql deliberately unchanged
backend/analytics/tests/test_ai_chat_scope_fix.py | new, 30 tests
```

### Root problem fixed

Production report (Researcher role): "how many books do we have" refused
with "no permission for university-wide totals"; "how many books do I
have" refused with "I can't retrieve a personal count... I don't have
permission to view individual user totals" — both false. No self-scoped
tool existed for ANY role (not just Researcher), and the `'none'`-scope
system-prompt wording over-generalized "no permission" to tools
(`find_researcher`) that were never actually gated.

### Fixes, by item

1. **Role/scope table** — Admin/Dean → `'all'`; HoD → `'dept'` (or
   `'none'` with no resolvable department); Researcher → `'none'`.
   Unchanged by this release; documented in the approved plan.
2. **`get_my_stats`** (new) — no model-supplied arguments, `user_id`
   forcibly server-injected (same enforcement pattern as `tenant_id`/
   `department_id`, see `_SELF_SCOPED_TOOLS` in `_run_tool_call`).
   Returns papers (AAV), venue split incl. books/book chapters, Q1-Q4,
   citations, h-index (via the same `H_INDEX_PER_USER_SQL`
   `public_views.researcher_profile()` uses), per-year counts, and a
   pending-verification count. Available at every scope, including
   Researcher. `user_id=None` (should never happen in practice) returns a
   structured error immediately — no query is attempted.
3. **Identity in the system prompt** — `_caller_identity()` returns
   display name + role only (Scholar name, then a genuine English
   first/last — **never** the `get_full_name()` email fallback). The
   identity line, and the "I/my/me → get_my_stats" instruction, are now
   **always** present in the prompt, even when identity resolves to
   `None` (falls back to "the signed-in user").
4. **Public-equivalent totals for Researcher scope** — new
   `get_public_institution_totals` tool, visible only at `'none'` scope,
   reuses `public_views._compute_kpis()` verbatim (no duplicated SQL).
   "Enabled" = `Tenant.Status = 'active'` (confirmed: no dedicated flag
   exists anywhere in the schema).
5. **`find_researcher`** — added `q1_papers` (confirmed exposed at the
   same tier by the public researcher-profile endpoint's `stats.q1_papers`).
   Did **not** add a venue split — the public profile endpoint exposes no
   `VenueType` at all, aggregated or per-paper.
6. **Refusal wording** — the `'none'`-scope system-prompt note now names
   exactly which tools are out of scope and what the user can ask instead
   (their own stats, a named researcher, or public-dashboard totals),
   replacing the old blanket "you don't have permission" framing.
7. **Department attribution coverage** — `get_overview_stats`/
   `get_publication_trend`'s department fence switched from plain
   current-membership to `department_for_paper()`-attributed (matching
   `get_department_stats`/`compare_departments`), via new
   `_dept_attributed_exists_clause()`. The pre-existing sibling
   `_dept_author_exists_clause()` is untouched (still the correct ACCESS
   fence, still exercised directly by
   `test_department_attribution_year_rule.py`).

   **Follow-on decision** (this release): `views.py`'s HoD dashboard
   `overview()` KPI strip had the identical inconsistency —
   `kpi_sql`/`cit_sql` (paper/Q1/venue counts, citations) now also go
   through `department_for_paper()`, so the strip matches the Departments
   page for the same department. `pend_sql` (pending-verification backlog)
   and `top_papers_sql` (top-cited paper list) are **unchanged on
   purpose** — a HoD must still see/act on every paper their *current*
   team can claim, regardless of which department the year rule attributes
   it to for counting.
8. **Test matrix** — see `test_ai_chat_scope_fix.py` (30 tests, listed
   below).

## 2. Database changes

**None.** `department_for_paper()` was already applied to Neon as part of
the 2026-12-06 Department Attribution release (`e2a183c3`). This release
is pure application-layer Python — no new migration.

## 3. Checks run (local only — never production/Neon)

| Check | Result |
|---|---|
| `git status` before commit | Only the intended 5 files staged; pre-existing unrelated untracked WIP left untouched |
| Line endings | `git ls-files --eol` confirms `ai_tools.py`/`ai_views.py`/`public_views.py`/`views.py` are `i/lf w/lf` in the index and working tree — no normalization needed or performed |
| `python -m py_compile` on every touched file | Clean |

### Backend tests (real local DB `::1:5433/litrix_mt_test`, never Neon)

| Suite | Result |
|---|---|
| `analytics/tests/test_ai_chat_scope_fix.py` (new) | 30/30 |
| `analytics/tests/test_department_attribution_year_rule.py` (regression) | 10/10 |
| `analytics/test_tenant_isolation.py` (regression, mocked-cursor) | 26/26 |
| `public_views.kpis()` end-to-end smoke test (via `RequestFactory`, post-`_compute_kpis()` extraction) | identical JSON shape, confirmed by hand |

`test_ai_chat_scope_fix.py` covers: `get_my_stats` (venue split, Q1-4,
citations, h-index, per-year, pending count, tenant isolation,
`user_id=None` structured-error-no-query), `find_researcher`'s
`q1_papers`, `get_overview_stats`/`get_publication_trend`'s
attribution fix, `get_public_institution_totals` (active/inactive
tenant), `_caller_identity` (never leaks email, Arabic-name guard,
always-present identity note even with no name/role), `_tool_schema`
visibility per scope, `_run_tool_call`'s `user_id` injection (a
hallucinated model-supplied `user_id` never wins), and — via a transient,
rolled-back `v_top_papers`/`v_department_stats` stand-in (neither exists
on `litrix_mt_test`) — `views.overview()`'s HoD strip matching the
Departments page on paper count while still surfacing a pre-2024 member's
paper in the pending/top-papers lists.

## 4. Known pre-existing items, not touched here

- `affiliation_verifier.py`'s admin-review filter stays non-year-aware
  (deliberately deferred in the earlier Department Attribution release).
- `views.py`'s `pend_sql`/`top_papers_sql` remain current-membership-only
  by explicit decision (see item 7 above) — not a bug.

## 5. Deploy order

1. **No migration step** — `department_for_paper()` already live on Neon.
2. **Push code** (fast-forward `main`, same pattern as the prior release),
   confirm Render redeploys.
3. **Smoke test** — see below.

## 6. Post-deploy smoke test (per role)

- **Researcher**: ask "how many books do I have" → answered via
  `get_my_stats` (own book count), never a refusal. Ask "how many books
  does the college have" → either a real number via
  `get_public_institution_totals` (if this tenant's public dashboard is
  active) or an explicit "this institution's public dashboard isn't
  active right now" — never a generic "no permission".
- **HoD**: ask "how many papers does my department have" → the number
  must match that department's card on the Departments page exactly
  (both now go through `department_for_paper()`). The HoD's own dashboard
  pending-review/top-papers lists must still show every paper their
  *current* team members have, including any pre-year-boundary paper.
- **Dean/Admin**: ask "compare departments" → `compare_departments`
  answers with the full per-department ranking table, unchanged from
  before this release.
- **Every role**: ask "my Q1 papers" / "my h-index" → answered via
  `get_my_stats`, never "I can't retrieve a personal count".

## 7. Rollback plan

Revert the commit(s) on `main`:
```bash
git log --oneline main   # identify this release's commit(s)
git revert <sha>
```
Pure application-layer change, no schema/view rollback needed — the
reverted code simply stops calling `department_for_paper()` from the two
newly-wired chat tools and the `overview()` KPI strip, and the two new
chat tools (`get_my_stats`/`get_public_institution_totals`) disappear
from the tool schema. Nothing to undo in the database.
