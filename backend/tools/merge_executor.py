"""Phase 4J -- Merge Executor Prototype. Implements the ONE remaining piece
Phase 4F/4G/4H/4I left unbuilt: the actual code path that, given an exact
APPROVED MergeApproval identity, re-validates everything live and then
performs the real merge -- child remaps, the JournalID backfill Phase 4E
designed but never wired in, the AuditLog record, marking the approval
EXECUTED, and deleting the loser -- all inside one transaction.

NO LIVE EXECUTION happened to produce this file. Every behavior below is
validated exclusively against ExecutorFakeCursor (test_merge_executor.py),
never a real psycopg2/Django connection. See the module docstring's "Hard
boundary" section for the automated, static proof of this.

Design principle, reused unmodified from every prior phase: reuse, don't
rewrite. This module is orchestration ONLY -- every actual safety check and
every actual write already exists elsewhere, tested, and is imported here:
  - merge_execution_safety.py: reject_self_merge, lock_pair_rows,
    fetch_current_state, compute_plan_fingerprint, validate_against_plan,
    is_doi_claimed_elsewhere, fetch_merge_audit_rows, idempotency_verdict.
  - merge_approval.py: fetch_current_approval, approval_matches_pair,
    can_approve_merge, is_legal_transition, the STATUS_* constants.
  - dedup_papers.py: merge_group (UNMODIFIED -- see below), pair_confidence,
    hard_exclusion_reason, author_content_conflicts, journal_id_decision,
    existing_child_tables, authors_columns.
  - merge_plan_generator.py: build_journal_state,
    build_papers_dict_for_pure_functions.

The only genuinely NEW logic in this file is: (1) orchestrating the above
in the exact order the task specifies, (2) the JournalID backfill UPDATE
(Phase 4E designed this action, no code ever applied it), (3) the
live re-check of the two dependency gaps Phase 4F/4H flagged as
unaddressed (AuthorReviewQueue CASCADE, ReportPaperDecision.
MissingResolvedToPaperID SET NULL) -- both now BLOCK execution if nonzero
rather than being silently ignored, and (4) the MergeApproval ->
EXECUTED transition itself, which Phase 4I explicitly left unimplemented
as "a future executor's job" (see merge_approval.py's own module
docstring) -- this phase IS that future executor.

merge_group()'s internal remap/AuditLog-write/delete sequence and ordering
(remaps -> AuditLog -> delete) is unchanged from its original, trusted
form -- matching Phase 4H's own approved executor design (report Section
H). Phase 5B made one targeted, additive change to it: the AuditLog INSERT
now takes an explicit, keyword-only tenant_id/executor_user_id (previously
a hardcoded TenantID=1, UserID=NULL -- a real multi-tenancy bug, since any
merge for a tenant other than 1 stamped its audit row with the wrong
tenant) and returns the inserted LogID via RETURNING instead of making the
caller re-derive it with a "most recent matching row" SELECT. See
"Transaction Sequence, And Why It Diverges From The Literal Task Ordering"
in the phase report for the ordering reasoning, which this change does not
affect.

Hard boundary, by design (see test_merge_executor.py's static guard tests):
  - No network client of any kind exists in this file.
  - This module never opens a transaction, and never commits or rolls one
    back -- exactly like lock_pair_rows() and every write-issuing function
    in merge_approval.py, the CALLER owns the transaction. Any exception
    raised here (including merge_group()'s own
    RuntimeError on a profile-preservation violation) must propagate
    unhandled to the caller's atomic-transaction context so the whole
    operation rolls back -- nothing here ever catches and swallows one.
  - Every write statement below is preceded by every preflight check in
    REQUIRED PRE-FLIGHT ORDER passing -- proven by test scenarios B-J,
    each asserting zero write SQL was issued.
  - execute_approved_merge() cannot reach a single write statement without
    first successfully fetching an APPROVED MergeApproval row that matches
    the exact (survivor, loser) direction -- there is no code path, flag,
    or parameter that bypasses this.
"""
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(BACKEND_DIR / "tools"))

import merge_approval as ma  # noqa: E402
from merge_approval import (  # noqa: E402
    approval_matches_pair,
    can_approve_merge,
    fetch_current_approval,
    is_legal_transition,
)
from merge_execution_safety import (  # noqa: E402
    IDEMPOTENCY_ALREADY_EXECUTED,
    IDEMPOTENCY_HISTORICAL_STATE_AMBIGUOUS,
    MERGE_AUDIT_ACTION,
    fetch_current_state,
    fetch_merge_audit_rows,
    idempotency_verdict,
    is_doi_claimed_elsewhere,
    lock_pair_rows,
    reject_self_merge,
    validate_against_plan,
    validate_same_tenant,
)

# ===========================================================================
# Executor block-reason vocabulary -- one constant per REQUIRED PRE-FLIGHT
# ORDER step (or group of steps) that can refuse execution. Every one of
# these is reachable with ZERO write SQL issued (test scenarios B-J).
# ===========================================================================

EXEC_BLOCKED_SELF_MERGE = "SELF_MERGE"
EXEC_BLOCKED_INVALID_IDENTITY = "INVALID_IDENTITY"
EXEC_BLOCKED_PERMISSION_DENIED = "PERMISSION_DENIED"
EXEC_BLOCKED_NO_APPROVAL = "NO_APPROVAL"
EXEC_BLOCKED_APPROVAL_REVERSED = "APPROVAL_REVERSED"
EXEC_BLOCKED_APPROVAL_NOT_APPROVED = "APPROVAL_NOT_APPROVED"
EXEC_BLOCKED_MISSING_ROW = "MISSING_ROW"
EXEC_BLOCKED_PREFLIGHT_FAILED = "PREFLIGHT_FAILED"
EXEC_BLOCKED_ALREADY_EXECUTED = "ALREADY_EXECUTED"
EXEC_BLOCKED_HISTORY_AMBIGUOUS = "HISTORICAL_STATE_AMBIGUOUS"
EXEC_BLOCKED_JOURNAL_CONFLICT = "JOURNAL_CONFLICT"
EXEC_BLOCKED_AUTHOR_CONFLICT = "AUTHOR_CONFLICT"
EXEC_BLOCKED_DEPENDENCY_GAP = "DEPENDENCY_GAP"
EXEC_BLOCKED_CROSS_TENANT = "CROSS_TENANT"
EXEC_BLOCKED_REPORT_DECISION_CONFLICT = "REPORT_DECISION_CONFLICT"
EXEC_BLOCKED_CITATIONS_CONFLICT = "CITATIONS_CONFLICT"
EXEC_BLOCKED_WOS_RECORD_CONFLICT = "WOS_RECORD_CONFLICT"


@dataclass(frozen=True)
class ExecutionResult:
    ok: bool
    blocked_reason: Optional[str] = None
    detail: Optional[dict] = None
    approval_id: Optional[int] = None
    audit_log_id: Optional[int] = None


# ===========================================================================
# FK / dependency action matrix (Section 4 of the task). Data, not prose --
# every dependency Phase 4F's independently-re-derived-three-times 8-row
# table names is classified here as exactly one of REMAP / SET_NULL /
# AUTOMATIC_CASCADE / BLOCK. Only the two entries Phase 4F/4H flagged as
# genuinely unhandled (no remap logic exists anywhere in this repository)
# are classified BLOCK -- everything merge_group() already handles today
# (Authors, Citations, ExternalAuthors, CitationsHistory,
# ReportPaperDecision.PaperID) is classified REMAP and reused unmodified.
# ===========================================================================

DEP_ACTION_REMAP = "REMAP"
DEP_ACTION_SET_NULL = "SET_NULL"
DEP_ACTION_AUTOMATIC_CASCADE = "AUTOMATIC_CASCADE"
DEP_ACTION_BLOCK = "BLOCK"

# (table, fk_column, real ON DELETE rule, executor action, note)
DEPENDENCY_ACTION_MATRIX = [
    ("Authors", "PaperID", "NO ACTION", DEP_ACTION_REMAP,
     "merge_group() special-cased: INSERT ... ON CONFLICT (UserID,PaperID) DO NOTHING, then DELETE loser rows. Reused unmodified."),
    ("Citations", "PaperID", "NO ACTION", DEP_ACTION_REMAP,
     "merge_group() special-cased: GREATEST()-merge of CitationsCount via ON CONFLICT (PaperID) DO UPDATE. Reused unmodified."),
    ("ExternalAuthors", "PaperID", "NO ACTION", DEP_ACTION_REMAP,
     "merge_group()'s SIMPLE_CHILDREN -- remap_simple_child() bulk UPDATE with a per-row SAVEPOINT/conflict-drop fallback. Reused unmodified."),
    ("CitationsHistory", "PaperID", "NO ACTION", DEP_ACTION_REMAP,
     "merge_group()'s SIMPLE_CHILDREN -- same remap_simple_child() path. Reused unmodified."),
    ("ReportPaperDecision", "PaperID", "SET NULL", DEP_ACTION_REMAP,
     "merge_group()'s SIMPLE_CHILDREN remaps this BEFORE the loser row is deleted, so the ON DELETE SET NULL rule is a fallback that should not normally fire. Reused unmodified."),
    ("ReportPaperDecision", "MissingResolvedToPaperID", "SET NULL", DEP_ACTION_BLOCK,
     "Phase 4F gap #2, still real: no remap logic exists anywhere in this repository for this second FK column. check_unhandled_dependency_gaps() live-counts it for the loser and BLOCKs if nonzero, rather than letting it silently SET NULL on delete."),
    ("AuthorReviewQueue", "PaperID", "CASCADE", DEP_ACTION_BLOCK,
     "Phase 4F gap #1, still real: no remap logic exists anywhere in this repository. check_unhandled_dependency_gaps() live-counts it for the loser and BLOCKs if nonzero, rather than letting ON DELETE CASCADE silently destroy rows with zero recovery snapshot."),
    ("PaperWosRecord", "PaperID", "NO ACTION", DEP_ACTION_REMAP,
     "merge_group() special-cased: moved to the survivor. When both papers have a record, execute_approved_merge() blocks the merge first (WOS_RECORD_CONFLICT)."),
]

# The two (table, fk_column) pairs actually re-checked live -- derived from
# the matrix above rather than duplicated as a second literal list.
_LIVE_BLOCK_CHECKS = [
    (table, fk_col) for table, fk_col, _rule, action, _note in DEPENDENCY_ACTION_MATRIX
    if action == DEP_ACTION_BLOCK
]


def check_unhandled_dependency_gaps(cur, loser_id):
    """SELECT-only. Live re-check of the two dependency gaps Phase 4F found
    and Phase 4H/4I both carried forward as unresolved (never assumed zero
    -- always queried fresh, same existing_child_tables()-style
    'table might not exist' guard dedup_papers.py itself already uses).
    Returns a list of blocker dicts; empty means clear to proceed."""
    tables_needed = sorted({table for table, _fk in _LIVE_BLOCK_CHECKS})
    cur.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_name = ANY(%s)",
        (tables_needed,),
    )
    existing = {r[0] for r in cur.fetchall()}

    blockers = []
    for table, fk_col in _LIVE_BLOCK_CHECKS:
        if table not in existing:
            continue  # matches existing_child_tables()'s convention: a table that doesn't exist has 0 rows by construction
        cur.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{fk_col}" = %s', (loser_id,))
        count = cur.fetchone()[0]
        if count and count > 0:
            blockers.append({
                "table": table, "foreign_key": fk_col, "row_count": count,
                "reason": f'{count} row(s) in "{table}"."{fk_col}" reference the loser paper, '
                          f'and no remap logic exists for this column -- refusing to guess',
            })
    return blockers


def _identity_valid(survivor_id, loser_id):
    return isinstance(survivor_id, int) and isinstance(loser_id, int) \
        and not isinstance(survivor_id, bool) and not isinstance(loser_id, bool)


def _coerce_audit_metadata(raw):
    """Normalize AuditLog.Metadata (a jsonb column) to a dict for the
    independent re-verification below, or to None if it cannot be trusted
    as one.

    Whether a jsonb column comes back from `cur.execute(...)` already
    decoded into a dict, or as the raw JSON text, depends on the driver
    and how the cursor was obtained -- real-PostgreSQL integration testing
    (Phase 5B deep review, 2026-11-13) confirmed that a cursor from
    Django's `connection.cursor()` returns it as a plain `str`, not a
    dict, in this project's configuration. Both shapes are legitimate
    jsonb round-trips, so both are accepted here; anything else (invalid
    JSON text, JSON that decodes to something other than an object, None,
    or any other type) returns None, which the caller already treats as
    a failed verification exactly like today's `not isinstance(..., dict)`
    check did.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _preserve_report_decision_reconciliation(cur, reconcilable, tenant_id, executor_user_id):
    """Phase 5J, Policy C Case B. Writes one AuditLog row per
    ReportPaperDecision collision whose Decision AND Note are identical
    on both sides -- never called for a genuine conflict (those block
    the entire merge at Step 15b, before this function is ever reached).

    `reconcilable`: merge_plan_generator.report_paper_decision_conflicts()
    ["reconcilable"] -- a list of {"SubmissionID", "winner_decision_id",
    "loser_decision_id", "loser_row"} dicts, where "loser_row" is the
    loser's COMPLETE original ReportPaperDecision row (every column, via
    fetch_report_decision_rows()).

    Issues real INSERT SQL -- the one deliberate, narrowly-scoped
    exception to this execution path's usual "re-check live, never write
    until every preflight check passes" shape, and mirrors
    dedup_papers.py's own merge_group() AuditLog INSERT exactly (same 8
    columns, same jsonb cast, same RETURNING "LogID" convention) so this
    stays one consistent AuditLog convention project-wide, not a second
    one. Never touches ReportPaperDecision itself and never deletes
    anything -- merge_group()'s own unmodified remap_simple_child()
    fallback still performs the actual (now provably harmless, since the
    content was identical and is preserved here first) row removal,
    immediately after this function returns, inside the SAME open
    cursor/transaction -- so a later failure anywhere in merge_group()
    rolls this INSERT back too, never committed independently.

    Returns the list of inserted AuditLog LogIDs (RETURNING-based, same
    convention merge_group() itself already uses)."""
    log_ids = []
    for item in reconcilable:
        loser_row = item["loser_row"]
        decided_at = loser_row.get("DecidedAt")
        missing_resolved_at = loser_row.get("MissingResolvedAt")
        metadata = {
            "reconciliation": "identical_report_paper_decision",
            "submission_id": item["SubmissionID"],
            "kept_decision_id": item["winner_decision_id"],
            "superseded_decision_id": item["loser_decision_id"],
            "superseded_decision_row": {
                "DecisionID": loser_row.get("DecisionID"),
                "SubmissionID": loser_row.get("SubmissionID"),
                "PaperID": loser_row.get("PaperID"),
                "Decision": loser_row.get("Decision"),
                "Note": loser_row.get("Note"),
                "DecidedAt": decided_at.isoformat() if hasattr(decided_at, "isoformat") else decided_at,
                "MissingTitle": loser_row.get("MissingTitle"),
                "MissingDOI": loser_row.get("MissingDOI"),
                "MissingYear": loser_row.get("MissingYear"),
                "MissingResolvedAt": missing_resolved_at.isoformat() if hasattr(missing_resolved_at, "isoformat") else missing_resolved_at,
                "MissingResolvedToPaperID": loser_row.get("MissingResolvedToPaperID"),
            },
        }
        cur.execute(
            'INSERT INTO "AuditLog" '
            '("TenantID","UserID","Action","TargetType","TargetID",'
            ' "Metadata","IpAddress","UserAgent") '
            'VALUES (%s, %s, %s, %s, %s, %s::jsonb, NULL, %s) '
            'RETURNING "LogID"',
            [tenant_id, executor_user_id, "reportpaperdecision.merge.reconcile", "ReportPaperDecision",
             item["loser_decision_id"], json.dumps(metadata, ensure_ascii=False, default=str),
             "script:tools/merge_executor.py"],
        )
        log_ids.append(cur.fetchone()[0])
    return log_ids


def _preserve_citations_reconciliation(cur, reconcilable, tenant_id, executor_user_id):
    """Phase 5L.1. Writes one AuditLog row per "Citations"."CitesPerYear"
    collision that is non-conflicting (NULL/non-NULL, or equal non-NULL)
    but would otherwise be silently discarded -- never called for a
    genuine conflict (those block the entire merge at Step 15c, before
    this function is ever reached).

    `reconcilable`: merge_plan_generator.citations_cites_per_year_conflicts()
    ["reconcilable"] -- at most one item per pair (Citations is keyed
    PaperID alone, so there is at most one row per paper to compare), each
    a {"winner_paper_id", "loser_paper_id", "loser_row"} dict, where
    "loser_row" is the loser's COMPLETE original Citations row (every
    column -- PaperID, CitationsCount, CitesPerYear, LastUpdate -- via
    merge_plan_generator.fetch_citations_row()).

    Issues real INSERT SQL -- the same narrowly-scoped exception to this
    execution path's usual "re-check live, never write until every
    preflight check passes" shape that
    _preserve_report_decision_reconciliation() already uses, and mirrors
    its exact AuditLog shape (same 8 columns, same jsonb cast, same
    RETURNING "LogID" convention) so this stays one consistent AuditLog
    convention project-wide, not a third one. Never touches the
    "Citations" table itself and never deletes anything -- merge_group()'s
    own unmodified Citations-reconciliation block still performs the
    actual (now provably recorded, never silent) row deletion, immediately
    after this function returns, inside the SAME open cursor/transaction
    -- so a later failure anywhere in merge_group() rolls this INSERT back
    too, never committed independently. When `reconcilable` is empty (the
    overwhelmingly common case today -- Phase 5L found CitesPerYear has
    zero writers anywhere in this repository, so the live table is empty
    in every environment this project can inspect), this issues zero SQL
    -- zero behavior change from before this phase.

    Returns the list of inserted AuditLog LogIDs (RETURNING-based, same
    convention merge_group() and _preserve_report_decision_reconciliation()
    themselves already use)."""
    log_ids = []
    for item in reconcilable:
        loser_row = item["loser_row"]
        last_update = loser_row.get("LastUpdate")
        metadata = {
            "reconciliation": "citations_cites_per_year",
            "kept_paper_id": item["winner_paper_id"],
            "superseded_paper_id": item["loser_paper_id"],
            "reason": item["reason"],
            "superseded_citations_row": {
                "PaperID": loser_row.get("PaperID"),
                "CitationsCount": loser_row.get("CitationsCount"),
                "CitesPerYear": loser_row.get("CitesPerYear"),
                "LastUpdate": last_update.isoformat() if hasattr(last_update, "isoformat") else last_update,
            },
        }
        cur.execute(
            'INSERT INTO "AuditLog" '
            '("TenantID","UserID","Action","TargetType","TargetID",'
            ' "Metadata","IpAddress","UserAgent") '
            'VALUES (%s, %s, %s, %s, %s, %s::jsonb, NULL, %s) '
            'RETURNING "LogID"',
            [tenant_id, executor_user_id, "citations.merge.reconcile", "Citations",
             item["loser_paper_id"], json.dumps(metadata, ensure_ascii=False, default=str),
             "script:tools/merge_executor.py"],
        )
        log_ids.append(cur.fetchone()[0])
    return log_ids


def execute_approved_merge(cur, user, survivor_id, loser_id, expected_plan_fingerprint):
    """Given an exact approved merge identity, re-validates everything live
    and -- ONLY if every check in REQUIRED PRE-FLIGHT ORDER passes -- performs
    the real merge inside the caller's already-open transaction.

    Caller MUST already be inside a transaction (Django's own atomic-
    transaction context manager, matching lock_pair_rows()'s and every
    other write-issuing function in this project's own documented
    convention) -- this function never opens, commits, or rolls one back.
    Any exception raised here (including merge_group()'s own RuntimeError
    on a profile-preservation violation, or a deliberately-injected
    failure in a test double) is left to propagate unhandled -- it is the
    caller's transaction context that turns that into a real rollback.

    Returns ExecutionResult(ok=False, blocked_reason=...) with ZERO write
    SQL issued if any preflight check fails. Returns
    ExecutionResult(ok=True, ...) only after every write below has
    succeeded -- the caller must still commit (exiting its transaction
    context normally) for any of it to actually persist.

    "canonical/deterministic survivor-loser validation" (task step 2): this
    function NEVER re-derives who should win via a fresh choose_keep() call
    -- it executes exactly the (survivor_id, loser_id) direction the caller
    supplies, checked only for internal consistency against the stored
    approval (approval_matches_pair) and the live data (validate_against_plan's
    reversed check) -- never re-decided. This matches Phase 4F's explicit
    design principle: execute the approved decision, never re-derive it.
    """
    # --- Step 1: reject self-merge, before any SQL. ---
    ok, reason = reject_self_merge(survivor_id, loser_id)
    if not ok:
        return ExecutionResult(False, EXEC_BLOCKED_SELF_MERGE, {"reason": reason})

    # --- Step 2: canonical/deterministic identity validation. ---
    if not _identity_valid(survivor_id, loser_id):
        return ExecutionResult(False, EXEC_BLOCKED_INVALID_IDENTITY,
                                {"survivor_id": survivor_id, "loser_id": loser_id})

    # Permission check -- reuses the exact mechanism merge_approval.py's own
    # create_pending_approval() checks (manage_users / Admin), in the same
    # position relative to the self-merge check. No distinct "execute"
    # permission exists anywhere in this repository's evidence; inventing
    # one here would be exactly the "invent a new, undecided permission
    # code" this project has repeatedly declined to do without a product
    # mandate (Phase 4H §K, Phase 4I §4, both unchanged).
    if not can_approve_merge(user):
        return ExecutionResult(False, EXEC_BLOCKED_PERMISSION_DENIED)

    # --- Steps 3/4: verify an approval exists, matches direction, is APPROVED. ---
    approval = fetch_current_approval(cur, survivor_id, loser_id, expected_plan_fingerprint)
    if approval is None:
        return ExecutionResult(False, EXEC_BLOCKED_NO_APPROVAL)
    if not approval_matches_pair(approval, survivor_id, loser_id):
        # Defense-in-depth: fetch_current_approval's own WHERE clause already
        # scopes on (SurvivorPaperID, LoserPaperID) exactly equal to the
        # caller's arguments, so a reversed row can never actually be
        # returned here in real use -- this check exists so a future change
        # to that query (or a mocked/monkeypatched cursor in a test) can
        # never silently bypass the direction guarantee, matching the same
        # "two independent checks agreeing on purpose" pattern
        # validate_against_plan() itself already uses.
        return ExecutionResult(False, EXEC_BLOCKED_APPROVAL_REVERSED,
                                {"approval_survivor": approval.survivor_paper_id,
                                 "approval_loser": approval.loser_paper_id})
    if approval.status != ma.STATUS_APPROVED:
        return ExecutionResult(False, EXEC_BLOCKED_APPROVAL_NOT_APPROVED,
                                {"current_status": approval.status})

    # --- Step 5: lock both rows, deterministic ascending order. ---
    locked = lock_pair_rows(cur, survivor_id, loser_id)
    if not locked:
        return ExecutionResult(False, EXEC_BLOCKED_MISSING_ROW)

    # --- Steps 6/7: re-fetch both rows AFTER acquiring the lock. ---
    winner_row, loser_row, winner_authors, loser_authors, w_cit, l_cit, \
        winner_report_decisions, loser_report_decisions, \
        winner_citations_row, loser_citations_row = \
        fetch_current_state(cur, survivor_id, loser_id)
    if winner_row is None or loser_row is None:
        return ExecutionResult(False, EXEC_BLOCKED_MISSING_ROW)

    # Phase 4U: cross-tenant guard, enforcement boundary #2 of 2 (the other
    # is create_pending_approval()). Independent of that first check --
    # protects against an approval that somehow predates this fix, or any
    # future caller that bypasses create_pending_approval() entirely.
    # No new query: TenantID is already present on winner_row/loser_row via
    # fetch_current_state()'s existing fetch_paper_row() call.
    tenant_ok, tenant_reason = validate_same_tenant(winner_row.get("TenantID"), loser_row.get("TenantID"))
    if not tenant_ok:
        return ExecutionResult(False, EXEC_BLOCKED_CROSS_TENANT, {"reason": tenant_reason})

    # Phase 5B: the tenant both papers agree on must ALSO match the tenant
    # the approval itself was recorded under. validate_same_tenant() above
    # only confirms winner and loser agree with EACH OTHER right now -- it
    # says nothing about whether that live value still matches what
    # create_pending_approval() verified and stored at creation time. This
    # closes that gap (e.g. a future bug or direct DB edit that moved both
    # papers to a different tenant together, after the approval already
    # existed) before the one value that is now trusted is handed to
    # merge_group() for the audit row.
    live_tenant_id = winner_row.get("TenantID")
    if live_tenant_id != approval.tenant_id:
        return ExecutionResult(False, EXEC_BLOCKED_CROSS_TENANT, {
            "reason": f"live ResearchPaper TenantID={live_tenant_id!r} does not match "
                      f"MergeApproval {approval.approval_id}'s own TenantID={approval.tenant_id!r}",
        })

    # --- Steps 8/9/13/14: fingerprint + duplicate-safety + DOI-safety, via
    # the exact same validate_against_plan() Phase 4G already built and
    # tested -- not reimplemented. The "plan" it validates against is built
    # from the approval's own recorded fields (survivor/loser/fingerprint):
    # this repository has no separate persisted plan-object store, only
    # MergeApproval rows (see the phase report's explicit note on this). ---
    from dedup_papers import (  # noqa: E402 (local import matches existing convention in merge_execution_safety.py)
        author_content_conflicts, hard_exclusion_reason, pair_confidence,
    )
    from merge_plan_generator import (  # noqa: E402
        build_journal_state, build_papers_dict_for_pure_functions,
        citations_cites_per_year_conflicts, report_paper_decision_conflicts,
    )

    papers = build_papers_dict_for_pure_functions(cur, [survivor_id, loser_id])
    pc = pair_confidence(survivor_id, loser_id, papers)
    hard = hard_exclusion_reason(survivor_id, loser_id, papers)
    doi_conflict = is_doi_claimed_elsewhere(cur, winner_row.get("DOI"), [survivor_id, loser_id])

    plan_stub = {
        "survivor": approval.survivor_paper_id,
        "loser": approval.loser_paper_id,
        "plan_fingerprint": approval.plan_fingerprint,
    }
    preflight = validate_against_plan(
        plan_stub, winner_row, loser_row, winner_authors, loser_authors,
        w_cit, l_cit, pc, hard, doi_conflict,
        winner_cites_per_year=winner_citations_row.get("CitesPerYear") if winner_citations_row else None,
        loser_cites_per_year=loser_citations_row.get("CitesPerYear") if loser_citations_row else None,
    )
    if not preflight.passed:
        return ExecutionResult(False, EXEC_BLOCKED_PREFLIGHT_FAILED,
                                {"preflight_status": preflight.status,
                                 "reason": preflight.reason, "checks": preflight.checks})

    # --- Steps 10/11/12: idempotency, via the existing 3-way verdict. ---
    audit_rows = fetch_merge_audit_rows(cur, [survivor_id, loser_id])
    verdict, detailed = idempotency_verdict(audit_rows, survivor_id, loser_id)
    if verdict == IDEMPOTENCY_ALREADY_EXECUTED:
        return ExecutionResult(False, EXEC_BLOCKED_ALREADY_EXECUTED, {"reason": detailed.reason})
    if verdict == IDEMPOTENCY_HISTORICAL_STATE_AMBIGUOUS:
        return ExecutionResult(False, EXEC_BLOCKED_HISTORY_AMBIGUOUS, {"reason": detailed.reason})

    # --- Step 15: re-check every plan-required field decision, fresh. ---
    journal_state = build_journal_state(winner_row.get("JournalID"), loser_row.get("JournalID"))
    if not journal_state["execution_permitted"]:
        return ExecutionResult(False, EXEC_BLOCKED_JOURNAL_CONFLICT, {"journal_state": journal_state})

    conflicts = author_content_conflicts(winner_authors, loser_authors)
    if conflicts:
        return ExecutionResult(False, EXEC_BLOCKED_AUTHOR_CONFLICT, {"conflicts": conflicts})

    # --- Step 15b (Phase 5J): re-check ReportPaperDecision collisions,
    # live, exactly like the author-conflict re-check immediately above --
    # never trusted from the plan/fingerprint alone. An approval created
    # before this protection existed, or a stale/hand-crafted plan
    # payload, cannot bypass this: winner_report_decisions/
    # loser_report_decisions were just re-fetched fresh from the live
    # database at Steps 6/7, under the row lock, not read from `approval`
    # or `plan_stub`. A genuine conflict (Decision or Note differ) blocks
    # the ENTIRE merge -- no partial reconciliation of only the
    # non-conflicting SubmissionIDs is attempted; Policy C never picks a
    # side between a researcher's own disagreeing decisions. ---
    report_decision_result = report_paper_decision_conflicts(winner_report_decisions, loser_report_decisions)
    report_decision_conflicts = report_decision_result["conflicts"]
    if report_decision_conflicts:
        return ExecutionResult(False, EXEC_BLOCKED_REPORT_DECISION_CONFLICT,
                                {"conflicts": report_decision_conflicts})

    # --- Step 15c (Phase 5L.1): re-check "Citations"."CitesPerYear"
    # collisions, live, exactly like the author-conflict and
    # ReportPaperDecision re-checks immediately above -- never trusted
    # from the plan/fingerprint alone. winner_citations_row/
    # loser_citations_row were just re-fetched fresh from the live
    # database at Steps 6/7, under the row lock, not read from `approval`
    # or `plan_stub`. CitesPerYear now also participates in
    # compute_plan_fingerprint() (Steps 8/9 above already independently
    # catch most drift via a STALE_FINGERPRINT block whenever a live
    # CitesPerYear value no longer matches what the approval was
    # fingerprinted against) -- but that is NOT a substitute for this
    # dedicated check: it still fires even when the fingerprint ALREADY
    # matches (e.g. an approval recorded while CitesPerYear already
    # carried a genuine unresolved conflict, or any future caller that
    # builds a plan_stub without ever running
    # citations_cites_per_year_conflicts() at all). A genuine conflict
    # (different, non-NULL CitesPerYear on each side) blocks the ENTIRE
    # merge -- no partial reconciliation is attempted and nothing is ever
    # chosen automatically between two disagreeing non-NULL values. The
    # detail returned here deliberately carries only PaperIDs and a
    # reason string, never the raw CitesPerYear values themselves. ---
    citations_result = citations_cites_per_year_conflicts(
        survivor_id, loser_id, winner_citations_row, loser_citations_row)
    citations_conflicts = citations_result["conflicts"]
    if citations_conflicts:
        return ExecutionResult(False, EXEC_BLOCKED_CITATIONS_CONFLICT,
                                {"conflicts": [
                                    {"winner_paper_id": c["winner_paper_id"],
                                     "loser_paper_id": c["loser_paper_id"],
                                     "reason": c["reason"]}
                                    for c in citations_conflicts
                                ]})

    # --- Step 15d: both papers have a Web of Science record. Their record
    # numbers differ, so WoS lists them as two publications: block. ---
    from dedup_papers import (  # noqa: E402
        JOURNAL_LOSER_ONLY_BACKFILL, authors_columns, existing_child_tables, merge_group, wos_record_conflicts,
    )
    child_tables = existing_child_tables(cur)
    if "PaperWosRecord" in child_tables:
        wos_conflicts = wos_record_conflicts(cur, survivor_id, loser_id)
        if wos_conflicts:
            return ExecutionResult(False, EXEC_BLOCKED_WOS_RECORD_CONFLICT, {"conflicts": wos_conflicts})

    # --- Step 16: re-check the two previously-flagged, still-unhandled
    # dependency gaps, live -- never assumed zero. ---
    dep_blockers = check_unhandled_dependency_gaps(cur, loser_id)
    if dep_blockers:
        return ExecutionResult(False, EXEC_BLOCKED_DEPENDENCY_GAP, {"blockers": dep_blockers})

    # ======================================================================
    # Every preflight check has passed. No write SQL has been issued above
    # this line. Everything from here on writes.
    # ======================================================================

    # Deterministic field preservation: the one action Phase 4E designed
    # (LOSER_ONLY_BACKFILL) that merge_group() itself still does not apply.
    # Applied BEFORE merge_group() deletes the loser row, using the
    # loser_row value already fetched under lock -- no second query needed.
    if journal_state["state"] == JOURNAL_LOSER_ONLY_BACKFILL:
        cur.execute(
            'UPDATE "ResearchPaper" SET "JournalID" = %s WHERE "PaperID" = %s',
            (loser_row.get("JournalID"), survivor_id),
        )

    # Child remaps + CitationsByYear merge + the AuditLog write + the loser
    # DELETE -- merge_group(), unmodified except for the AuditLog
    # tenant_id/executor_user_id fix (see module docstring).
    a_cols = authors_columns(cur)
    papers_meta = {
        loser_id: {
            "title": loser_row.get("Title") or "",
            "doi": loser_row.get("DOI"),
            "source": loser_row.get("Source"),
            "citations": l_cit,
        }
    }
    executor_user_id = getattr(user, "user_id", None)

    # Phase 5J, Policy C Case B: a ReportPaperDecision collision whose
    # Decision AND Note agree on both sides (report_decision_result
    # computed fresh above, at Step 15b) is not blocked -- nothing is
    # being chosen between the researcher's own decisions, they already
    # agree -- but merge_group()'s unmodified, generic remap_simple_child()
    # fallback would still silently DELETE the loser's row with zero
    # audit trail once it hits the real unique-constraint violation. This
    # writes one AuditLog row per such collision, with the loser's
    # COMPLETE original row, BEFORE merge_group() runs -- same open
    # cursor/transaction, so a later failure anywhere in merge_group()
    # rolls this back too (never committed independently). When
    # reconcilable is empty (the overwhelmingly common case: no
    # ReportPaperDecision collision at all), this issues zero SQL -- zero
    # behavior change from before this phase.
    reconcilable = report_decision_result["reconcilable"]
    if reconcilable:
        _preserve_report_decision_reconciliation(
            cur, reconcilable, tenant_id=live_tenant_id, executor_user_id=executor_user_id,
        )

    # Phase 5L.1: a Citations.CitesPerYear collision that is NULL/non-NULL
    # or equal-non-NULL (citations_result computed fresh above, at Step
    # 15c) is not blocked -- either nothing is being chosen between
    # disagreeing sources, or there is nothing to choose between at all --
    # but merge_group()'s unmodified Citations-reconciliation block would
    # still unconditionally DELETE the loser's row the instant it exists,
    # with zero audit trail for CitesPerYear specifically (it is never
    # named in that INSERT/UPDATE). This writes one AuditLog row per such
    # collision, with the loser's COMPLETE original Citations row, BEFORE
    # merge_group() runs -- same open cursor/transaction, so a later
    # failure anywhere in merge_group() rolls this back too. When
    # citations_reconcilable is empty (the overwhelmingly common case
    # today: Phase 5L found CitesPerYear has zero writers anywhere in this
    # repository), this issues zero SQL -- zero behavior change from
    # before this phase.
    citations_reconcilable = citations_result["reconcilable"]
    if citations_reconcilable:
        _preserve_citations_reconciliation(
            cur, citations_reconcilable, tenant_id=live_tenant_id, executor_user_id=executor_user_id,
        )

    audit_log_ids = merge_group(
        cur, survivor_id, [loser_id], papers_meta, child_tables, a_cols,
        tenant_id=live_tenant_id, executor_user_id=executor_user_id,
    )
    # merge_group() raises RuntimeError on a profile-preservation violation
    # -- left to propagate unhandled; the caller's transaction rolls back.

    # Phase 5B: merge_group() now returns the exact AuditLog LogID it
    # inserted for this loser via RETURNING -- no more "most recent
    # matching row" SELECT, which could in principle pick up an unrelated
    # row. Still independently re-read and verified below (never trust the
    # write blindly) before marking the approval EXECUTED.
    audit_log_id = audit_log_ids.get(loser_id)
    if audit_log_id is None:
        raise RuntimeError(
            f"merge_group() did not return an AuditLog LogID for loser {loser_id} "
            f"-- refusing to mark MergeApproval {approval.approval_id} EXECUTED "
            f"with a missing audit reference"
        )

    cur.execute(
        'SELECT "Action", "TargetType", "TargetID", "TenantID", "UserID", "Metadata" '
        'FROM "AuditLog" WHERE "LogID" = %s',
        (audit_log_id,),
    )
    audit_row = cur.fetchone()
    if audit_row is None:
        raise RuntimeError(
            f"AuditLog LogID {audit_log_id} returned by merge_group() does not exist "
            f"-- refusing to mark MergeApproval {approval.approval_id} EXECUTED"
        )
    a_action, a_target_type, a_target_id, a_tenant_id, a_user_id, a_metadata = audit_row
    if a_action != MERGE_AUDIT_ACTION:
        raise RuntimeError(
            f"AuditLog LogID {audit_log_id} has Action={a_action!r}, expected "
            f"{MERGE_AUDIT_ACTION!r} -- refusing to link an unrelated audit row"
        )
    if a_target_id != loser_id:
        raise RuntimeError(
            f"AuditLog LogID {audit_log_id} has TargetID={a_target_id!r}, expected "
            f"the loser {loser_id!r} -- refusing to link a mismatched audit row"
        )
    a_metadata = _coerce_audit_metadata(a_metadata)
    if a_metadata is None or a_metadata.get("kept_paper_id") != survivor_id:
        raise RuntimeError(
            f"AuditLog LogID {audit_log_id} metadata does not identify survivor "
            f"{survivor_id!r} as kept_paper_id -- refusing to link a mismatched audit row"
        )
    if a_tenant_id != live_tenant_id:
        raise RuntimeError(
            f"AuditLog LogID {audit_log_id} has TenantID={a_tenant_id!r}, expected the "
            f"independently verified TenantID={live_tenant_id!r} -- refusing to link"
        )
    if a_user_id != executor_user_id:
        raise RuntimeError(
            f"AuditLog LogID {audit_log_id} has UserID={a_user_id!r}, expected the "
            f"authenticated executor's UserID={executor_user_id!r} -- refusing to link"
        )

    # Mark the approval EXECUTED -- the transition Phase 4I explicitly left
    # for "a future executor" to implement (merge_approval.py's own module
    # docstring). Reuses is_legal_transition() rather than re-deciding
    # legality inline. Guarded a second time in the UPDATE's own WHERE
    # clause (Status = 'APPROVED') as defense-in-depth against this row
    # having somehow changed underneath the held lock.
    if not is_legal_transition(approval.status, ma.STATUS_EXECUTED):
        raise RuntimeError(
            f"unexpected: MergeApproval {approval.approval_id} status "
            f"{approval.status!r} cannot legally transition to EXECUTED -- aborting"
        )
    cur.execute(
        'UPDATE "MergeApproval" SET "Status" = %s, "ExecutedAt" = NOW(), '
        '"ExecutionAuditLogID" = %s WHERE "ApprovalID" = %s AND "Status" = %s',
        (ma.STATUS_EXECUTED, audit_log_id, approval.approval_id, ma.STATUS_APPROVED),
    )

    # Final invariant check, where feasible: survivor still present, loser
    # now gone. A cheap, direct confirmation on top of merge_group()'s own
    # internal profile-preservation assertion (which already ran, above).
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "PaperID" = %s', (survivor_id,))
    if cur.fetchone() is None:
        raise RuntimeError(
            f"post-merge invariant violated: survivor {survivor_id} is missing after merge_group() -- aborting"
        )
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE "PaperID" = %s', (loser_id,))
    if cur.fetchone() is not None:
        raise RuntimeError(
            f"post-merge invariant violated: loser {loser_id} is still present after merge_group() -- aborting"
        )

    return ExecutionResult(ok=True, approval_id=approval.approval_id, audit_log_id=audit_log_id)
