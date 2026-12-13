# Venue relink release plan (2026-12-13)

Branch: `venue-relink`. Tools: `audit_paper_venue_links.py` (v3, ported
from `journals-normalization`), `audit_venue_relink.py` (new planner),
`apply_journal_rename_in_place.py` (ported), `apply_journal_merge.py`
(new), `apply_paper_relink.py` (new).

Standing rule for every step below: dry-run first, review its JSONL log
and printed summary, get explicit authorization before any
`--apply --confirm` against production. Nothing here is pushed to
Vercel/Render -- every tool in this plan is a standalone script that
writes directly to the domain tables the Django app already reads via
`paper_quartile()`/`department_for_paper()`. There is no "switch the
views over" step this time (unlike the earlier quartile-policy
release) -- the live dashboard reflects each write the moment its
transaction commits, since the quartile-policy views are already live
in production as of `main` `363b98a`.

## Order: rename -> merge -> relink

### Why this order

- **Rename first**: `apply_journal_rename_in_place.py` refuses (logs
  `merge_candidate`, never crashes) any row whose proposed clean name
  already exists on a DIFFERENT row -- which is exactly every row in
  one of `merge_candidates.csv`'s name-collision groups (e.g. the 7
  "Lecture notes in computer science" rows). Running rename first
  cleans up every NON-colliding `RENAME_IN_PLACE` row immediately and
  harmlessly skips the colliding ones -- nothing to undo later.
- **Merge second**: consolidates each collision/ISSN-duplicate group
  into one survivor BEFORE relink runs, so `apply_paper_relink.py`'s
  ISSN-based target matching (`audit_venue_relink.py`'s
  `find_relink_target()`, via `extract_journal_issns()` across
  ISSN_Print/ISSN_Online/IssnL) sees the smallest, cleanest possible
  set of live Journals rows -- fewer near-duplicate targets to choose
  between, and a correct preference for whichever row already holds
  the SCImago ranking.
- **Relink third**: reads the freshest ISSN index (post-merge) when
  deciding an existing target vs. a NEW one, and the freshest
  JournalRankings state when computing quartile now/after.
- **Optional follow-up (not a required step)**: after merge, a
  survivor that used to collide on name can usually be renamed to its
  clean name too (the collision is gone once the other members are
  merged away) -- a second `apply_journal_rename_in_place.py` pass
  against a freshly-regenerated `rename_proposals.csv` picks these up.
  Not required for correctness; cosmetic only.

## Step 0 -- generate the inputs (read-only, production)

```
# 1. Fresh venue audit (you run this -- no DATABASE_URL access this session).
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python audit_paper_venue_links.py
# -> reports/paper_venue_audit_2026-12-11_v2/{per_paper.csv,rename_proposals.csv,...}
#    (--refresh only if you want to ignore the disk cache and re-resolve
#    every DOI; otherwise the cache makes a re-run cheap)

# 2. Relink/merge planner, reading that run's output.
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python audit_venue_relink.py --audit-dir reports/paper_venue_audit_2026-12-11_v2
# -> reports/venue_relink_2026-12-13/{relink_proposals.csv,merge_candidates.csv,summary.json}
```

Review both CSVs by hand before anything below runs with `--apply`:
- `relink_proposals.csv`: every `TargetJournalID == 'NEW'` row (a brand
  new Journals row gets created) and every row whose `QuartileNow` !=
  `QuartileAfter` deserves a human look, since this is the whole point
  of the audit -- a paper's quartile is about to change.
- `merge_candidates.csv`: every `SurvivorJournalID` choice, and
  especially any `OverlappingRankingYears` entry (that ranking row gets
  archived, not kept, on the member).

## Step 1 -- rename

```
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python apply_journal_rename_in_place.py reports/paper_venue_audit_2026-12-11_v2/rename_proposals.csv
# review the dry-run JSONL log, then:
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python apply_journal_rename_in_place.py reports/paper_venue_audit_2026-12-11_v2/rename_proposals.csv --apply --confirm
```

**Verify**: `python tools/run_readonly_sql.py migrations/20261212_journal_rename_in_place_verify.sql`
(confirms `IssnL`/`JournalRenameAudit` schema); spot-check a handful of
renamed `JournalName` values; confirm the apply log's `merge_candidate`
count matches `merge_candidates.csv`'s name-collision group member
count (every colliding row should have been skipped here, not renamed).

**What changes on the live site**: renamed journals show their clean
name everywhere `Journals."JournalName"` is rendered (paper detail
pages, journal/venue listings, search). `ResearchPaper."JournalID"` and
every `JournalRankings` row are untouched, so **no quartile or
dashboard number moves at this step** -- purely a naming correction.

## Step 2 -- merge

```
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python apply_journal_merge.py reports/venue_relink_2026-12-13/merge_candidates.csv
# review the dry-run JSONL log, then:
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python apply_journal_merge.py reports/venue_relink_2026-12-13/merge_candidates.csv --apply --confirm
```

**Verify**: `python tools/run_readonly_sql.py migrations/20261213_journal_merge_audit_verify.sql`;
confirm total `ResearchPaper` row count is unchanged (papers were
repointed, never deleted); confirm every merged member's
`"MergedIntoJournalID"` is now set and no `JournalRankings` row
remains on a merged member for a year the survivor already had
(`OverlappingRankingYears` rows should now be in
`"JournalMergeAudit"."ArchivedRankings"`, not live); re-run
`count_official_set_papers_losing_quartile()`-style spot checks (or
just compare `summary.json`'s before/after official-set breakdown
against a fresh read of production) to confirm no paper's quartile
went DOWN as a side effect -- only up or unchanged is expected from a
merge onto a SCImago-ranked survivor.

**What changes on the live site**: papers that were on a merged-away
member now show the survivor's `JournalName` (if it differed) and,
for any paper whose member row had no SCImago ranking but the survivor
does, a quartile appears where "unranked" showed before -- this is the
step most likely to visibly move department/overall Q1-Q4 counts on
the dashboard, since it recovers quartiles that duplicate junk rows
were silently suppressing.

## Step 3 -- relink

```
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python apply_paper_relink.py reports/venue_relink_2026-12-13/relink_proposals.csv
# review the dry-run JSONL log -- pay special attention to every
# 'relinked' row with createdNewJournal=true -- then:
DATABASE_URL=<production-url> LITRIX_ALLOW_PROD=1 \
    python apply_paper_relink.py reports/venue_relink_2026-12-13/relink_proposals.csv --apply --confirm
```

**Verify**: `python tools/run_readonly_sql.py migrations/20261213_paper_relink_audit_verify.sql`;
for a sample of relinked `PaperID`s, confirm `paper_quartile(new_journal_id,
pub_year)` now returns exactly `relink_proposals.csv`'s `QuartileAfter`
value; for every `TargetJournalID == 'NEW'` row, confirm the created
Journals row's `IssnL` and its inserted `JournalRankings` rows
(`Source='SCImago'`, `"Issn"` NULL) look right against the actual
`scimagojr<YEAR>.csv` source data.

**What changes on the live site**: relinked papers show their CORRECT
venue name and quartile (which can move UP or DOWN from what it
incorrectly showed before -- this step fixes genuine mislinks, not
just fills gaps); brand-new venues appear in the Journals list for the
first time, each with whatever SCImago quartile history the SJR files
actually have for it.

## Rollback

Every step above has its own `--revert RUN_ID` (printed by the apply
run itself), scoped to rows whose current state still matches what
that run set -- safe to run even if other, unrelated changes have
happened since. Revert in REVERSE order (relink, then merge, then
rename) if more than one step needs undoing. Reverting a merge or a
relink never deletes a Journals row it created or repointed through --
see each tool's own migration docstring for why.
