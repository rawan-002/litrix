# Rankings/quartile policy release plan (2026-12-12)

Release order for the "SCImago SJR Best Quartile, in the paper's own
publication year" rankings policy. Each step lists its verify step and
what breaks in production if that step is skipped or run out of order.
**Every command below targets production (`DATABASE_URL` set) and is run
by the user, not by this tool** — this file is the checklist, not an
automation script. Run `tools/run_migration.py` for SQL files;
`--target-test` is for rehearsing against `litrix_mt_test` first, which
every step below should be rehearsed against before it is ever run here.

All apply tools default to dry-run; `--apply --confirm` together are
required to actually write. All apply tools refuse to run against an
empty `DATABASE_URL` unless `--local` is passed (`litrix_db.require_explicit_local()`).

## 1. Function migration

```
python tools/run_migration.py migrations/20261212_paper_quartile_function.sql
```

Creates `paper_quartile(p_journal_id, p_pub_year)` — the single choke
point every later step in this plan, and the already-pushed-but-not-yet-
deployed `analytics/*.py` code, depends on.

**Verify:** `migrations/20261212_paper_quartile_function_verify.sql`
(confirms the function exists with the right signature/volatility) plus
a manual spot check: `SELECT paper_quartile(<a known JournalID>, <a known PubYear>);`
against a journal you know is in SCImago for that year.

**What breaks if skipped:** nothing yet — the function isn't referenced
by anything in production until step 5 (views) and step 6 (code) land.
But every later step in this plan either calls `paper_quartile()` directly
(step 6's Django code, step 5's views) or exists specifically to feed it
clean data (steps 3, 4, 7) — skip this step and steps 5/6 fail outright
with `function paper_quartile(integer, integer) does not exist`.

## 2. Archive table migration

```
python tools/run_migration.py migrations/20261212_journal_rankings_archive.sql
```

Creates `JournalRankingsArchive` (mirrors `JournalRankings`'s columns +
`ArchiveRunID`/`ArchivedAt`/`RevertedAt`) — the destination table
`apply_archive_non_scimago_rankings.py` (step 7) moves rows into. Pure
`CREATE TABLE IF NOT EXISTS`, no data touched.

**Verify:** `migrations/20261212_journal_rankings_archive_verify.sql`
(table + column + index checks).

**What breaks if skipped:** step 7 fails immediately with
`relation "JournalRankingsArchive" does not exist` — it has no fallback
path. Nothing else depends on this table, so skipping it only blocks
step 7, not steps 3-6.

## 3. SCImago import apply

```
python import_scimago_rankings.py prepare
python import_scimago_rankings.py apply reports/import_scimago_rankings/candidates.csv --apply --confirm --run-id <id>
```

Imports missing `Source='SCImago'` `JournalRankings` rows (from the
`scimagojr<YEAR>.csv` files) for journal/year combinations
`paper_quartile()` will need. Backed by `ScimagoImportAudit`
(`migrations/20261212_scimago_import_audit.sql` — apply that migration
first if not already on production; it's a prerequisite of this apply
tool, not a separate numbered step here, since it's pure infrastructure
with nothing else depending on it).

**Verify:** `migrations/20261212_scimago_import_audit_verify.sql`, plus
re-running `prepare` afterward — the new `candidates.csv` should be much
smaller (ideally empty) since the gaps it found are now filled.

**What breaks if skipped:** `paper_quartile()` (step 1) is already live
in the DB by this point in the release, but for every (JournalID,
PubYear) this step would have filled, it now returns `NULL` instead of
the real quartile — i.e. this step is a *data completeness* prerequisite,
not a hard dependency: nothing crashes, but every dashboard/export that
switches to `paper_quartile()` in steps 5-6 shows MORE papers as
"unranked" than it should, specifically the ~12 journals the impact
report already identified as "not yet in SJR in the paper's year" plus
any other gap this import would have closed. Running step 5/6 before
this step is safe to do (no crash) but means a visibly worse quartile
count on day one, self-correcting once this step runs.

## 4. ISSN fill apply

```
python apply_journal_issnl_fill.py --target-test prepare --per-paper-audit reports/paper_venue_audit_2026-12-11_v2/per_paper.csv   # rehearsal
python apply_journal_issnl_fill.py prepare --per-paper-audit reports/paper_venue_audit_2026-12-11_v2/per_paper.csv
python apply_journal_issnl_fill.py apply reports/journal_issnl_fill/candidates.csv --apply --confirm --run-id <id>
```

Fills `Journals."IssnL"` for rows with no `ISSN_Print`/`ISSN_Online` that
the venue audit can resolve unambiguously (see
`migrations/20261212_journal_issnl_fill_support.sql`, applied as part of
this tool's own first `prepare` run if not already present — same
"infrastructure, not separately numbered" treatment as step 3's audit
table). This is the fix for the 62-of-152 "Journals row has no ISSN"
quartile losses the impact report found — of the 152 originally changed
papers, this step (plus step 3) accounts for the 62 (ISSN gap) + 12
(journal not yet in SJR for that year); the remaining ~90 are genuine
publication-year differences the new policy is supposed to produce and
are not something any apply step "fixes".

**Verify:** re-run `quartile_policy_impact_report.py --simulate-issn-fill`
and confirm the simulated numbers match what `apply` actually wrote (spot
check a handful of `JournalID`s against `JournalIssnFillAudit`).

**What breaks if skipped:** same shape as step 3 — no crash, but every
Journals row this would have resolved continues to have no ISSN at all,
so SJR lookups keyed on ISSN (anything that joins on ISSN rather than
JournalID — not `paper_quartile()` itself, which keys on `JournalID`
directly) keep missing those journals. This step is independent of step
3 (different gap, same symptom category) and can run before or after it.

## 5. View migrations

```
python tools/run_migration.py migrations/20261212_quartile_policy_views.sql
```

Replaces the `LATERAL` "latest `JournalRankings` row wins, regardless of
the paper's own year" rule with `paper_quartile(rp."JournalID", rp."PubYear")`
in `v_top_papers`, `v_paper_details`, `v_department_stats`,
`v_researcher_stats`, `v_publication_trends`. Rebased verbatim on
`reports/views_dump_before_quartile_policy_2026-12-12.txt`; rollback
(`migrations/20261212_quartile_policy_views_rollback.sql`) restores the
exact pre-policy definitions from that same dump.

**Verify:** `migrations/20261212_quartile_policy_views_verify.sql` run
BOTH before and after, diffed — every row count must be identical; the
two `mismatches_*` checks (only meaningful after) must both return 0.
Rehearsed against the `litrix_mt_test` harness in
`test_quartile_policy_views_migration.py` (12/12 assertions passing) —
that test is also what caught that `paper_quartile()`'s `text` return
type needed an explicit `::character varying(5)` cast in `v_top_papers`/
`v_paper_details`, since `CREATE OR REPLACE VIEW` refuses to change an
existing column's type; without that cast this step fails outright on
production with `cannot change data type of view column "quartile"`,
not silently.

**What breaks if skipped:** the 5 views keep computing quartile from
whichever `JournalRankings` row sorts last by year regardless of the
paper's `PubYear` — i.e. production keeps showing the OLD, already-known-
wrong quartile numbers (the whole reason this policy project exists)
while steps 1-4's data fixes and step 6's new Django/export code (which
already calls `paper_quartile()` directly in its own raw SQL, bypassing
these views entirely) show the NEW numbers — a visible split between
dashboard pages backed by these 5 views and pages backed by step 6's
code, until this step runs.

## 6. Push code

Deploy the backend. `analytics/views.py`, `exports.py`, `public_views.py`,
`researcher_views.py`, `campaign_views.py`, `my_reports_views.py` already
call `paper_quartile(rp."JournalID", rp."PubYear")` directly in their own
raw SQL (not through the 5 views) — this step is deploying that
already-written code to Render, not writing new code.

**Verify:** `python manage.py check` before pushing; after deploy, hit a
few endpoints each of the 6 touched files backs (e.g. the public
dashboard KPIs, a researcher profile, a department export) and confirm
the Q1-Q4 counts move the way the impact report predicted, not the old
numbers.

**What breaks if skipped:** nothing breaks (the OLD deployed code doesn't
reference `paper_quartile()` at all) — this step is purely "ship the fix
that depends on steps 1-4 already being live." Pushing this code BEFORE
step 1 (the function migration) is the one truly dangerous misordering in
this entire plan: every one of those 6 files' raw-SQL queries would fail
at the database with `function paper_quartile(integer, integer) does not
exist` on literally every request that touches quartile data — step 1
must be live in production before this deploy goes out, no exceptions.

## 7. Archive non-SCImago apply

```
python apply_archive_non_scimago_rankings.py archive --apply --confirm --run-id <id>
```

Moves every `JournalRankings` row with `Source <> 'SCImago'`
(`Source='Scopus'` from `scopus_attribution_fix.py`, and the mislabeled-
`RankingYear` lowercase `Source='scimago'` from `enrich_quartiles.py`)
into `JournalRankingsArchive`, reversibly (`revert <run_id> --confirm`
restores them with their original `RankingID`).

**Verify:** `migrations/20261212_journal_rankings_archive_verify.sql`
plus `SELECT COUNT(*) FROM "JournalRankings" WHERE "Source" <> 'SCImago'`
→ expect 0 after this step.

**What breaks if skipped:** nothing in `paper_quartile()`'s own results —
it already filters to `Source = 'SCImago'` and ignores these rows
entirely (see the function's own comment). This step is purely cleanup:
skipping it leaves stale non-SCImago rows sitting in the live table where
any FUTURE query/view/export that is written without going through
`paper_quartile()` (i.e. doesn't yet exist, or is added later without
following this policy) could read one of them and silently reproduce the
old wrong-quartile bug. Running this step is what makes that class of
future bug structurally impossible rather than just "currently avoided."
Deliberately last in this order, after steps 5-6 are confirmed working on
real `paper_quartile()`-based code, specifically so a mistake found in
steps 1-6 can still be investigated against the full, unarchived
`JournalRankings` history before this step makes that history hard to
see (archived, not deleted; `--revert` exists; but easier to debug
before archiving than after).
