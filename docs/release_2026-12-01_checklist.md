# Release 2026-12-01 — Deploy Checklist

Branch `phase-3.5-affiliation-review`, built off `main`
(`571567ae83662bc0d9c3fb0034833e7c5e04ddf2`, confirmed == `origin/main`
and the branch's own merge-base with `main` — a **strict fast-forward**,
no merge commit needed, no conflicts possible).

```
git rev-parse main
571567ae83662bc0d9c3fb0034833e7c5e04ddf2

git merge-base main phase-3.5-affiliation-review
571567ae83662bc0d9c3fb0034833e7c5e04ddf2   # == main's HEAD -> fast-forward confirmed

git merge-base --is-ancestor main phase-3.5-affiliation-review && echo "fast-forward possible"
fast-forward possible
```

Four commits:

| Commit | Summary |
|---|---|
| `893b3cd50f61c7b49dbe96a18934651f00e95f32` | Phase 3.5 Slice 1 — affiliation-review reviewer direct decision + minimal queue |
| `b6ff22624480fd2682d7f4ac9875347de5246ad6` | Phase 3.5 Slice 1b — read-only unverified-affiliation badge + pending count on researcher profile |
| `5577ec4a86c558c45428af56d459fbbc2ed3a974` | docs: deferred-until-GCP items for Phase 3.5 |
| *(this file)* | docs: this release checklist |

## 1. What changes in production

```
git diff --stat main..phase-3.5-affiliation-review
 backend/analytics/affiliation_review_notifications.py                            | ...
 backend/analytics/affiliation_review_serializers.py                              | ...
 backend/analytics/affiliation_review_service.py                                  | ...
 backend/analytics/affiliation_review_urls.py                                     | ...
 backend/analytics/affiliation_review_views.py                                    | ...
 backend/analytics/migrations/20261201_affiliation_attestation.sql                | new file
 backend/analytics/migrations/20261201_affiliation_attestation_verify.sql         | new file
 backend/analytics/tests/test_affiliation_review_reviewer_direct.py               | new file
 backend/litrix_backend/urls.py                                                   | +1 route
 frontend/src/app/app.routes.ts                                                   | +1 route
 frontend/src/app/shared/layout/layout.component.ts                               | +1 nav item
 frontend/src/app/pages/admin/affiliation-review/*                                | new (7 files)
 frontend/src/app/components/researcher-profile/researcher-profile.component.ts   | +1 computed signal
 frontend/src/app/components/researcher-profile/researcher-profile.component.html | +2 template blocks
 docs/deferred_until_gcp.md                                                       | new file
```

**Backend — REVIEWER_DIRECT entry point only** (the researcher-attestation
half of Phase 3.5 is deferred, see `docs/deferred_until_gcp.md`):
- New `AffiliationAttestation` table (full planned schema for both future
  entry points; only `REVIEWER_DIRECT` has application code yet) and a new
  `review_affiliation` permission, granted to the same roles as
  `approve_paper_submissions` (deliberately a separate permission —
  granting/revoking one must never silently affect the other).
- `decide_reviewer_direct()`: conflict-of-interest guard (a holder linked
  as an author of the paper cannot decide it — checked first, before the
  permission check), permission check, **tenant check** (the paper must
  have at least one author in the holder's own tenant, via
  `Authors → Users.TenantID` — never `ResearchPaper.TenantID`, which only
  records the first tenant that ever imported a paper; see
  `docs/phase3_known_issues.md (b)`), row lock, illegal-transition guard
  (already-decided papers can't be re-decided), the actual write
  (`AffiliationVerified`, `VerificationSource='manual-review'`,
  `VerifiedAt`, a merged `VerificationDetails.manual_decision`), and a
  `SUPERSEDED` fan-out for any other still-pending attestation on the
  same paper (a no-op today — no `RESEARCHER_ATTESTATION` rows exist yet
  — but already correct for when that entry point ships).
- `list_null_affiliation_papers()`: the reviewer queue, same tenant rule,
  default `yearMin=2024`, optional `hasDoi`/`departmentId`/`source`
  filters.
- `AuditLog` entry per decision (`affiliation_review.reviewer_direct_decision`,
  via the existing `accounts/common.py` `audit()` helper — no new audit
  mechanism).
- In-app notification to the paper's linked author(s), **only when the
  decision is TRUE** (a FALSE decision notifies no one, per the approved
  design).
- Two new endpoints: `GET /api/affiliation-review/papers/`,
  `POST /api/affiliation-review/papers/<id>/decide/`.

**Frontend:**
- New admin page `/admin/affiliation-review` (gated
  `permissionGuard('review_affiliation')`, nav link gated
  `auth.hasPermission('review_affiliation')`): a table of NULL-affiliation
  papers (year filter default 2024+/All years, has-DOI filter,
  pagination), OpenAlex/Google Scholar quick-check links per row, and a
  decide dialog (Al-Baha ✓ / Not Al-Baha ✗, mandatory reason) that removes
  the row and decrements the total on success, or shows the backend's own
  error code/message on failure.
- Researcher profile (`researcher-profile.component`, shared by
  `/profile/:litrixId` and the logged-in `my-profile` route): an amber
  "Unverified (pending review)" badge on each `AffiliationVerified IS NULL`
  paper, and a pending-count summary banner. Read-only — no
  attestation call-to-action yet.
- **Official KPIs are unaffected** — `stats.py`/`public_views.py` were
  already `AffiliationVerified = TRUE`-only before this release and stay
  that way; nothing in this release touches either file.

## 2. Production migration — NOT YET applied (you run this on Neon, before push)

**File:** `backend/analytics/migrations/20261201_affiliation_attestation.sql`
**Verification file:** `backend/analytics/migrations/20261201_affiliation_attestation_verify.sql`

Confirmed properties (per your explicit checklist):

- **Single `BEGIN`/`COMMIT` block** — the entire file is one transaction
  (confirmed by reading the file: `BEGIN;` is the first statement after
  the header comment, `COMMIT;` is the last line).
- **Idempotent on re-run** — every statement uses `CREATE TABLE IF NOT
  EXISTS`, `CREATE INDEX IF NOT EXISTS` / `CREATE UNIQUE INDEX IF NOT
  EXISTS`, `INSERT ... ON CONFLICT ("Code") DO NOTHING`, or `INSERT ...
  ON CONFLICT DO NOTHING`. **Verified empirically, not just by reading
  the SQL**: ran the file twice in a row against a real Postgres (the
  local `litrix_mt_test` database) — the second run succeeded with no
  error, and row counts were unchanged (`AffiliationAttestation`: 0 both
  times; the `Permission` row: still exactly 1; the 3 `RolePermission`
  grant rows: still exactly 3). It does **not** "fail cleanly" on re-run
  — it succeeds and does nothing further, which is the stronger
  guarantee.
- **Grants `review_affiliation` to the exact same roles as
  `approve_paper_submissions`, in `TenantID = 1`** — diffed the two
  migration files' grant clauses directly:
  ```
  20261201_approve_paper_submissions_permission.sql:
    WHERE r."Name" IN ('Admin', 'Dean', 'HoD', 'Researcher/Super Admin') AND r."TenantID" = 1

  20261201_affiliation_attestation.sql:
    WHERE r."Name" IN ('Admin', 'Dean', 'HoD', 'Researcher/Super Admin') AND r."TenantID" = 1
  ```
  Identical role list and tenant scope.

### Full contents — `20261201_affiliation_attestation.sql`

```sql
-- =============================================================================
-- Phase 3.5 -- AffiliationAttestation + "review_affiliation" permission
-- =============================================================================
-- Slice 1 (reviewer direct decision only). One table serves BOTH entry
-- points the full Phase 3.5 feature will eventually use:
--   EntryPoint = 'REVIEWER_DIRECT'         -- Slice 1 (this migration + the
--                                             matching service/views code)
--   EntryPoint = 'RESEARCHER_ATTESTATION'  -- Slices 2/3 (schema already
--                                             here; no code uses it yet)
-- A REVIEWER_DIRECT row is created AND decided atomically in one request
-- (Status goes straight to 'APPROVED', never observed 'PENDING') -- it is
-- the audit trail of a direct decision, not a queue item of its own; the
-- Slice-1 reviewer queue itself lists "ResearchPaper" rows directly (see
-- affiliation_review_service.list_null_affiliation_papers()), never this
-- table.
--
-- "ResearchPaper"."AffiliationVerified"/"VerificationSource"/"VerifiedAt"/
-- "VerificationDetails" already exist (added before Phase 3.4) -- this
-- migration adds no columns to ResearchPaper at all.
--
-- TenantID is a bare INTEGER, no FK -- matches PaperSubmission's own
-- convention in 20261123_paper_submission_workflow.sql (no dedicated
-- Tenant table is referenced by that file either). Denormalized onto this
-- row (even though ResearchPaper also carries a TenantID) on purpose, same
-- reasoning as PaperSubmission: the queue's primary index shouldn't need a
-- join. NOTE: ResearchPaper.TenantID is NOT the right column for tenant
-- SCOPING queries against ResearchPaper itself -- see
-- docs/phase3_known_issues.md (b): it only records the first tenant that
-- ever imported a (globally-shared) paper. affiliation_review_service.py
-- scopes its ResearchPaper queries via Authors.UserID -> Users.TenantID,
-- never via ResearchPaper.TenantID directly.
--
-- "ResearcherUserID" is NULL for REVIEWER_DIRECT (a paper-level decision,
-- not tied to one author's claim) and NOT NULL for RESEARCHER_ATTESTATION
-- (tied to exactly one author's own claim about their own authorship) --
-- enforced by chk_attestation_entry_fields below.
--
-- "DecisionValue" records the TRUE/FALSE this decision actually wrote (or
-- would write) to ResearchPaper.AffiliationVerified -- NULL for a
-- NOT_MY_PAPER approval (Slice 3: that approval never touches
-- AffiliationVerified at all) and NULL while Status is still PENDING.
--
-- "UnlinkAction" is Slice-3-only (NOT_MY_PAPER approvals): 'UNLINKED' when
-- the attesting researcher was unlinked from a paper that still has at
-- least one OTHER Litrix-user author afterward, 'UNLINKED_ORPHAN' when
-- they were the last one (still unlinked -- Authors.UserID set NULL,
-- never deleted; see list_claimable_authors()/_approve_claim()'s own
-- UserID-nullable convention in paper_submission_service.py) and the
-- result is surfaced in the queue for admin follow-up. There is no
-- "refuse to unlink" outcome by design.
--
-- Status 'SUPERSEDED' (Slice 3): when a paper's affiliation is decided via
-- EITHER entry point, every other still-PENDING ALBAHA/NOT_ALBAHA
-- attestation for that SAME PaperID is marked SUPERSEDED in the same
-- transaction (NOT_MY_PAPER attestations are per-researcher and are never
-- superseded by an affiliation decision on the paper). Slice 1's
-- REVIEWER_DIRECT decision path already performs this UPDATE even though
-- no RESEARCHER_ATTESTATION rows can exist yet in production -- it is a
-- genuine part of "decided via either entry point," just a no-op today.
-- =============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS "AffiliationAttestation" (
    "AttestationID"         SERIAL PRIMARY KEY,

    "TenantID"              INTEGER NOT NULL,
    "PaperID"               INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "ResearcherUserID"      INTEGER NULL REFERENCES "Users"("UserID"),

    "EntryPoint"            VARCHAR(24) NOT NULL
                               CHECK ("EntryPoint" IN ('REVIEWER_DIRECT', 'RESEARCHER_ATTESTATION')),

    -- RESEARCHER_ATTESTATION only (Slice 2+).
    "AttestationChoice"     VARCHAR(16) NULL
                               CHECK ("AttestationChoice" IN ('ALBAHA', 'NOT_ALBAHA', 'NOT_MY_PAPER')),
    "EvidenceURL"           TEXT NULL,
    "EvidenceImageDataURI"  TEXT NULL,

    "Status"                VARCHAR(16) NOT NULL DEFAULT 'PENDING'
                               CHECK ("Status" IN ('PENDING', 'APPROVED', 'REJECTED', 'SUPERSEDED')),

    -- The AffiliationVerified value this decision wrote (or would write).
    -- NULL while PENDING; NULL for a NOT_MY_PAPER approval (Slice 3: that
    -- path never writes AffiliationVerified at all, by amendment).
    "DecisionValue"         BOOLEAN NULL,

    -- NOT_MY_PAPER approvals only (Slice 3).
    "UnlinkAction"          VARCHAR(24) NULL
                               CHECK ("UnlinkAction" IN ('UNLINKED', 'UNLINKED_ORPHAN')),

    "CreatedByUserID"       INTEGER NOT NULL REFERENCES "Users"("UserID"),
    "CreatedAt"             TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    "DecidedByUserID"       INTEGER NULL REFERENCES "Users"("UserID"),
    "DecidedAt"             TIMESTAMPTZ NULL,
    "DecisionReason"        TEXT NULL,   -- mandatory in Python before Status leaves PENDING

    -- Snapshot of ResearchPaper.AffiliationVerified/VerificationSource
    -- immediately before this decision, for VerificationDetails.manual_decision.previous
    -- and for admin traceability independent of that jsonb merge.
    "PreviousVerified"      BOOLEAN NULL,
    "PreviousSource"        VARCHAR(20) NULL,

    CONSTRAINT chk_attestation_entry_fields CHECK (
        ("EntryPoint" = 'REVIEWER_DIRECT'
            AND "ResearcherUserID" IS NULL
            AND "AttestationChoice" IS NULL)
        OR
        ("EntryPoint" = 'RESEARCHER_ATTESTATION'
            AND "ResearcherUserID" IS NOT NULL
            AND "AttestationChoice" IS NOT NULL)
    )
);

-- At most one PENDING attestation per (paper, researcher) -- Slice 2+'s
-- submission endpoint relies on this to reject a duplicate attestation
-- outright rather than needing its own read-then-write race check.
-- ResearcherUserID IS NOT NULL in the WHERE clause is technically
-- redundant with chk_attestation_entry_fields (only RESEARCHER_ATTESTATION
-- rows have a non-null ResearcherUserID, and only those are ever PENDING
-- in practice) but kept explicit so the index's own intent reads correctly
-- in isolation.
CREATE UNIQUE INDEX IF NOT EXISTS uq_attestation_active_per_researcher
    ON "AffiliationAttestation" ("PaperID", "ResearcherUserID")
    WHERE "Status" = 'PENDING' AND "ResearcherUserID" IS NOT NULL;

-- The reviewer queue's own listing (Slice 2+ -- Slice 1's queue lists
-- ResearchPaper directly, not this table; this index is here now so no
-- second migration is needed when Slice 2 lands).
CREATE INDEX IF NOT EXISTS idx_attestation_tenant_status_created
    ON "AffiliationAttestation" ("TenantID", "Status", "CreatedAt" DESC);

-- The SUPERSEDED fan-out UPDATE ("every other PENDING ALBAHA/NOT_ALBAHA
-- attestation for this PaperID") -- used by Slice 1's own REVIEWER_DIRECT
-- decision path today, even though it affects 0 rows until Slice 2 ships.
CREATE INDEX IF NOT EXISTS idx_attestation_paper_status
    ON "AffiliationAttestation" ("PaperID", "Status");

-- -----------------------------------------------------------------------------
-- "review_affiliation" permission -- deliberately separate from
-- "approve_paper_submissions" (a different review queue; granting/revoking
-- one must never silently affect the other). Same role set and same
-- Role."Name" + "TenantID" matching convention as
-- 20261201_approve_paper_submissions_permission.sql and
-- sprint12_personal_dashboard_permission.sql (Admin does NOT get new
-- permissions automatically -- has_litrix_perm() is a plain RolePermission
-- lookup with no role-name special-case).
-- -----------------------------------------------------------------------------

INSERT INTO "Permission" ("Code", "Description", "Category")
VALUES
    ('review_affiliation',
     'Decide any NULL-affiliation ResearchPaper TRUE/FALSE, and review/approve affiliation attestations, in own tenant',
     'admin')
ON CONFLICT ("Code") DO NOTHING;

INSERT INTO "RolePermission" ("RoleID", "PermissionID")
SELECT r."RoleID", p."PermissionID"
  FROM "Role"       r
  CROSS JOIN "Permission" p
 WHERE r."Name"     IN ('Admin', 'Dean', 'HoD', 'Researcher/Super Admin')
   AND r."TenantID" = 1
   AND p."Code"     = 'review_affiliation'
ON CONFLICT DO NOTHING;

COMMIT;
```

### Full contents — `20261201_affiliation_attestation_verify.sql`

```sql
-- Verification SELECTs for 20261201_affiliation_attestation.sql -- read-only,
-- run after the migration to confirm it applied cleanly. Expected results
-- noted inline; every query should return at least one row / the stated
-- count on a healthy apply.

-- 1. Table + constraint/index inventory.
SELECT table_name FROM information_schema.tables
 WHERE table_schema = 'public' AND table_name = 'AffiliationAttestation';
-- expect: 1 row

SELECT conname, pg_get_constraintdef(oid)
  FROM pg_constraint
 WHERE conrelid = '"AffiliationAttestation"'::regclass
 ORDER BY conname;
-- expect: chk_attestation_entry_fields plus the CHECK/FK/PK constraints
-- implied by each column definition above

SELECT indexname, indexdef FROM pg_indexes
 WHERE tablename = 'AffiliationAttestation'
 ORDER BY indexname;
-- expect: idx_attestation_paper_status, idx_attestation_tenant_status_created,
-- uq_attestation_active_per_researcher, plus the PK index

-- 2. Permission + grants.
SELECT "PermissionID", "Code", "Description", "Category" FROM "Permission"
 WHERE "Code" = 'review_affiliation';
-- expect: 1 row

SELECT r."Name" AS role_name, r."TenantID"
  FROM "RolePermission" rp
  JOIN "Role" r ON r."RoleID" = rp."RoleID"
  JOIN "Permission" p ON p."PermissionID" = rp."PermissionID"
 WHERE p."Code" = 'review_affiliation'
 ORDER BY r."Name";
-- expect: Admin, Dean, HoD, Researcher/Super Admin -- all TenantID = 1

-- 3. Sanity: table is empty immediately after apply (no backfill in this migration).
SELECT COUNT(*) AS row_count FROM "AffiliationAttestation";
-- expect: 0

-- 4. Sanity: the NULL-affiliation population this feature targets is still
-- what the plan assumed (477 as of Phase 3.5 planning) -- confirms nothing
-- else has changed AffiliationVerified between planning and this migration.
SELECT COUNT(*) AS null_affiliation_papers
  FROM "ResearchPaper"
 WHERE "AffiliationVerified" IS NULL;
```

## 3. Checks run (local only — no network except `npm`/build tooling; never production/Neon)

| Check | Result |
|---|---|
| `git status` before starting | Only this round's intended files; pre-existing unrelated untracked WIP left untouched |
| 0 CR bytes in every new/changed file | Confirmed, each commit |
| `main` == `origin/main` == branch's merge-base | `571567a` — fast-forward confirmed |
| Migration re-run twice against a real Postgres (`litrix_mt_test`) | Second run succeeds, zero row-count drift — genuinely idempotent |
| `review_affiliation` grant list vs. `approve_paper_submissions` | Identical (diffed directly) |

### Backend tests (mocked/local DB only — `::1:5433/litrix_mt_test`, never Neon)

| Suite | Result |
|---|---|
| `test_affiliation_review_reviewer_direct.py` | **11/11 PASS** (permission, conflict-of-interest, TRUE/FALSE decision writes, illegal-transition, mandatory reason, SUPERSEDED fan-out, tenant-scoped queue + cross-tenant decide block, year-filter default + "All years" sentinel) |
| `test_approve_paper_submissions_permission.py` (regression) | 9/9 PASS, unaffected |

### Frontend (Vitest + production build)

| Check | Result |
|---|---|
| Full `ng test --watch=false` suite | **88/89 pass.** The 1 failure (`src/app/app.spec.ts > should render title`) is a pre-existing, unrelated boilerplate title assertion — confirmed via `git status`/`git log` that this file has no uncommitted changes and was last touched by an unrelated earlier commit (`69d7be5`, an em/en-dash style pass). Not touched or caused by this release. |
| New specs only (`affiliation-review/**/*.spec.ts`) | 16/16 pass |
| `npm run build` (production, strict TS) | Succeeded, zero errors — only the two pre-existing SCSS `darken()`-deprecation/budget warnings also seen in prior release checklists |

## 4. Render environment variables

None new. No evidence-upload/GCS code ships in this release (deferred, see `docs/deferred_until_gcp.md`).

## 5. Deploy order

1. **Run the migration on Neon**: `20261201_affiliation_attestation.sql` (you, directly — this session never connects to Neon).
2. **Run the verification file**: `20261201_affiliation_attestation_verify.sql`, confirm the expected results noted inline (table/constraints/indexes exist, permission + 4 grants exist, 0 attestation rows, NULL-affiliation count roughly matches the ~477 planning baseline).
3. **Push** — fast-forward `main` to this branch and push, once you separately approve that step (not part of this checklist; see your own push-approval gate).
4. **Confirm Render (backend) and Vercel (frontend) both redeploy** from the new `main` (auto-build, per `CLAUDE.md`).
5. **Smoke test**:
   - Log in as a `review_affiliation` holder, open `/admin/affiliation-review`.
   - Confirm the queue loads with real NULL-affiliation papers (year ≥ 2024 by default).
   - Decide one paper (Al-Baha ✓ or Not Al-Baha ✗, with a reason) and confirm the row disappears from the queue and the total decrements.
   - On Neon, confirm:
     ```sql
     SELECT "AffiliationVerified", "VerificationSource", "VerifiedAt", "VerificationDetails"
       FROM "ResearchPaper" WHERE "PaperID" = <the decided paper's id>;
     -- expect: AffiliationVerified matches what you picked, VerificationSource = 'manual-review'

     SELECT * FROM "AuditLog"
      WHERE "Action" = 'affiliation_review.reviewer_direct_decision'
      ORDER BY "CreatedAt" DESC LIMIT 1;
     -- expect: one new row, TargetType='ResearchPaper', TargetID = that PaperID
     ```

## 6. Rollback plan

**Preferred:** Render dashboard → Deploys → roll back to the previous deploy (commit `571567ae83662bc0d9c3fb0034833e7c5e04ddf2`).

The migration is purely additive (one new table, one new permission + its grants — no `ALTER`/`DROP` on any existing table). Rolling the code back leaves the new table and permission inert (unused, no error) — no down-migration is needed. If `review_affiliation` has already been exercised in production before a rollback, the `AffiliationAttestation` rows and any `AffiliationVerified`/`VerificationSource='manual-review'` writes it made on `ResearchPaper` remain exactly as correct and valid as any other manual-review decision — rolling back the code does not need to, and should not, undo them.

**Fallback (git-level, if this branch is merged into `main` and then needs reverting):**
```bash
git revert 5577ec4a86c558c45428af56d459fbbc2ed3a974   # docs: deferred-until-GCP
git revert b6ff22624480fd2682d7f4ac9875347de5246ad6   # Slice 1b
git revert 893b3cd50f61c7b49dbe96a18934651f00e95f32   # Slice 1
```
(Revert in reverse commit order. This branch fast-forwards onto `main` — a plain `merge --ff-only`, not a merge commit — so no `-m 1` mainline flag is needed.)
