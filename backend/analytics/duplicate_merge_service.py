"""
Tenant-scoped read/write glue between the Phase 5B duplicate-merge engine
(backend/tools/dedup_papers.py, merge_plan_generator.py,
merge_execution_safety.py, merge_approval.py, merge_executor.py -- all
protected; see backend/reports/phase_5d_backend_api_implementation.md §4)
and the new Phase 5D API views (duplicate_merge_views.py).

Every function here takes the ALREADY-AUTHENTICATED tenant_id as an
explicit argument from the caller (the view, which reads it from
request.user.tenant_id -- never from request data) and either calls an
existing protected-file function unmodified, or adds a tenant check this
layer owns because the protected function it wraps doesn't do that exact
check itself (documented per function below). This module contains ZERO
merge/approval business logic of its own -- it is composition and tenant
filtering only.
"""
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dedup_papers as dp  # noqa: E402
import merge_approval as ma  # noqa: E402
import merge_plan_generator as mpg  # noqa: E402
from merge_execution_safety import (  # noqa: E402
    _fetch_citations,
    compute_plan_fingerprint,
    fetch_paper_tenant_ids,
    validate_same_tenant,
)


# ---------------------------------------------------------------------------
# A. Duplicate detection (read-only)
# ---------------------------------------------------------------------------

def list_candidate_groups(cur, tenant_id, threshold=0.90, confidence_filter=None):
    """Phase 5O: dedup_papers.load_papers_for_tenant() now applies the
    "TenantID" filter entirely in SQL (a narrowly-scoped, explicitly
    authorized addition to dedup_papers.py's candidate-discovery code --
    load_papers() itself, and every other merge-execution function in
    that file, are untouched). This function used to call load_papers()
    with no tenant argument -- loading every tenant's ResearchPaper AND
    Authors rows into Python -- then filter the returned dict down to one
    tenant afterward (see phase_5o_candidate_discovery_scalability_report.md
    for the full before/after). No other tenant's rows are fetched at all
    now, let alone deserialized into Python objects first.

    tenant_id is REQUIRED (load_papers_for_tenant() itself refuses a
    falsy value) -- this function has no cross-tenant fallback path; a
    caller can never reach dp.load_papers()'s global behavior through
    this function. detect_groups()/build_report() only ever see this
    tenant's own papers, so no cross-tenant pair can be formed even
    internally -- true before this phase too, now additionally true one
    layer earlier (the SQL itself), not just in this function's own
    Python filter.

    Candidate-GROUP pagination (as opposed to source-paper pagination)
    is deliberately NOT done here -- it already happens one layer up, in
    duplicate_merge_views.list_candidates() (`groups[offset:offset+limit]`
    on this function's full, already-detected-and-confidence-filtered
    return value). That slicing is safe only because it happens AFTER
    detect_groups()'s full union-find pass over this tenant's complete
    paper set -- detect_groups() is a transitive union-find over
    exact/fuzzy title blocks (dedup_papers.py:195-277); slicing the
    SOURCE ResearchPaper query itself (e.g. a SQL LIMIT/OFFSET on papers
    before grouping) would risk splitting a real duplicate pair across
    two pages and silently losing it -- the exact failure mode Phase 5O's
    brief explicitly forbids. See the Phase 5O report's Task C section
    for the full rationale and the one remaining, honestly-documented
    limitation: full candidate detection for a single tenant still needs
    that tenant's own entire paper set in memory at once (now bounded by
    ONE tenant's volume, never the whole corpus's -- the structural fix
    this phase makes -- but not literally paginatable at the algorithm
    level without a correctness risk this phase does not take).
    """
    papers = dp.load_papers_for_tenant(cur, tenant_id, user_id=None)
    groups = dp.detect_groups(papers, threshold)
    report = dp.build_report(groups, papers)
    if confidence_filter:
        report = [g for g in report if g.get("confidence") == confidence_filter]
    return report


# ---------------------------------------------------------------------------
# B. Merge plan review (read-only)
# ---------------------------------------------------------------------------

def get_plan_for_pair(cur, tenant_id, id_a, id_b):
    """Returns (plan_dict_or_None, error_code_or_None).

    generate_plan_for_real_pair() itself has NO tenant check at all (it
    will happily build a plan for any two real PaperIDs, any tenant) --
    by design it is a pure "given these two IDs" function, same shape as
    every other merge_plan_generator.py entry point. This wrapper adds
    the tenant check this HTTP-facing use needs: both papers must belong
    to the caller's own tenant, checked BEFORE generate_plan_for_real_pair
    runs, via the exact same fetch_paper_tenant_ids()/validate_same_tenant()
    functions merge_approval.create_pending_approval() already uses for
    the analogous check -- reused, not reimplemented.

    Also attaches "plan_fingerprint": generate_pair_plan()'s own return
    dict does not include one (confirmed by reading it) -- the fingerprint
    is computed separately via compute_plan_fingerprint(), the exact same
    function and argument shape merge_executor.py's own test harness
    (test_merge_executor_integration.py::_build_approval) already uses.
    A client needs this value to create an approval for the plan it just
    reviewed.
    """
    survivor_tenant_id, loser_tenant_id = fetch_paper_tenant_ids(cur, id_a, id_b)
    if survivor_tenant_id != tenant_id or loser_tenant_id != tenant_id:
        # Covers both "doesn't exist" and "exists but in another tenant" --
        # fetch_paper_tenant_ids() returns None for a nonexistent PaperID,
        # so both cases fail this same comparison and get the same 404-
        # shaped response, never distinguishing "not yours" from "doesn't
        # exist" to an unauthorized caller (no cross-tenant enumeration).
        return None, "not_found"

    # Both papers are confirmed to exist (and belong to this tenant) by the
    # check above, so generate_plan_for_real_pair()'s own missing_row
    # branch can never trigger here -- raw_fetch is therefore never None
    # on this call path.
    #
    # Phase 5N measured this function issuing 28 SQL queries per call, 6
    # of them exact duplicates of fetch_paper_row()/fetch_authors_rows()/
    # fetch_citations_row() calls generate_plan_for_real_pair() ITSELF
    # already makes internally (to build field_actions/author_content_
    # conflicts/citations_cites_per_year_conflicts) -- this function used
    # to re-fetch all six independently, purely to feed
    # compute_plan_fingerprint(). Phase 5N.1 eliminates that duplication by
    # having generate_plan_for_real_pair() hand back the exact rows it
    # already fetched (return_raw_fetch=True) instead of fetching them a
    # second time here -- the same architectural fix Phase 5M.1 already
    # applied to the citations fields specifically; this generalizes it to
    # winner_row/loser_row/winner_authors/loser_authors too.
    plan, raw_fetch = mpg.generate_plan_for_real_pair(cur, id_a, id_b, return_raw_fetch=True)
    winner_id, loser_id = plan["survivor"], plan["loser"]
    winner_row = raw_fetch["winner_row"]
    loser_row = raw_fetch["loser_row"]
    winner_authors = raw_fetch["winner_authors"]
    loser_authors = raw_fetch["loser_authors"]
    # Phase 5L.1 discovered and fixed a pre-existing, independent defect
    # here: compute_plan_fingerprint()'s winner_citations/loser_citations
    # parameter is documented (see its own docstring) as the RawData_Log-
    # derived COALESCE(...) integer -- the SAME value
    # merge_execution_safety._fetch_citations()/fetch_current_state()
    # feeds execute_approved_merge() at execution time -- never the
    # "Citations" table's own CitationsCount column. This function used to
    # read the WRONG one (Citations.CitationsCount) via its own inline
    # SQL, which happened to be harmless only because the live Citations
    # table has zero rows in every environment this project could inspect
    # (Phase 5L). Phase 5L.1 fixed the VALUE by duplicating the correct
    # expression inline here too; Phase 5M's audit flagged that as fixing
    # the symptom, not the structural risk -- a future edit to either
    # shared helper's expression, made without remembering this duplicate,
    # would silently reintroduce the exact same STALE_FINGERPRINT bug
    # class. Phase 5M.1 removes the duplication entirely: both values now
    # come from the SAME functions execute_approved_merge() itself uses
    # (via fetch_current_state()), so they can never drift apart again.
    #
    # NOT a Phase 5N.1 redundant-fetch target -- Phase 5N's own query-count
    # breakdown explicitly found this specific call pair is NOT a duplicate
    # of generate_plan_for_real_pair()'s internal build_papers_dict_for_
    # pure_functions() query (a different RawData_Log-derived read, used
    # for a different purpose -- pure fuzzy-matching confidence, not the
    # fingerprint), so it is intentionally left as its own fetch here.
    w_cit = _fetch_citations(cur, winner_id)
    l_cit = _fetch_citations(cur, loser_id)
    # Phase 5L.1: CitesPerYear now participates in the fingerprint too (see
    # compute_plan_fingerprint()'s own docstring). Phase 5M.1: sourced from
    # the same fetch_citations_row() merge_execution_safety.fetch_current_state()
    # itself calls. Phase 5N.1: now reused from raw_fetch instead of being
    # fetched a second time here (the third of the three Phase 5N.1 fixes).
    w_citations_row = raw_fetch["winner_citations_row"]
    l_citations_row = raw_fetch["loser_citations_row"]
    w_cites_per_year = w_citations_row.get("CitesPerYear") if w_citations_row else None
    l_cites_per_year = l_citations_row.get("CitesPerYear") if l_citations_row else None
    plan["plan_fingerprint"] = compute_plan_fingerprint(
        winner_id, loser_id, winner_row, loser_row, winner_authors, loser_authors, w_cit, l_cit,
        winner_cites_per_year=w_cites_per_year, loser_cites_per_year=l_cites_per_year,
    )
    return plan, None


# ---------------------------------------------------------------------------
# C. Merge approval (read + write)
# ---------------------------------------------------------------------------

def create_approval_for_tenant(cur, user, survivor_id, loser_id, plan_id, plan_fingerprint):
    """Wraps merge_approval.create_pending_approval() with ONE additional
    check it does not itself make: that both papers belong to the CALLING
    user's own tenant specifically, not merely that they agree with each
    other.

    Evidence of the gap being worked around (reported, not patched, per
    the protected-files rule): create_pending_approval()'s own cross-
    tenant guard is `validate_same_tenant(survivor_tenant_id,
    loser_tenant_id)` -- it only confirms the two papers match EACH OTHER
    (merge_approval.py, create_pending_approval(), the
    fetch_paper_tenant_ids()+validate_same_tenant() call). It never
    compares either paper's tenant to the `tenant_id` argument the caller
    supplies for the new row. So nothing in that function by itself stops
    a caller from authenticating as tenant 1 and creating a MergeApproval
    row stamped TenantID=1 for a pair of papers that actually both belong
    to tenant 2 (agreeing with each other, just not with the caller).

    This is NOT separately exploitable to complete a real cross-tenant
    merge: execute_approved_merge() re-derives the live TenantID from the
    ResearchPaper rows themselves and compares it against the approval's
    OWN stored TenantID (merge_executor.py's Phase 5B check, "the tenant
    both papers agree on must ALSO match the tenant the approval itself
    was recorded under") -- so a ghost approval created this way could
    never execute. But it is still a real gap worth closing at this
    layer: an authenticated tenant-1 user should not be able to create
    ANY MergeApproval row -- even a permanently un-executable one -- that
    references tenant-2's papers. Closed here, not in the protected file.
    """
    survivor_tenant_id, loser_tenant_id = fetch_paper_tenant_ids(cur, survivor_id, loser_id)
    caller_tenant_id = getattr(user, "tenant_id", None)
    if survivor_tenant_id != caller_tenant_id or loser_tenant_id != caller_tenant_id:
        return ma.OperationResult(ok=False, error="cross_tenant_rejected: one or both papers "
                                                    "do not belong to the authenticated user's tenant")
    return ma.create_pending_approval(
        cur, user, survivor_id, loser_id, plan_id, plan_fingerprint, tenant_id=caller_tenant_id,
    )


def list_approvals_for_tenant(cur, tenant_id, status_filter=None, limit=50, offset=0):
    """No protected-file equivalent exists -- merge_approval.py's only
    read function is fetch_current_approval(), an exact-identity lookup
    (survivor, loser, fingerprint), not a list. This is new, read-only,
    tenant-scoped SQL; it duplicates no business logic (no state
    transition, no permission decision, no write) and reuses
    ma.APPROVAL_COLUMNS/ma._row_to_approval so the row shape stays
    identical to what fetch_current_approval() already returns elsewhere."""
    cols_sql = ', '.join(f'"{c}"' for c in ma.APPROVAL_COLUMNS)
    where = 'WHERE "TenantID" = %s'
    params = [tenant_id]
    if status_filter:
        where += ' AND "Status" = %s'
        params.append(status_filter)
    cur.execute(
        f'SELECT {cols_sql} FROM "MergeApproval" {where} '
        f'ORDER BY "CreatedAt" DESC LIMIT %s OFFSET %s',
        params + [limit, offset],
    )
    return [ma._row_to_approval(row) for row in cur.fetchall()]


def get_approval_for_tenant(cur, tenant_id, approval_id):
    """Same rationale as list_approvals_for_tenant(): a single-row,
    tenant-scoped lookup by ApprovalID, which merge_approval.py does not
    provide (its _transition() does the equivalent lookup internally, but
    only as part of a write under FOR UPDATE -- not exposed as a plain
    read)."""
    cols_sql = ', '.join(f'"{c}"' for c in ma.APPROVAL_COLUMNS)
    cur.execute(
        f'SELECT {cols_sql} FROM "MergeApproval" WHERE "ApprovalID" = %s AND "TenantID" = %s',
        (approval_id, tenant_id),
    )
    return ma._row_to_approval(cur.fetchone())
