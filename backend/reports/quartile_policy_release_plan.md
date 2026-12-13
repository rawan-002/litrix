# Rankings/quartile policy release plan (2026-12-12, reordered 2026-12-13)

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
Against production, every apply tool (`apply_journal_issnl_fill.py`,
`import_scimago_rankings.py`, `apply_archive_non_scimago_rankings.py`)
is run the same way: `DATABASE_URL=<production-url>` plus
`LITRIX_ALLOW_PROD=1` in the environment (`litrix_db.guard_host()`
refuses any non-local host otherwise) — `--target-test` is only for
rehearsing against `litrix_mt_test`, never required to reach production.
`apply_journal_issnl_fill.py` and `import_scimago_rankings.py` also
refuse outright (`prepare`/`apply`/`revert` all exit 1, pointing at the
exact migration file) if their own required schema — `Journals."IssnL"`
+ `JournalIssnFillAudit` for the former, `ScimagoImportAudit` +
`ScimagoImportAudit."MatchedIssn"` for the latter — isn't already
applied; neither tool ever creates that schema itself.

**Order note 1:** ISSN fill (step 3) must run BEFORE the SCImago import
(step 5), not after. `import_scimago_rankings.py` matches SJR rows
against a Journals row's `ISSN_Print`, `ISSN_Online`, AND `IssnL` (if
that column has a value) — so a Journals row that only gets its `IssnL`
*after* the import already ran was matched against nothing that run,
got no `Source='SCImago'` rows, and `paper_quartile()` returns `NULL`
for every paper linked to it. Running the import again later (it's
idempotent — safe to re-run) does pick those rows up once `IssnL` is
filled, so misordering isn't unrecoverable, just an avoidable round
trip: do step 3 first and the step 5 run below already covers it.

**Order note 2 (2026-12-13):** archiving non-SCImago rows (step 4) must
run BEFORE the SCImago import (step 5) — this is a hard, crash-not-just-
degraded dependency, unlike order note 1. Production has
`UNIQUE("JournalID", "RankingYear")` (`unique_journal_year`): ONE
`JournalRankings` row per year REGARDLESS of `Source`. A journal whose
`(JournalID, RankingYear)` slot is already occupied by a `Source='Scopus'`
or lowercase `Source='scimago'` row has no free slot for its SCImago row
until that row is archived out of the live table — this is exactly what
the very first production `import_scimago_rankings.py --apply` hit, as a
real `UniqueViolation` on `unique_rank_issn` that then led to discovering
`unique_journal_year` was blocking it too. `import_scimago_rankings.py`'s
pre-check now looks for ANY existing row at that slot, any `Source` —
if it's a non-SCImago row it skips as `blocked_by_other_source` (logged
and counted separately from an ordinary already-exists skip) rather than
crashing the INSERT — but a slot that's still blocked when step 5 runs
simply stays unranked until step 4 is (re)run and step 5 is re-run after
it (idempotent, safe to re-run, same as order note 1).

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
by anything in production until step 6 (views) and step 7 (code) land.
But every later step in this plan either calls `paper_quartile()` directly
(step 7's Django code, step 6's views) or exists specifically to feed it
clean data (steps 3, 4, 5) — skip this step and steps 6/7 fail outright
with `function paper_quartile(integer, integer) does not exist`.

## 2. Archive table migration

```
python tools/run_migration.py migrations/20261212_journal_rankings_archive.sql
```

Creates `JournalRankingsArchive` (mirrors `JournalRankings`'s columns +
`ArchiveRunID`/`ArchivedAt`/`RevertedAt`) — the destination table
`apply_archive_non_scimago_rankings.py` (step 4) moves rows into. Pure
`CREATE TABLE IF NOT EXISTS`, no data touched.

**Verify:** `migrations/20261212_journal_rankings_archive_verify.sql`
(table + column + index checks).

**What breaks if skipped:** step 4 fails immediately with
`relation "JournalRankingsArchive" does not exist` — it has no fallback
path. Nothing else depends on this table, so skipping it only blocks
step 4, not the others.

## 3. ISSN fill apply

```
python apply_journal_issnl_fill.py --target-test prepare --per-paper-audit reports/paper_venue_audit_2026-12-11_v2/per_paper.csv   # rehearsal
python apply_journal_issnl_fill.py prepare --per-paper-audit reports/paper_venue_audit_2026-12-11_v2/per_paper.csv
python apply_journal_issnl_fill.py apply reports/journal_issnl_fill/candidates.csv --apply --confirm --run-id <id>
```

Fills `Journals."IssnL"` for rows with no `ISSN_Print`/`ISSN_Online` that
the venue audit can resolve unambiguously. Requires
`migrations/20261212_journal_issnl_fill_support.sql` (adds `IssnL` +
`JournalIssnFillAudit`) already applied — `prepare`/`apply`/`revert` all
check for it themselves and refuse with the exact command to run if it
isn't there; none of them ever create that schema on their own. This is
the fix for the ISSN-gap quartile losses the impact report found (62 of
the original 152; a further ~60 found on re-simulation after the shared
ISSN extractor fix — see `classification/scimago_import.py`'s
`extract_journal_issns()`/`split_issn_field()`). The remaining genuine
publication-year differences are the new policy working as intended, not
something any apply step "fixes"; journals not yet in SCImago for the
paper's own year stay unranked **by design** under the new policy — no
apply step in this plan is meant to change that, see step 5's note.

**Verify:** re-run `quartile_policy_impact_report.py --simulate-issn-fill`
and confirm the simulated numbers match what `apply` actually wrote (spot
check a handful of `JournalID`s against `JournalIssnFillAudit`).

**What breaks if skipped, or if run AFTER step 5:** every Journals row
this would have resolved continues to have no ISSN at all (no crash —
SJR lookups keyed on ISSN just keep missing those journals), AND, if
step 5 already ran, those rows missed that import pass too — they won't
get a `Source='SCImago'` row until step 5 is re-run after this one. See
order note 1 above.

## 4. Archive non-SCImago apply

```
python apply_archive_non_scimago_rankings.py --target-test archive          # rehearsal, dry-run
python apply_archive_non_scimago_rankings.py --target-test archive --apply --confirm --run-id <id>
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 python apply_archive_non_scimago_rankings.py archive
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 python apply_archive_non_scimago_rankings.py archive --apply --confirm --run-id <id>
```

**Moved here from last in the plan on 2026-12-13** — see order note 2
above. Moves every `JournalRankings` row with `Source <> 'SCImago'`
(`Source='Scopus'` from `scopus_attribution_fix.py`, and the mislabeled-
`RankingYear` lowercase `Source='scimago'` from `enrich_quartiles.py`)
into `JournalRankingsArchive`, reversibly (`revert <run_id> --confirm`
restores them with their original `RankingID`), freeing every
`(JournalID, RankingYear)` slot step 5's import needs.

Every dry-run (and the real run) also prints how many official-set
papers (`"AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL`)
would lose their CURRENT quartile — go from showing a quartile to
showing none, under the dashboard's existing `LATERAL` rule still live
until step 6 — the moment this archive runs
(`count_official_set_papers_losing_quartile()`). That gap closes paper-
by-paper as step 5 imports a real `Source='SCImago'` row for each freed
slot, and fully once step 6's views (or step 7's already-`paper_quartile()`-
based code) are live — run step 5 immediately after this step, not days
later, to keep that visible gap short.

**Verify:** `migrations/20261212_journal_rankings_archive_verify.sql`
plus `SELECT COUNT(*) FROM "JournalRankings" WHERE "Source" <> 'SCImago'`
→ expect 0 after this step.

**What breaks if skipped:** step 5's pre-check logs every blocked slot as
`blocked_by_other_source` and skips it rather than crashing, but every
one of those papers stays unranked under the new policy until this step
runs and step 5 is re-run — the exact data-completeness gap step 3/5's
own "what breaks" sections describe, just for a different cause (a
slot still occupied by a non-SCImago row, not a missing ISSN).

## 5. SCImago import apply

```
python import_scimago_rankings.py prepare
python import_scimago_rankings.py apply reports/scimago_import/candidates.csv --apply --confirm --run-id <id>
```

Imports missing `Source='SCImago'` `JournalRankings` rows (from the
`scimagojr<YEAR>.csv` files) for journal/year combinations
`paper_quartile()` will need, matching each SJR row's ISSN against a
Journals row's `ISSN_Print`, `ISSN_Online`, or `IssnL` (whichever are
set — this is why step 3 must run first). The inserted row's own `"Issn"`
is always `NULL` (production's `unique_rank_issn` constraint allows only
one row per ISSN value, and a journal's own ISSN repeats across every one
of its `RankingYear` rows) — the matched ISSN is recorded in
`"ScimagoImportAudit"."MatchedIssn"` instead, purely for traceability;
`paper_quartile()` never reads it. The pre-check looks for ANY existing
row at the candidate's `(JournalID, RankingYear)` slot, any `Source` —
already `SCImago` is skipped as `skip_already_exists` (idempotent
re-run); a different `Source` is skipped as `blocked_by_other_source`
(this is why step 4 must run first — see order note 2). Requires
`migrations/20261212_scimago_import_audit.sql` (`ScimagoImportAudit`) AND
`migrations/20261213_scimago_import_audit_matched_issn.sql`
(`"MatchedIssn"` column) already applied — `apply`/`revert` check for
both themselves and refuse with the exact command to run if either isn't
there; this tool never creates that schema on its own.

**Verify:** `migrations/20261212_scimago_import_audit_verify.sql` and
`migrations/20261213_scimago_import_audit_matched_issn_verify.sql`, plus
re-running `prepare` afterward — the new `candidates.csv` should be
smaller, reflecting the gaps steps 3-4 just closed, and the dry-run's
`would_block_by_other_source` count should be 0 if step 4 fully ran.

**What breaks if skipped:** `paper_quartile()` (step 1) is already live
in the DB by this point in the release, but for every (JournalID,
PubYear) this step would have filled, it now returns `NULL` instead of
the real quartile — i.e. this step is a *data completeness* prerequisite,
not a hard dependency: nothing crashes, but every dashboard/export that
switches to `paper_quartile()` in steps 6-7 shows more papers as
"unranked" than it should. Running step 6/7 before this step is safe to
do (no crash) but means a visibly worse quartile count on day one,
self-correcting once this step runs. **This step does NOT, and is not
meant to, fix journals the impact report found that weren't yet in SJR
for the paper's own publication year** — under the policy those are
correctly unranked; this step only imports SCImago data that actually
exists, it can't manufacture a ranking SCImago never published.

## 6. View migrations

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
while steps 1-5's data fixes and step 7's new Django/export code (which
already calls `paper_quartile()` directly in its own raw SQL, bypassing
these views entirely) show the NEW numbers — a visible split between
dashboard pages backed by these 5 views and pages backed by step 7's
code, until this step runs.

## 7. Push code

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
that depends on steps 1-5 already being live." Pushing this code BEFORE
step 1 (the function migration) is the one truly dangerous misordering in
this entire plan: every one of those 6 files' raw-SQL queries would fail
at the database with `function paper_quartile(integer, integer) does not
exist` on literally every request that touches quartile data — step 1
must be live in production before this deploy goes out, no exceptions.
