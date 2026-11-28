"""
Plain-Python core for the Paper Submission & Approval workflow
(PaperSubmission / PaperSubmissionReview).

No Django import anywhere in this file except `django.db.IntegrityError`
(a plain exception class, not an ORM/connection object) -- mirrors
paper_metadata_job_queue.py's own convention of keeping the real logic
testable with a mocked cursor and zero django.setup() dependency. The
Django-facing layer (paper_submission_views.py, paper_submission_serializers.py)
is a thin wrapper around the functions here, including the audit() calls --
exactly like manual_paper_service.py/manual_paper_views.py's existing split
("audit() opens its own cursor, called outside the write's own cursor
block", confirmed from reconciliation_views.py's own comment).

Every function here takes an already-open DB cursor (`cur`) and performs no
commit/rollback of its own -- the caller is responsible for wrapping each
call in its own transaction.atomic(). This is the FIRST Django-facing write
path for "ResearchPaper"/"Authors" FROM A SUBMISSION-APPROVAL FLOW -- it
reuses the exact raw-cursor + transaction.atomic() + SAVEPOINT pattern
manual_paper_service.py already established (and was hardened to fix a
real psycopg2-vs-django.db.IntegrityError bug), not the ORM.
"""
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from django.db import IntegrityError

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dedup_papers as dp  # noqa: E402  (protected file -- read-only reuse of norm_title)

from doi_pipeline.normalize import normalize_doi  # noqa: E402

from . import import_provenance
from . import paper_metadata_job_queue as job_queue

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Status / transition model (same shape as merge_approval.py's
# STATUS_*/LEGAL_TRANSITIONS/is_legal_transition(), a different domain,
# read for its pattern only -- never imported, it is a protected file).
# ---------------------------------------------------------------------------

STATUS_PENDING_REVIEW = "PENDING_REVIEW"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_REVIEWER_UNASSIGNED = "REVIEWER_UNASSIGNED"
ALL_STATUSES = {STATUS_PENDING_REVIEW, STATUS_APPROVED, STATUS_REJECTED, STATUS_REVIEWER_UNASSIGNED}

# PENDING_REVIEW -> APPROVED/REJECTED is the only automated path for a
# plain resolved reviewer. REVIEWER_UNASSIGNED has NO automated exit for
# one (is_legal_transition() correctly maps it to no legal transitions
# below) -- but as of Phase 3.3, a holder of the approve_paper_submissions
# permission CAN approve/reject a REVIEWER_UNASSIGNED submission; that
# bypass is implemented directly in approve_submission()/reject_submission()
# (checked ahead of is_legal_transition(), not as an entry in this table,
# since it depends on `user`, which this table has no way to express).
# Without that permission, resolving REVIEWER_UNASSIGNED is still the
# manual-fix-then-resubmit procedure documented in
# REVIEWER_UNASSIGNED_OPERATIONAL_PROCEDURE below. APPROVED/REJECTED are
# terminal, same as merge_approval.py's own REJECTED/REVOKED/EXECUTED.
LEGAL_TRANSITIONS = {
    STATUS_PENDING_REVIEW: {STATUS_APPROVED, STATUS_REJECTED},
    STATUS_REVIEWER_UNASSIGNED: set(),
    STATUS_APPROVED: set(),
    STATUS_REJECTED: set(),
}

REVIEWER_UNASSIGNED_OPERATIONAL_PROCEDURE = (
    "For a user WITHOUT the approve_paper_submissions permission, no path "
    "exists out of REVIEWER_UNASSIGNED other than this manual procedure. "
    "An operator must first correct the researcher's Works_In row(s) (make "
    "exactly one current-position row point at a Department whose HeadID, "
    "or whose College.DeanID, resolves to a real Users row in the same "
    "tenant), then the researcher resubmits a fresh PaperSubmission for the "
    "same DOI (the old REVIEWER_UNASSIGNED row does not block this -- the "
    "uq_paper_submission_active_doi index excludes non-active statuses only; "
    "REVIEWER_UNASSIGNED IS active, so the operator should also be aware the "
    "stale row must be handled -- e.g. a future phase's explicit "
    "cancel/superseded transition -- before a second submission for the "
    "same DOI can be created; this phase does not implement that transition "
    "either, so today a second REVIEWER_UNASSIGNED row for the same DOI "
    "is -- correctly -- blocked by the same unique index until an operator "
    "intervenes at the database level.) As of Phase 3.3, a holder of "
    "approve_paper_submissions can instead resolve it directly via the "
    "normal approve/reject endpoints -- see approve_submission()/"
    "reject_submission()."
)


def is_legal_transition(current_status, target_status):
    return target_status in LEGAL_TRANSITIONS.get(current_status, set())


REVIEWER_SCOPE_DEPARTMENT = "DEPARTMENT"
REVIEWER_SCOPE_COLLEGE = "COLLEGE"


class SubmissionError(Exception):
    """Carries a short, safe `code` the view translates to an HTTP status --
    never a raw exception message exposed to the client (brief Section 8)."""
    def __init__(self, code: str, detail: Optional[str] = None):
        self.code = code
        self.detail = detail
        super().__init__(detail or code)


@dataclass(frozen=True)
class ReviewerResolution:
    reviewer_user_id: Optional[int]
    scope: Optional[str]            # DEPARTMENT / COLLEGE / None
    department_id: Optional[int]    # the department walked through, even on failure
    unassigned_reason: Optional[str]  # set only when reviewer_user_id is None


def _user_in_tenant(cur, user_id, tenant_id) -> bool:
    cur.execute('SELECT 1 FROM "Users" WHERE "UserID" = %s AND "TenantID" = %s', (user_id, tenant_id))
    return cur.fetchone() is not None


def resolve_reviewer(cur, tenant_id, researcher_user_id) -> ReviewerResolution:
    """Server-side only (brief Section 4) -- never accepts a department,
    college, or reviewer id from the client; this function is the ONLY
    source of ReviewerUserID/ReviewerScope for a new submission.

    Resolution order: Works_In -> Department.HeadID, falling back to
    Department.CollegeID -> College.DeanID. Fails safe (reviewer_user_id =
    None) rather than guessing when the researcher's current department is
    missing or ambiguous -- confirmed, this schema has NO constraint
    forcing exactly one IsCurrentPosition=TRUE row per researcher
    (Works_In's primary key is (UserID, DepartmentID, StartDate), nothing
    narrower), so ambiguity is a real case this function must detect, not
    a hypothetical one. It never arbitrarily picks the first matching row.

    Also refuses to assign the researcher as their own reviewer (self-
    approval prevention starts here, not only at approve_submission()) --
    if the resolved head/dean IS the submitting researcher, that tier is
    treated as unavailable and resolution falls through to the next one.
    """
    cur.execute(
        'SELECT "DepartmentID" FROM "Works_In" '
        'WHERE "UserID" = %s AND "IsCurrentPosition" = TRUE',
        (researcher_user_id,),
    )
    rows = cur.fetchall()
    if len(rows) == 0:
        return ReviewerResolution(None, None, None, "NO_CURRENT_DEPARTMENT")
    if len(rows) > 1:
        # Real, schema-permitted ambiguity -- never arbitrarily select one.
        return ReviewerResolution(None, None, None, "AMBIGUOUS_CURRENT_DEPARTMENT")

    department_id = rows[0][0]
    cur.execute(
        'SELECT "HeadID", "CollegeID", "TenantID" FROM "Department" WHERE "DepartmentID" = %s',
        (department_id,),
    )
    dept_row = cur.fetchone()
    if dept_row is None:
        return ReviewerResolution(None, None, department_id, "DEPARTMENT_NOT_FOUND")
    head_id, college_id, dept_tenant_id = dept_row

    if dept_tenant_id is not None and dept_tenant_id != tenant_id:
        # Defense-in-depth: a researcher's Works_In should never point at a
        # Department in another tenant. If it somehow does, never trust it
        # as a reviewer source -- this is a cross-tenant-access guard, not
        # just a data-quality one (brief Section 4, "Security").
        return ReviewerResolution(None, None, department_id, "DEPARTMENT_TENANT_MISMATCH")

    if head_id is not None and head_id != researcher_user_id and _user_in_tenant(cur, head_id, tenant_id):
        return ReviewerResolution(head_id, REVIEWER_SCOPE_DEPARTMENT, department_id, None)

    if college_id is not None:
        cur.execute('SELECT "DeanID" FROM "College" WHERE "CollegeID" = %s', (college_id,))
        college_row = cur.fetchone()
        if college_row and college_row[0] is not None and college_row[0] != researcher_user_id:
            dean_id = college_row[0]
            if _user_in_tenant(cur, dean_id, tenant_id):
                return ReviewerResolution(dean_id, REVIEWER_SCOPE_COLLEGE, department_id, None)

    return ReviewerResolution(None, None, department_id, "NO_VALID_REVIEWER")


# ---------------------------------------------------------------------------
# A. Create submission
# ---------------------------------------------------------------------------

def find_active_submission_for_doi(cur, tenant_id, normalized_doi):
    """Read-only. Returns the SubmissionID of an existing active
    (PENDING_REVIEW/REVIEWER_UNASSIGNED) submission for this tenant+DOI, or
    None. Backed by uq_paper_submission_active_doi as the authoritative,
    race-safe guard (see create_submission_from_job())."""
    cur.execute(
        'SELECT "SubmissionID" FROM "PaperSubmission" '
        'WHERE "TenantID" = %s AND "Doi" = %s '
        f'AND "Status" IN (\'{STATUS_PENDING_REVIEW}\', \'{STATUS_REVIEWER_UNASSIGNED}\') LIMIT 1',
        (tenant_id, normalized_doi),
    )
    row = cur.fetchone()
    return row[0] if row else None


def create_submission_from_job(cur, user, job_id):
    """Caller MUST already be inside transaction.atomic(). Returns
    (submission_id, status, reviewer_resolution) on success; raises
    SubmissionError(code) on any validation failure -- never creates a
    partial row.

    Race-safety: find_active_submission_for_doi() is re-checked here,
    immediately before the INSERT, inside the same transaction -- and
    backed by uq_paper_submission_active_doi as the final, authoritative
    guard against two concurrent requests for the same DOI (caught as
    django.db.IntegrityError, the same fix already applied to
    manual_paper_service.create_manual_paper() for the identical
    psycopg2-vs-Django exception-wrapping mismatch -- never
    psycopg2.errors.UniqueViolation here either)."""
    job = job_queue.get_job_for_tenant(cur, user.tenant_id, job_id)
    if job is None:
        raise SubmissionError("job_not_found")
    if job.requested_by_user_id != user.user_id:
        # Indistinguishable from "not found" to the caller -- matches
        # get_job_for_tenant()'s own cross-tenant convention; a researcher
        # must not learn that a DIFFERENT user's job even exists.
        raise SubmissionError("job_not_found")
    if job.status != job_queue.STATUS_SUCCEEDED:
        raise SubmissionError("job_not_succeeded", f"job status is {job.status}")
    if not job.result_payload:
        raise SubmissionError("job_not_succeeded", "job has no result payload")

    # Pre-existing bug, fixed here (Phase 3.2, Slice 4 investigation):
    # paper_metadata_job_queue._row_to_job() does not normalize
    # ResultPayload the way this module's own _row_to_submission()
    # already normalizes MetadataSnapshot -- a raw django.db.connection
    # cursor (confirmed empirically, this phase) returns a JSONB column
    # as a plain Python str, not an auto-parsed dict. Passing that str
    # straight into json.dumps() below would double-encode it (a JSON
    # string-of-a-string), corrupting MetadataSnapshot and making every
    # later snapshot.get(...) call in _create_paper_from_snapshot() blow
    # up with AttributeError. Normalized defensively here, once, same
    # pattern as _row_to_submission().
    result_payload = job.result_payload
    if isinstance(result_payload, str):
        result_payload = json.loads(result_payload)

    normalized_doi = normalize_doi(job.doi)
    if not normalized_doi:
        raise SubmissionError("invalid_doi")

    if find_active_submission_for_doi(cur, user.tenant_id, normalized_doi):
        raise SubmissionError("duplicate_active_submission")

    resolution = resolve_reviewer(cur, user.tenant_id, user.user_id)
    status = STATUS_PENDING_REVIEW if resolution.reviewer_user_id else STATUS_REVIEWER_UNASSIGNED

    try:
        cur.execute('SAVEPOINT sp_paper_submission')
        cur.execute(
            '''INSERT INTO "PaperSubmission" (
                "TenantID", "ResearcherUserID", "MetadataJobID", "Doi",
                "MetadataSnapshot", "Status", "ReviewerUserID", "ReviewerScope",
                "ReviewerDepartmentID"
            ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
            RETURNING "SubmissionID"''',
            (
                user.tenant_id, user.user_id, job.job_id, normalized_doi,
                json.dumps(result_payload), status,
                resolution.reviewer_user_id, resolution.scope, resolution.department_id,
            ),
        )
        submission_id = cur.fetchone()[0]
        cur.execute('RELEASE SAVEPOINT sp_paper_submission')
    except IntegrityError:
        cur.execute('ROLLBACK TO SAVEPOINT sp_paper_submission')
        raise SubmissionError("duplicate_active_submission")

    return submission_id, status, resolution


# ---------------------------------------------------------------------------
# B. List / inspect (scope enforced in the query itself, not post-filtered)
# ---------------------------------------------------------------------------

_SUBMISSION_COLS = [
    "SubmissionID", "TenantID", "ResearcherUserID", "MetadataJobID", "Doi",
    "MetadataSnapshot", "Status", "ReviewerUserID", "ReviewerScope",
    "ReviewerDepartmentID", "CreatedAt", "UpdatedAt", "DecidedAt", "CreatedPaperID",
]
_SUBMISSION_COLS_SQL = ', '.join(f'"{c}"' for c in _SUBMISSION_COLS)


@dataclass(frozen=True)
class Submission:
    submission_id: int
    tenant_id: int
    researcher_user_id: int
    metadata_job_id: int
    doi: str
    metadata_snapshot: dict
    status: str
    reviewer_user_id: Optional[int]
    reviewer_scope: Optional[str]
    reviewer_department_id: Optional[int]
    created_at: object
    updated_at: object
    decided_at: object
    created_paper_id: Optional[int]

    def to_dict(self, *, include_snapshot: bool = True) -> dict:
        d = {
            "submissionId": self.submission_id,
            "doi": self.doi,
            "status": self.status,
            "reviewerUserId": self.reviewer_user_id,
            "reviewerScope": self.reviewer_scope,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
            "decidedAt": self.decided_at.isoformat() if self.decided_at else None,
            "createdPaperId": self.created_paper_id,
        }
        if include_snapshot:
            d["metadataSnapshot"] = self.metadata_snapshot
        return d


def _row_to_submission(row) -> Optional[Submission]:
    if row is None:
        return None
    vals = list(row)
    snapshot = vals[5]
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    vals[5] = snapshot
    return Submission(*vals)


def list_submissions_for_researcher(cur, tenant_id, researcher_user_id, limit=50, offset=0):
    cur.execute(
        f'SELECT {_SUBMISSION_COLS_SQL} FROM "PaperSubmission" '
        'WHERE "TenantID" = %s AND "ResearcherUserID" = %s '
        'ORDER BY "CreatedAt" DESC LIMIT %s OFFSET %s',
        (tenant_id, researcher_user_id, limit, offset),
    )
    return [_row_to_submission(r) for r in cur.fetchall()]


def list_submissions_for_reviewer(cur, tenant_id, reviewer_user_id, limit=50, offset=0):
    cur.execute(
        f'SELECT {_SUBMISSION_COLS_SQL} FROM "PaperSubmission" '
        'WHERE "TenantID" = %s AND "ReviewerUserID" = %s '
        'ORDER BY "CreatedAt" DESC LIMIT %s OFFSET %s',
        (tenant_id, reviewer_user_id, limit, offset),
    )
    return [_row_to_submission(r) for r in cur.fetchall()]


def get_submission_for_user(cur, tenant_id, submission_id, user_id):
    """Tenant-scoped, and scoped to users who are either the submitting
    researcher OR the assigned reviewer -- enforced in this WHERE clause,
    not by fetching the row and checking afterward (brief Section 6.B).
    Returns None for "doesn't exist", "wrong tenant", and "exists but
    neither your submission nor your review" alike -- deliberately
    indistinguishable, same convention as every other tenant-scoped lookup
    in this project."""
    cur.execute(
        f'SELECT {_SUBMISSION_COLS_SQL} FROM "PaperSubmission" '
        'WHERE "SubmissionID" = %s AND "TenantID" = %s '
        'AND ("ResearcherUserID" = %s OR "ReviewerUserID" = %s)',
        (submission_id, tenant_id, user_id, user_id),
    )
    return _row_to_submission(cur.fetchone())


# ---------------------------------------------------------------------------
# C/D. Approve / Reject
# ---------------------------------------------------------------------------

def _lock_submission_for_tenant(cur, tenant_id, submission_id):
    """SELECT ... FOR UPDATE, tenant-scoped. The row lock this acquires is
    what makes two concurrent approve/reject calls on the same submission
    safe without any extra locking -- the second caller blocks here until
    the first's transaction commits or rolls back, then re-reads the
    now-updated Status and fails the is_legal_transition() check below --
    same mutual-exclusion shape as merge_approval.py's own _transition()."""
    cur.execute(
        'SELECT "SubmissionID", "TenantID", "ResearcherUserID", "Doi", '
        '"MetadataSnapshot", "Status", "ReviewerUserID", "ReviewerScope" '
        'FROM "PaperSubmission" WHERE "SubmissionID" = %s AND "TenantID" = %s FOR UPDATE',
        (submission_id, tenant_id),
    )
    return cur.fetchone()


def _find_journal_id(cur, journal_name):
    """Same read-only, never-auto-create convention as
    manual_paper_service._find_journal_id() -- intentionally not imported
    from there (that module is not a shared library this file should
    couple to) but kept byte-for-byte equivalent in behavior."""
    if not journal_name or not str(journal_name).strip():
        return None
    cur.execute(
        'SELECT "JournalID" FROM "Journals" WHERE LOWER("JournalName") = LOWER(%s) LIMIT 1',
        (str(journal_name).strip(),),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _create_paper_from_snapshot(cur, tenant_id, doi, snapshot):
    """Approval-time ResearchPaper + Authors creation from the frozen
    MetadataSnapshot. Reuses manual_paper_service.create_manual_paper()'s
    exact SAVEPOINT + `except django.db.IntegrityError` pattern for the
    DOI-uniqueness race (uq_paper_doi_normalized) -- never
    psycopg2.errors.UniqueViolation, for the same confirmed reason (Django's
    connection.cursor() always re-wraps the driver exception first).

    Returns (paper_id, journal_id) -- journal_id (possibly None, if the
    snapshot's journal name matched nothing in "Journals") is returned
    too so the caller can attribute PaperFieldProvenance for it without
    re-deriving it a second time (Phase 3.2, Slice 4)."""
    title = (snapshot.get("paper_title") or "").strip()
    if not title:
        raise SubmissionError("invalid_metadata", "metadata snapshot has no title")
    norm_title = dp.norm_title(title)
    journal_name = snapshot.get("journal")
    journal_id = _find_journal_id(cur, journal_name)

    raw_log = {
        "source": "doi_submission",
        "field_sources": snapshot.get("field_sources") or {},
        "provider_source": snapshot.get("source"),
    }
    if journal_name and journal_id is None:
        # Same documented limitation as manual_paper_service._find_journal_id():
        # an unmatched journal name is preserved, never auto-created as a new
        # Journals row.
        raw_log["unmatched_journal_name"] = journal_name

    try:
        cur.execute('SAVEPOINT sp_paper_submission_approve')
        cur.execute(
            '''INSERT INTO "ResearchPaper" (
                "TenantID", "Title", "NormalizedTitle", "Abstract", "PubYear",
                "DOI", "JournalID", "Source", "IsVerified", "ScrapedAt", "RawData_Log"
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'DOI_Submission', FALSE, NOW(), %s::jsonb)
            RETURNING "PaperID"''',
            (
                tenant_id, title, norm_title, snapshot.get("abstract") or None,
                snapshot.get("year"), doi, journal_id, json.dumps(raw_log),
            ),
        )
        paper_id = cur.fetchone()[0]
        cur.execute('RELEASE SAVEPOINT sp_paper_submission_approve')
    except IntegrityError:
        cur.execute('ROLLBACK TO SAVEPOINT sp_paper_submission_approve')
        raise SubmissionError("doi_conflict", "DOI already belongs to another paper")

    # No UserID resolution attempted here -- the snapshot's authors are
    # plain {name, orcid, affiliation} dicts from the DOI provider, with no
    # UserID of any kind (unlike manual-paper-entry's own author input
    # shape, which can carry an optional user_id). Every row is therefore
    # AuthorNameRaw-only by construction; no ON CONFLICT is needed since
    # paper_id is freshly created and cannot already have Authors rows.
    for order, author in enumerate(snapshot.get("authors") or [], start=1):
        name = (author.get("name") or "").strip() if isinstance(author, dict) else ""
        cur.execute(
            '''INSERT INTO "Authors" (
                "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified"
            ) VALUES (%s, %s, FALSE, 0.0, 'doi_submission', %s, FALSE)''',
            (paper_id, order, name),
        )
    return paper_id, journal_id


def approve_submission(cur, user, submission_id):
    """Caller MUST already be inside transaction.atomic(). Raises
    SubmissionError(code) with ZERO write SQL issued beyond this point if
    any check fails -- paper/author creation only happens after every
    guard below passes. If paper creation fails (e.g. doi_conflict), the
    exception propagates and the caller's transaction.atomic() rolls back
    everything, including the row lock -- nothing partial is ever left
    behind (brief Section 6.C's explicit rollback requirement)."""
    row = _lock_submission_for_tenant(cur, user.tenant_id, submission_id)
    if row is None:
        raise SubmissionError("not_found")
    (sid, tenant_id, researcher_id, doi, snapshot_json, status,
     reviewer_id, reviewer_scope) = row

    # Self-approval is checked FIRST and unconditionally -- the
    # approve_paper_submissions permission never overrides this, matching
    # resolve_reviewer()'s own self-exclusion (defense-in-depth, same
    # pattern as before this Slice: two independent checks agreeing on
    # purpose, e.g. validate_against_plan()'s own reversed check).
    if researcher_id == user.user_id:
        raise SubmissionError("self_approval_rejected")

    # Phase 3.3: a holder of approve_paper_submissions may act on ANY
    # submission in their own tenant, not only the one they were resolved
    # as the reviewer for -- this is the only permission-code check in this
    # module, and it is deliberately evaluated AFTER tenant scoping
    # (_lock_submission_for_tenant already filtered on user.tenant_id) so it
    # can never be used to reach across tenants.
    is_permission_holder = user.has_litrix_perm('approve_paper_submissions')
    if reviewer_id != user.user_id and not is_permission_holder:
        raise SubmissionError("permission_denied")

    if status == STATUS_REVIEWER_UNASSIGNED:
        # The ONLY way out of REVIEWER_UNASSIGNED: there is no resolved
        # reviewer to match by definition, so this is gated strictly on the
        # permission rather than on is_legal_transition() (which still
        # correctly maps this status to no legal transitions for a plain
        # reviewer-shaped actor).
        if not is_permission_holder:
            raise SubmissionError("illegal_transition", f"cannot approve from status {status}")
    elif not is_legal_transition(status, STATUS_APPROVED):
        # Covers "already APPROVED/REJECTED" (duplicate-approval protection).
        raise SubmissionError("illegal_transition", f"cannot approve from status {status}")

    snapshot = snapshot_json if isinstance(snapshot_json, dict) else json.loads(snapshot_json)
    paper_id, journal_id = _create_paper_from_snapshot(cur, tenant_id, doi, snapshot)

    cur.execute(
        'UPDATE "PaperSubmission" SET "Status" = %s, "CreatedPaperID" = %s, '
        '"DecidedAt" = NOW(), "UpdatedAt" = NOW() '
        'WHERE "SubmissionID" = %s AND "Status" = %s',
        (STATUS_APPROVED, paper_id, submission_id, status),
    )
    if cur.rowcount != 1:
        # The row lock above should make this unreachable (no concurrent
        # writer can have changed Status between the lock and here), but
        # checked explicitly rather than assumed -- the same defensive
        # posture execute_approved_merge() itself documents for its own
        # final UPDATE.
        raise SubmissionError("illegal_transition", "submission status changed concurrently")

    decision_capacity = "REVIEWER" if reviewer_id == user.user_id else "PERMISSION"
    cur.execute(
        'INSERT INTO "PaperSubmissionReview" '
        '("SubmissionID", "ReviewerUserID", "Decision", "ReviewerScope", "DecisionCapacity") '
        'VALUES (%s, %s, %s, %s, %s)',
        (submission_id, user.user_id, "APPROVED", reviewer_scope, decision_capacity),
    )

    # Phase 3.2, Slice 4: resolve the ImportRun/PaperImportRecord created
    # at submission time (NEVER by DOI -- see find_doi_submission_import_run()),
    # transition it to CREATED/RESOLVED in this SAME atomic block, and
    # attribute each applied field to its real provider from the frozen
    # snapshot's own field_sources. A submission that predates this
    # wiring (no ImportRun found, or one found with no PENDING_APPROVAL
    # record on it) gets a retroactive "legacy" ImportRun + record
    # instead, written in this same transaction.
    title = (snapshot.get("paper_title") or "").strip()
    field_sources = snapshot.get("field_sources") or {}
    fallback_source = snapshot.get("source")
    field_values_and_sources = {
        "Title": (title, field_sources.get("paper_title")),
        "Abstract": (snapshot.get("abstract"), field_sources.get("abstract")),
        "PubYear": (snapshot.get("year"), field_sources.get("year")),
        "DOI": (doi, field_sources.get("doi")),
        "JournalID": (journal_id, field_sources.get("journal")),
    }
    source_record_id = f"doi:{doi}"

    import_run_id = import_provenance.find_doi_submission_import_run(cur, submission_id)
    pending = import_provenance.find_pending_approval_record(cur, import_run_id) if import_run_id else None

    if pending is not None:
        record_id, _pir_tenant_id, _pir_researcher_id = pending
        import_provenance.mark_pending_approval_resolved(cur, record_id, paper_id)
        missing_source_fields = import_provenance.write_doi_submission_provenance(
            cur, import_run_id, record_id, paper_id, field_values_and_sources, fallback_source)
        import_provenance.recompute_import_run_counts(cur, import_run_id)
    else:
        import_run_id, record_id = import_provenance.create_legacy_import_run_and_record(
            cur, tenant_id, researcher_id, paper_id, submission_id, source_record_id)
        missing_source_fields = import_provenance.write_doi_submission_provenance(
            cur, import_run_id, record_id, paper_id, field_values_and_sources, fallback_source)

    if missing_source_fields:
        # Never silently guess a provider -- logged so it's visible, not
        # propagated through this function's return value (which stays
        # paper_id-only, same as before this Slice, since
        # paper_submission_views.py and the existing test suite both
        # depend on that exact shape).
        logger.warning(
            "DOI Submission %s approval: no resolvable SourceProvider for field(s) %s -- "
            "no PaperFieldProvenance row written for them.",
            submission_id, missing_source_fields,
        )

    return paper_id


def reject_submission(cur, user, submission_id, reason):
    """Caller MUST already be inside transaction.atomic(). Requires a
    non-blank `reason` (brief Section 6.D) -- never creates a ResearchPaper."""
    if not reason or not str(reason).strip():
        raise SubmissionError("reason_required")

    row = _lock_submission_for_tenant(cur, user.tenant_id, submission_id)
    if row is None:
        raise SubmissionError("not_found")
    (sid, tenant_id, researcher_id, doi, snapshot_json, status,
     reviewer_id, reviewer_scope) = row

    # Self-rejection is blocked unconditionally too, same placement and
    # reasoning as approve_submission()'s own check: a self-rejection would
    # still be recorded as DecisionCapacity='PERMISSION', which misrepresents
    # a withdrawal as a review decision. A proper "withdraw my own
    # submission" action belongs as its own status in a later phase, not as
    # a self-reject through this reviewer-facing endpoint.
    if researcher_id == user.user_id:
        raise SubmissionError("self_approval_rejected")

    # Phase 3.3: same approve_paper_submissions check as approve_submission().
    is_permission_holder = user.has_litrix_perm('approve_paper_submissions')
    if reviewer_id != user.user_id and not is_permission_holder:
        raise SubmissionError("permission_denied")

    if status == STATUS_REVIEWER_UNASSIGNED:
        if not is_permission_holder:
            raise SubmissionError("illegal_transition", f"cannot reject from status {status}")
    elif not is_legal_transition(status, STATUS_REJECTED):
        raise SubmissionError("illegal_transition", f"cannot reject from status {status}")

    cur.execute(
        'UPDATE "PaperSubmission" SET "Status" = %s, "DecidedAt" = NOW(), "UpdatedAt" = NOW() '
        'WHERE "SubmissionID" = %s AND "Status" = %s',
        (STATUS_REJECTED, submission_id, status),
    )
    if cur.rowcount != 1:
        raise SubmissionError("illegal_transition", "submission status changed concurrently")

    decision_capacity = "REVIEWER" if reviewer_id == user.user_id else "PERMISSION"
    cur.execute(
        'INSERT INTO "PaperSubmissionReview" '
        '("SubmissionID", "ReviewerUserID", "Decision", "Reason", "ReviewerScope", "DecisionCapacity") '
        'VALUES (%s, %s, %s, %s, %s, %s)',
        (submission_id, user.user_id, "REJECTED", str(reason).strip(), reviewer_scope, decision_capacity),
    )

    # Phase 3.2, Slice 4: transition the PENDING_APPROVAL/PENDING
    # PaperImportRecord (found via its ImportRun, NEVER by DOI) to
    # REJECTED/RESOLVED. No paper, no provenance. A legacy submission
    # (no record found) gets nothing extra -- there is nothing to
    # transition.
    import_run_id = import_provenance.find_doi_submission_import_run(cur, submission_id)
    pending = import_provenance.find_pending_approval_record(cur, import_run_id) if import_run_id else None
    if pending is not None:
        record_id, _pir_tenant_id, _pir_researcher_id = pending
        import_provenance.mark_pending_approval_rejected(cur, record_id)
