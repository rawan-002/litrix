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

from doi_pipeline.identity_match import (  # noqa: E402
    TITLE_JACCARD_MIN,
    YEAR_DIFF_MAX,
    author_lists_overlap,
    doi_identity_match,
)
from doi_pipeline.normalize import normalize_doi, title_token_jaccard  # noqa: E402

import author_linking  # noqa: E402

from . import import_provenance
from . import paper_metadata_job_queue as job_queue
from .display_name import FIELD_SEP, RECORD_SEP, decode_linked_user_display_names, resolve_display_name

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

# Phase 3.3: a submission is either NEW (the DOI resolves to no existing
# ResearchPaper -- approval creates one) or CLAIM (the DOI already belongs
# to a ResearchPaper somewhere -- global, not tenant-scoped, matching
# uq_paper_doi_normalized's own global uniqueness -- approval only links
# the researcher into that paper's Authors, creating nothing). Mirrors the
# DB CHECK constraint added in 20261202_paper_submission_claim_and_author_order.sql.
SUBMISSION_TYPE_NEW = "NEW"
SUBMISSION_TYPE_CLAIM = "CLAIM"
ALL_SUBMISSION_TYPES = {SUBMISSION_TYPE_NEW, SUBMISSION_TYPE_CLAIM}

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
    (PENDING_REVIEW/REVIEWER_UNASSIGNED) NEW submission for this tenant+DOI,
    or None. Backed by uq_paper_submission_active_doi as the authoritative,
    race-safe guard (see create_submission_from_job()).

    Phase 3.3: scoped to SubmissionType='NEW' ONLY, matching that index's
    own predicate after this phase's migration re-scoped it the same way --
    a CLAIM submission for the same DOI/paper is governed by a SEPARATE
    index (uq_paper_submission_active_claim, see find_active_claim_for_paper()
    below), specifically so two different co-authors in the same tenant can
    each have an active CLAIM on the same paper at the same time, and so a
    CLAIM never collides with (or blocks) a genuinely new submission for a
    DOI that coincidentally matches."""
    cur.execute(
        'SELECT "SubmissionID" FROM "PaperSubmission" '
        'WHERE "TenantID" = %s AND "Doi" = %s AND "SubmissionType" = %s '
        f'AND "Status" IN (\'{STATUS_PENDING_REVIEW}\', \'{STATUS_REVIEWER_UNASSIGNED}\') LIMIT 1',
        (tenant_id, normalized_doi, SUBMISSION_TYPE_NEW),
    )
    row = cur.fetchone()
    return row[0] if row else None


def find_active_claim_for_paper(cur, tenant_id, existing_paper_id, researcher_user_id):
    """Read-only. Returns the SubmissionID of an existing active CLAIM
    submission by THIS researcher on THIS paper, or None. Backed by
    uq_paper_submission_active_claim as the authoritative, race-safe guard
    -- deliberately scoped by ResearcherUserID (not just paper+tenant) so
    two different co-authors claiming the same paper never collide with
    each other, only with themselves re-claiming the same paper twice."""
    cur.execute(
        'SELECT "SubmissionID" FROM "PaperSubmission" '
        'WHERE "TenantID" = %s AND "ExistingPaperID" = %s AND "ResearcherUserID" = %s '
        'AND "SubmissionType" = %s '
        f'AND "Status" IN (\'{STATUS_PENDING_REVIEW}\', \'{STATUS_REVIEWER_UNASSIGNED}\') LIMIT 1',
        (tenant_id, existing_paper_id, researcher_user_id, SUBMISSION_TYPE_CLAIM),
    )
    row = cur.fetchone()
    return row[0] if row else None


def find_existing_paper_by_doi_global(cur, normalized_doi):
    """Read-only, deliberately GLOBAL -- NO TenantID filter. The
    shared-paper policy (uq_paper_doi_normalized) is itself a global
    constraint, not a per-tenant one, so "does this DOI already exist"
    must be answered the same way; scoping this to a tenant would let a
    researcher create a duplicate ResearchPaper for a DOI another tenant
    already owns. Used both to decide NEW vs CLAIM at submission-creation
    time and to RE-VERIFY at approval time (Phase 3.3 correction: never
    trust a client-supplied existingPaperId or a snapshot taken earlier)."""
    # Deliberately NOT filtering out excluded rows here: "ResearchPaper"
    # still enforces uq_paper_doi_normalized across ALL rows regardless of
    # "ExcludedReason", so skipping an excluded row here would let a new
    # submission attempt a doomed, constraint-violating INSERT for a DOI
    # that's already taken -- worse than today's correct (if confusing)
    # CLAIM offer against the excluded row. A DOI collision with an
    # excluded junk record needs human resolution either way; the CLAIM
    # flow surfacing it is the lesser-risk path.
    cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE LOWER("DOI") = LOWER(%s)', (normalized_doi,))
    row = cur.fetchone()
    return row[0] if row else None


def list_claimable_authors(cur, paper_id):
    """Every Authors row for a paper, in AuthorOrder, as plain dicts --
    `hasUser` is True for a row that already has a UserID. Phase 3.3
    correction: "only rows with hasUser=false are selectable" for a CLAIM
    -- enforced by the caller (the UPDATE in approve_submission()'s CLAIM
    branch re-checks "UserID" IS NULL atomically; this function itself is
    read-only and returns the FULL list, unfiltered, so a preview UI can
    still show already-claimed names for context)."""
    cur.execute(
        'SELECT "AuthorLinkID", "AuthorOrder", "AuthorNameRaw", "UserID" '
        'FROM "Authors" WHERE "PaperID" = %s ORDER BY "AuthorOrder" ASC',
        (paper_id,),
    )
    return [
        {"authorId": r[0], "authorOrder": r[1], "name": r[2], "hasUser": r[3] is not None}
        for r in cur.fetchall()
    ]


def find_existing_paper_for_claim_preview(cur, raw_doi):
    """Read-only. Normalizes `raw_doi` and returns (normalized_doi,
    existing_paper_or_None), where existing_paper is
    {paperId, title, journal, year, authors: [...]} from
    list_claimable_authors() above, or None if no ResearchPaper exists for
    this DOI anywhere (NEW case). normalized_doi is None if `raw_doi`
    doesn't normalize to anything -- the caller (check_doi() view) treats
    that as invalid_doi.

    journal/year bug fix (2026-12-07): added so the CLAIM preview dialog
    can show the paper Litrix already has on file, instead of relying on a
    fresh CrossRef/OpenAlex lookup that can come back thin for a DOI
    that's already in our own database. Both fields are already public on
    the paper (same already-returned title) -- no new privacy exposure,
    no change to this function's deliberately global (non-tenant-scoped)
    existence check."""
    normalized_doi = normalize_doi(raw_doi)
    if not normalized_doi:
        return None, None
    paper_id = find_existing_paper_by_doi_global(cur, normalized_doi)
    if paper_id is None:
        return normalized_doi, None
    cur.execute(
        'SELECT p."Title", p."PubYear", j."JournalName" '
        'FROM "ResearchPaper" p LEFT JOIN "Journals" j ON j."JournalID" = p."JournalID" '
        'WHERE p."PaperID" = %s',
        (paper_id,),
    )
    row = cur.fetchone()
    existing_paper = {
        "paperId": paper_id,
        "title": row[0] if row else None,
        "year": row[1] if row else None,
        "journal": row[2] if row else None,
        "authors": list_claimable_authors(cur, paper_id),
    }
    return normalized_doi, existing_paper


def detect_doi_identity_conflict(cur, normalized_doi, fresh_payload):
    """Read + conditional write. Call this once a DOI-metadata-job
    SUCCEEDS with fresh provider data (`fresh_payload`: paper_metadata_
    by_doi()'s dict shape -- paper_title/year/authors) for `normalized_doi`.
    Checks whether an EXISTING ResearchPaper already holding this DOI is
    plausibly a DIFFERENT paper -- the downstream, researcher-facing
    symptom of the same contamination class a title-based DOI enrichment
    can cause (see affiliation_verifier.py's resolve_doi_by_title()
    hardening for one such root cause this guards against even before
    every site like it is fixed).

    Uses the SAME shared rule as resolve_doi_by_title() and
    audit_doi_identity_network.py (doi_pipeline.identity_match.
    doi_identity_match() -- the 2026-12-07 decision): a conflict is
    simply `not doi_identity_match(...)` -- title Jaccard < 0.9, OR year
    missing/differs by more than 1, OR insufficient whole-author-list
    overlap. There is deliberately no separate, more lenient threshold
    for "is the existing record still right" vs. "should a new DOI be
    confirmed" -- the same evidence bar applies both ways, per the
    explicit "use ONE shared function for all three places" decision.

    On a genuine contradiction: flags the EXISTING paper by setting
    VerificationSource='manual-review' (idempotent -- a no-op, no second
    write, if already flagged) and returns a dict for the caller to both
    show the researcher a neutral message and write an audit() entry.
    audit() itself opens its own cursor and is Django-view-layer-only (see
    this module's own docstring on the audit()/cursor split) -- it is
    deliberately NOT called from here.

    Returns None when there is no existing paper for this DOI (a genuine
    NEW submission -- nothing to protect) or when the existing paper's
    data does not contradict the fresh payload."""
    existing_paper_id = find_existing_paper_by_doi_global(cur, normalized_doi)
    if existing_paper_id is None:
        return None

    cur.execute(
        'SELECT "Title", "PubYear" FROM "ResearchPaper" WHERE "PaperID" = %s',
        (existing_paper_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    existing_title, existing_year = row

    cur.execute(
        '''
        SELECT
            COALESCE((SELECT string_agg(DISTINCT a."AuthorNameRaw", ' | ')
                      FROM "Authors" a WHERE a."PaperID" = %s
                      AND a."AuthorNameRaw" IS NOT NULL AND a."AuthorNameRaw" <> ''), '') AS authors_raw_text,
            COALESCE((SELECT string_agg(
                          DISTINCT COALESCE(u."ScholarDisplayName", '') || %s ||
                                   COALESCE(u."FirstName", '') || %s ||
                                   COALESCE(u."LastName", ''),
                          %s)
                      FROM "Authors" a2 JOIN "Users" u ON u."UserID" = a2."UserID"
                      WHERE a2."PaperID" = %s), '') AS linked_users_encoded
        ''',
        (existing_paper_id, FIELD_SEP, FIELD_SEP, RECORD_SEP, existing_paper_id),
    )
    authors_raw_text, linked_users_encoded = cur.fetchone()
    # 2026-12-08 hotfix: never feed a raw, un-filtered FirstName/LastName
    # concatenation into the author-overlap leg -- see
    # decode_linked_user_display_names()'s own docstring for why that was
    # inflating len(ours) with evidence that can never match.
    linked_names = decode_linked_user_display_names(linked_users_encoded)
    existing_authors_raw = (authors_raw_text or '') + ' | ' + ' | '.join(linked_names)

    fresh_payload = fresh_payload or {}
    fresh_title = fresh_payload.get("paper_title")
    fresh_year = fresh_payload.get("year")
    fresh_names = [a.get("name", "") for a in (fresh_payload.get("authors") or [])
                   if isinstance(a, dict)]

    if doi_identity_match(existing_title, existing_year, existing_authors_raw,
                           fresh_title, fresh_year, fresh_names):
        return None

    # Not a confirmed match -- break down WHICH leg(s) failed, purely for
    # the audit-trail reasons list below; the gate above already decided.
    year_conflict = (
        existing_year is None or fresh_year is None
        or abs(int(existing_year) - int(fresh_year)) > YEAR_DIFF_MAX
    )
    title_conflict = title_token_jaccard(existing_title, fresh_title) < TITLE_JACCARD_MIN
    author_conflict = not author_lists_overlap(existing_authors_raw, fresh_names)

    reasons = []
    if year_conflict:
        reasons.append("year_mismatch")
    if title_conflict:
        reasons.append("low_title_similarity")
    if author_conflict:
        reasons.append("no_author_overlap")

    cur.execute(
        # A paper locked only for link review (author_linking.py) loses that
        # mark: from here on the lock is this check's, and confirming the
        # author must not release it.
        'UPDATE "ResearchPaper" SET "VerificationSource" = %s, '
        '"VerificationDetails" = NULLIF("VerificationDetails" - \'link_review\'::text, \'{}\'::jsonb) '
        'WHERE "PaperID" = %s AND (COALESCE("VerificationSource", \'\') <> %s '
        'OR jsonb_exists("VerificationDetails", \'link_review\'))',
        ["manual-review", existing_paper_id, "manual-review"],
    )
    newly_flagged = cur.rowcount > 0

    return {
        "paperId": existing_paper_id,
        "reasons": reasons,
        "existingTitle": existing_title,
        "existingYear": existing_year,
        "freshTitle": fresh_title,
        "freshYear": fresh_year,
        "newlyFlagged": newly_flagged,
    }


def _author_is_claimable(cur, paper_id, author_id):
    """Read-only helper used only to validate a client-supplied
    claimedAuthorId at SUBMISSION-creation time (a soft, early check --
    the AUTHORITATIVE re-check happens again at approval time, atomically,
    via the UPDATE ... WHERE "UserID" IS NULL in approve_submission()'s
    CLAIM branch, since time passes between submission and approval and
    another researcher could claim the same row in the meantime)."""
    cur.execute(
        'SELECT 1 FROM "Authors" WHERE "AuthorLinkID" = %s AND "PaperID" = %s AND "UserID" IS NULL',
        (author_id, paper_id),
    )
    return cur.fetchone() is not None


def _researcher_already_linked_to_paper(cur, paper_id, researcher_id) -> bool:
    """Read-only. True if `researcher_id` already has an Authors row on
    `paper_id` -- via ANY AuthorLinkID, not just the one a CLAIM names.
    uq_authors_user_paper UNIQUE ("UserID","PaperID") guarantees at most
    one such row, so this is a plain existence check (Phase 3.3
    correction, real bug fix): without it, approving a CLAIM whose
    researcher is already linked to the SAME paper via a different
    Authors row would hit that unique index as an IntegrityError --
    surfaced as a bare 500, with the submission left stuck PENDING_REVIEW
    forever (approve_submission()'s transaction.atomic() rolls back the
    whole attempt, so nothing is corrupted, but the client gets no
    actionable error and the submission can never be retried into a
    different outcome). Checked at BOTH submission-creation time (an
    early, soft rejection) and again at approval time (the authoritative
    re-check -- the researcher could become linked, via some other path,
    in the time between submission and approval)."""
    cur.execute(
        'SELECT 1 FROM "Authors" WHERE "PaperID" = %s AND "UserID" = %s',
        (paper_id, researcher_id),
    )
    return cur.fetchone() is not None


def _normalize_orcid(value):
    """Strips a leading orcid.org URL (any of the 3 schemes/forms
    lookups/core.py's own _strip_orcid_url() strips -- kept as an
    independent, byte-for-byte-equivalent copy here rather than importing
    that module, same "protected file, read for pattern only" posture as
    dedup_papers.py's own reuse elsewhere in this file) and upper-cases
    the result so a trailing checksum 'x'/'X' compares equal regardless
    of how either side stored it. Returns None for a blank/None input."""
    if not value:
        return None
    v = str(value).strip()
    for prefix in ("https://orcid.org/", "http://orcid.org/", "orcid.org/"):
        if v.lower().startswith(prefix):
            v = v[len(prefix):]
            break
    v = v.strip().upper()
    return v or None


def compute_suggested_author_order(result_payload, user_orcid):
    """Phase 3.3 correction 2, NEW-path advisory only: if the metadata
    snapshot's own author list contains an author whose ORCID matches
    `user_orcid` (both normalized via _normalize_orcid() above), returns
    that author's 1-based AuthorOrder position for the metadata-job GET
    response to suggest as researcherAuthorOrder. Returns None if
    `user_orcid` is blank, `result_payload` has no authors, or none of
    them match -- a suggestion only, NEVER enforced or written anywhere;
    the researcher still freely picks (or overrides) the actual
    researcherAuthorOrder at submission time. Accepts result_payload as
    either a dict or a JSON string (the same str-from-a-raw-cursor
    possibility documented in create_submission_from_job() above)."""
    normalized_user_orcid = _normalize_orcid(user_orcid)
    if not normalized_user_orcid:
        return None
    payload = result_payload
    if isinstance(payload, str):
        payload = json.loads(payload)
    for order, author in enumerate((payload or {}).get("authors") or [], start=1):
        if not isinstance(author, dict):
            continue
        if _normalize_orcid(author.get("orcid")) == normalized_user_orcid:
            return order
    return None


def _researcher_display_name(cur, user_id):
    """Display name for a freshly-appended Authors.AuthorNameRaw (the "I'm
    not in the list" case for both NEW and CLAIM), via
    display_name.resolve_display_name() -- the SAME ScholarDisplayName ->
    ASCII FirstName+LastName chain accounts.User.get_full_name() uses,
    reimplemented over a plain cursor (this module deliberately stays
    plain-cursor/no-ORM throughout -- see module docstring), as opposed to
    this function's own former plain FirstName/LastName concatenation,
    which stored the Arabic short form those columns often hold verbatim
    into AuthorNameRaw. When neither yields a usable name, returns "" (NOT
    "Researcher #<UserID>" -- that reviewer-UI placeholder belongs in a
    display-only name, never written into a durable AuthorNameRaw column)
    -- AuthorNameRaw is NOT NULL but allows an empty string elsewhere in
    this project's Authors rows (e.g. manual_paper_service._link_author())."""
    cur.execute('SELECT "ScholarDisplayName", "FirstName", "LastName" FROM "Users" WHERE "UserID" = %s', (user_id,))
    row = cur.fetchone()
    if row is None:
        return ""
    scholar_display_name, first, last = row
    return resolve_display_name(scholar_display_name, first, last) or ""


def create_submission_from_job(cur, user, job_id, *, submission_type=SUBMISSION_TYPE_NEW,
                                researcher_author_order=None, claimed_author_id=None,
                                existing_paper_id=None):
    """Caller MUST already be inside transaction.atomic(). Returns
    (submission_id, status, reviewer_resolution) on success; raises
    SubmissionError(code) on any validation failure -- never creates a
    partial row.

    `submission_type` is the client's STATED intent (set from whatever a
    prior check_doi() call told them), never trusted blindly: this
    function always RE-DERIVES existence from find_existing_paper_by_doi_global()
    itself (Phase 3.3 correction: "recompute the global DOI lookup, don't
    trust the job payload") and raises if the client's intent no longer
    matches reality -- "paper_now_exists" if they said NEW but a paper now
    exists, "paper_not_found_for_claim" if they said CLAIM but none does,
    "existing_paper_mismatch" if they said CLAIM but named the wrong
    PaperID (stale preview -- someone else's paper may now occupy that
    DOI, or it may have been deleted/merged since).

    For CLAIM, `existing_paper_id` is NEVER itself the source of truth --
    it is only compared against the freshly-derived PaperID as a
    staleness check, same "accept client intent, never client identity"
    posture as resolve_reviewer()'s own docstring.

    Race-safety: find_active_submission_for_doi()/find_active_claim_for_paper()
    are re-checked here, immediately before the INSERT, inside the same
    transaction -- and backed by uq_paper_submission_active_doi/
    uq_paper_submission_active_claim as the final, authoritative guard
    against two concurrent requests (caught as django.db.IntegrityError,
    the same fix already applied to manual_paper_service.create_manual_paper()
    for the identical psycopg2-vs-Django exception-wrapping mismatch --
    never psycopg2.errors.UniqueViolation here either)."""
    if submission_type not in ALL_SUBMISSION_TYPES:
        raise SubmissionError("invalid_submission_type", f"unknown submissionType {submission_type!r}")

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

    # Phase 3.3: re-derive existence NOW, server-side, regardless of what
    # the client believes -- never the job's own stored payload (which has
    # no opinion on this at all) and never the client's claimed existing
    # PaperID taken on faith.
    actual_existing_paper_id = find_existing_paper_by_doi_global(cur, normalized_doi)

    if submission_type == SUBMISSION_TYPE_NEW:
        if actual_existing_paper_id is not None:
            raise SubmissionError("paper_now_exists",
                                   f"DOI {normalized_doi} now belongs to PaperID {actual_existing_paper_id}")
        if researcher_author_order is not None:
            authors = result_payload.get("authors") or []
            # Bug fix (2026-12-07): when the provider returned NO authors
            # at all, there is nothing to bound researcher_author_order
            # against -- `1 <= order <= 0` would reject every value,
            # permanently blocking the one case (manual author-position
            # entry in the frontend) this is actually for. The serializer
            # (CreateSubmissionSerializer.researcherAuthorOrder,
            # min_value=1) already guarantees a positive integer; only
            # the upper bound needs an authors list to check against.
            if authors and not (1 <= researcher_author_order <= len(authors)):
                raise SubmissionError("invalid_author_order",
                                       f"researcherAuthorOrder {researcher_author_order} out of range "
                                       f"for {len(authors)} author(s)")
        if find_active_submission_for_doi(cur, user.tenant_id, normalized_doi):
            raise SubmissionError("duplicate_active_submission")
    else:  # SUBMISSION_TYPE_CLAIM
        if actual_existing_paper_id is None:
            raise SubmissionError("paper_not_found_for_claim",
                                   f"no ResearchPaper exists for DOI {normalized_doi}")
        if existing_paper_id != actual_existing_paper_id:
            raise SubmissionError("existing_paper_mismatch",
                                   f"client named PaperID {existing_paper_id}, "
                                   f"server found {actual_existing_paper_id}")
        if _researcher_already_linked_to_paper(cur, actual_existing_paper_id, user.user_id):
            # Phase 3.3 correction, real bug fix: reject NOW, before a
            # second active claim can even be created for a researcher
            # who is already an author on this paper -- see
            # _researcher_already_linked_to_paper()'s own docstring.
            raise SubmissionError("already_linked")
        if claimed_author_id is not None and not _author_is_claimable(cur, actual_existing_paper_id, claimed_author_id):
            raise SubmissionError("invalid_claimed_author")
        if find_active_claim_for_paper(cur, user.tenant_id, actual_existing_paper_id, user.user_id):
            raise SubmissionError("duplicate_active_claim")

    resolution = resolve_reviewer(cur, user.tenant_id, user.user_id)
    status = STATUS_PENDING_REVIEW if resolution.reviewer_user_id else STATUS_REVIEWER_UNASSIGNED

    insert_existing_paper_id = actual_existing_paper_id if submission_type == SUBMISSION_TYPE_CLAIM else None
    insert_author_order = researcher_author_order if submission_type == SUBMISSION_TYPE_NEW else None
    insert_claimed_author_id = claimed_author_id if submission_type == SUBMISSION_TYPE_CLAIM else None

    try:
        cur.execute('SAVEPOINT sp_paper_submission')
        cur.execute(
            '''INSERT INTO "PaperSubmission" (
                "TenantID", "ResearcherUserID", "MetadataJobID", "Doi",
                "MetadataSnapshot", "Status", "ReviewerUserID", "ReviewerScope",
                "ReviewerDepartmentID", "SubmissionType", "ExistingPaperID",
                "ResearcherAuthorOrder", "ClaimedAuthorID"
            ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING "SubmissionID"''',
            (
                user.tenant_id, user.user_id, job.job_id, normalized_doi,
                json.dumps(result_payload), status,
                resolution.reviewer_user_id, resolution.scope, resolution.department_id,
                submission_type, insert_existing_paper_id, insert_author_order, insert_claimed_author_id,
            ),
        )
        submission_id = cur.fetchone()[0]
        cur.execute('RELEASE SAVEPOINT sp_paper_submission')
    except IntegrityError:
        cur.execute('ROLLBACK TO SAVEPOINT sp_paper_submission')
        if submission_type == SUBMISSION_TYPE_CLAIM:
            raise SubmissionError("duplicate_active_claim")
        raise SubmissionError("duplicate_active_submission")

    return submission_id, status, resolution


# ---------------------------------------------------------------------------
# B. List / inspect (scope enforced in the query itself, not post-filtered)
# ---------------------------------------------------------------------------

_SUBMISSION_COLS = [
    "SubmissionID", "TenantID", "ResearcherUserID", "MetadataJobID", "Doi",
    "MetadataSnapshot", "Status", "ReviewerUserID", "ReviewerScope",
    "ReviewerDepartmentID", "CreatedAt", "UpdatedAt", "DecidedAt", "CreatedPaperID",
    # Phase 3.3 -- appended at the END so the 0-based index 5 used by
    # _row_to_submission() below (MetadataSnapshot) never shifts.
    "SubmissionType", "ExistingPaperID", "ResearcherAuthorOrder", "ClaimedAuthorID",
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
    submission_type: str
    existing_paper_id: Optional[int]
    researcher_author_order: Optional[int]
    claimed_author_id: Optional[int]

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
            "submissionType": self.submission_type,
            "existingPaperId": self.existing_paper_id,
            "researcherAuthorOrder": self.researcher_author_order,
            "claimedAuthorId": self.claimed_author_id,
            # Phase 3.3 review fix: derived, not stored -- NULL in the
            # type's own selector field (ResearcherAuthorOrder for NEW,
            # ClaimedAuthorID for CLAIM) always means "I'm not in the
            # list" (see create_submission_from_job()'s own docstring),
            # exposed here as one unambiguous boolean instead of making
            # every caller re-derive it from submissionType + the right
            # one of two differently-named fields.
            "researcherNotInAuthorList": (
                self.researcher_author_order is None if self.submission_type == SUBMISSION_TYPE_NEW
                else self.claimed_author_id is None
            ),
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


def list_submissions_for_reviewer(cur, user, limit=50, offset=0, status=None):
    """Phase 3.3, Backend Slice 3: the reviewer-facing queue.

    A holder of approve_paper_submissions sees EVERY active submission
    in their own tenant (PENDING_REVIEW or REVIEWER_UNASSIGNED, oldest
    first -- a work queue, processed in arrival order) -- not just the
    ones they happen to be the server-resolved reviewer for, since the
    whole point of the permission is to act as a backstop/escalation
    path across the tenant, most critically for REVIEWER_UNASSIGNED rows
    that have no resolved reviewer at all. A single, un-UNIONed SELECT
    scoped by TenantID alone (never also filtered by ReviewerUserID) is
    what makes "no duplicates" automatic here -- a holder who ALSO
    happens to be the resolved reviewer for some rows still sees each
    submission exactly once, because this is one scan of the table, not
    "all active" unioned with "my own resolved rows".

    A non-holder sees exactly the pre-Slice-3 "resolved-reviewer" list
    (every submission where they are the server-resolved ReviewerUserID,
    any status, newest first) -- UNCHANGED.

    `status` (optional, pure addition): a list of PaperSubmission.Status
    values to filter by INSTEAD of the active-only default above --
    e.g. ["APPROVED", "REJECTED"] for decided history. Applies on top of
    the same role-based visibility rule (tenant-wide for a holder, own-
    resolved-only for a non-holder); ordered newest-first, since a
    history view is naturally read most-recent-first, unlike the active
    queue above. Raises SubmissionError("invalid_status") for any value
    outside ALL_STATUSES -- never silently ignored."""
    tenant_id = user.tenant_id
    is_permission_holder = user.has_litrix_perm('approve_paper_submissions')

    if status:
        status_list = list(status) if isinstance(status, (list, tuple, set)) else [status]
        invalid = [s for s in status_list if s not in ALL_STATUSES]
        if invalid:
            raise SubmissionError("invalid_status", f"unknown status value(s): {invalid}")
        if is_permission_holder:
            where_sql = '"TenantID" = %s AND "Status" = ANY(%s)'
            params = (tenant_id, status_list)
        else:
            where_sql = '"TenantID" = %s AND "ReviewerUserID" = %s AND "Status" = ANY(%s)'
            params = (tenant_id, user.user_id, status_list)
        order_sql = 'ORDER BY "CreatedAt" DESC'
    elif is_permission_holder:
        where_sql = '"TenantID" = %s AND "Status" = ANY(%s)'
        params = (tenant_id, [STATUS_PENDING_REVIEW, STATUS_REVIEWER_UNASSIGNED])
        order_sql = 'ORDER BY "CreatedAt" ASC'  # oldest first -- a work queue
    else:
        where_sql = '"TenantID" = %s AND "ReviewerUserID" = %s'
        params = (tenant_id, user.user_id)
        order_sql = 'ORDER BY "CreatedAt" DESC'  # unchanged pre-Slice-3 order

    cur.execute(
        f'SELECT {_SUBMISSION_COLS_SQL} FROM "PaperSubmission" '
        f'WHERE {where_sql} {order_sql} LIMIT %s OFFSET %s',
        params + (limit, offset),
    )
    return [_row_to_submission(r) for r in cur.fetchall()]


def get_submission_for_user(cur, user, submission_id):
    """Tenant-scoped, and scoped to users who are either the submitting
    researcher, the server-resolved reviewer, OR (Phase 3.3) a holder of
    approve_paper_submissions anywhere in their own tenant -- enforced in
    this WHERE clause, not by fetching the row and checking afterward
    (brief Section 6.B). Without the permission-holder branch, a holder
    who can see a submission in their own list_submissions_for_reviewer()
    queue (ANY active submission in the tenant) could get a 404 opening
    its own detail -- a real, now-closed gap this phase's own reviewer-
    queue feature would otherwise have introduced.

    Returns None for "doesn't exist", "wrong tenant", and "exists but
    you have no legitimate reason to see it" alike -- deliberately
    indistinguishable, same convention as every other tenant-scoped
    lookup in this project."""
    if user.has_litrix_perm('approve_paper_submissions'):
        cur.execute(
            f'SELECT {_SUBMISSION_COLS_SQL} FROM "PaperSubmission" '
            'WHERE "SubmissionID" = %s AND "TenantID" = %s',
            (submission_id, user.tenant_id),
        )
    else:
        cur.execute(
            f'SELECT {_SUBMISSION_COLS_SQL} FROM "PaperSubmission" '
            'WHERE "SubmissionID" = %s AND "TenantID" = %s '
            'AND ("ResearcherUserID" = %s OR "ReviewerUserID" = %s)',
            (submission_id, user.tenant_id, user.user_id, user.user_id),
        )
    return _row_to_submission(cur.fetchone())


def get_decision_info(cur, submission_id):
    """Phase 3.3, Backend Slice 3: the latest PaperSubmissionReview row
    for `submission_id`, as {"decision", "reason", "decidedAt",
    "decisionCapacity"}, or None if no decision has been recorded yet
    (PENDING_REVIEW/REVIEWER_UNASSIGNED). ORDER BY DecidedAt DESC LIMIT 1
    rather than assuming exactly one row -- the table is documented as
    append-only specifically so a future reassignment/correction-request
    phase can add further rows without a schema change (see its own
    migration comment); today's state machine still only ever produces
    one terminal decision per submission, but this reads defensively
    either way.

    Deliberately NEVER includes ReviewerUserID -- see
    paper_submission_views.get_submission()'s own handling of "do not
    expose the reviewer's identity to the researcher beyond 'reviewed'"."""
    cur.execute(
        'SELECT "Decision", "Reason", "DecidedAt", "DecisionCapacity" '
        'FROM "PaperSubmissionReview" WHERE "SubmissionID" = %s '
        'ORDER BY "DecidedAt" DESC LIMIT 1',
        (submission_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    decision, reason, decided_at, decision_capacity = row
    return {
        "decision": decision,
        "reason": reason,
        "decidedAt": decided_at.isoformat() if decided_at else None,
        "decisionCapacity": decision_capacity,
    }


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
        '"MetadataSnapshot", "Status", "ReviewerUserID", "ReviewerScope", '
        '"SubmissionType", "ExistingPaperID", "ResearcherAuthorOrder", "ClaimedAuthorID" '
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


def _apply_researcher_author_position(cur, paper_id, researcher_id, researcher_author_order):
    """NEW-path author self-identification (Phase 3.3, correction 2): if
    `researcher_author_order` is given, UPDATE the Authors row freshly
    inserted by _create_paper_from_snapshot() at that AuthorOrder; if None
    ("I'm not in the list"), APPEND a new Authors row for the researcher
    instead. Either way MappingConfidence becomes 1.0, matching
    manual_paper_service._link_author()'s own convention for a row with a
    real UserID, and Is_Verified becomes TRUE (Phase 3.3 review fix): the
    reviewer's approval of this exact submission IS the verification."""
    if researcher_author_order is not None:
        cur.execute(
            'UPDATE "Authors" SET "UserID" = %s, "MappingCriteria" = \'doi_submission_self_identified\', '
            '"MappingConfidence" = 1.0, "Is_Verified" = TRUE '
            'WHERE "PaperID" = %s AND "AuthorOrder" = %s',
            (researcher_id, paper_id, researcher_author_order),
        )
        if cur.rowcount == 1:
            return
        if cur.rowcount == 0:
            # Bug fix (2026-12-07): if the provider returned NO authors at
            # submission time, _create_paper_from_snapshot() above inserted
            # ZERO Authors rows for this paper -- there's nothing for the
            # UPDATE to match, even though create_submission_from_job()
            # correctly allowed this researcher_author_order through (it's
            # a manually-typed position, not one validated against a
            # provider author list -- see that function's own NEW-branch
            # comment). INSERT the researcher's row fresh instead of
            # raising, but only in this specific, confirmed case -- any
            # other rowcount==0 (there WERE other Authors rows, just not at
            # this AuthorOrder) still falls through to the raise below,
            # since that really would be an unreachable validation gap.
            cur.execute('SELECT COUNT(*) FROM "Authors" WHERE "PaperID" = %s', (paper_id,))
            if cur.fetchone()[0] == 0:
                name = _researcher_display_name(cur, researcher_id)
                cur.execute(
                    '''INSERT INTO "Authors" (
                        "UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
                        "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified"
                    ) VALUES (%s, %s, %s, FALSE, 1.0, 'doi_submission_self_identified', %s, TRUE)''',
                    (researcher_id, paper_id, researcher_author_order, name),
                )
                return
        # Should be unreachable -- create_submission_from_job() already
        # validated researcher_author_order against the snapshot's own
        # author count at submission time, and _create_paper_from_snapshot()
        # just inserted exactly that many rows -- checked anyway, same
        # defensive posture as the rest of this module.
        raise SubmissionError("invalid_author_order",
                               f"no Authors row at AuthorOrder {researcher_author_order} for PaperID {paper_id}")

    name = _researcher_display_name(cur, researcher_id)
    cur.execute(
        '''INSERT INTO "Authors" (
            "UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
            "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified"
        )
        SELECT %s, %s, COALESCE(MAX("AuthorOrder"), 0) + 1, FALSE, 1.0, 'doi_submission_self_added', %s, TRUE
        FROM "Authors" WHERE "PaperID" = %s
        ON CONFLICT ("UserID", "PaperID") DO NOTHING''',
        (researcher_id, paper_id, name, paper_id),
    )


def _approve_claim(cur, researcher_id, existing_paper_id, claimed_author_id):
    """CLAIM-path approval: NEVER creates a ResearchPaper. Either links the
    researcher into an EXISTING Authors row (`claimed_author_id` given --
    the UPDATE's "UserID" IS NULL clause IS the authoritative, race-safe
    re-validation, since time has passed since submission and another
    researcher could have claimed the same row meanwhile), or appends a
    brand-new row ("I'm not in the list", `claimed_author_id` is None) --
    same shape as _apply_researcher_author_position()'s own "not in the
    list" branch above, but targeting the EXISTING paper rather than one
    just created. Both branches set Is_Verified = TRUE (Phase 3.3 review
    fix) -- the reviewer's approval of this exact submission IS the
    verification. The caller (approve_submission()) has ALREADY re-checked
    _researcher_already_linked_to_paper() immediately before calling this
    function, so the claimed_author_id UPDATE's "UserID" IS NULL clause
    here is purely the race-safe re-validation of THAT row's own
    claimability, not a second already-linked guard."""
    if claimed_author_id is not None:
        author_linking.keep_unlink_record(cur, claimed_author_id)
        cur.execute(
            'UPDATE "Authors" SET "UserID" = %s, "MappingCriteria" = \'doi_submission_claim\', '
            '"MappingConfidence" = 1.0, "Is_Verified" = TRUE '
            'WHERE "AuthorLinkID" = %s AND "PaperID" = %s AND "UserID" IS NULL',
            (researcher_id, claimed_author_id, existing_paper_id),
        )
        if cur.rowcount != 1:
            raise SubmissionError("author_already_claimed",
                                   f"AuthorID {claimed_author_id} on PaperID {existing_paper_id} "
                                   f"is no longer claimable")
        return

    name = _researcher_display_name(cur, researcher_id)
    cur.execute(
        '''INSERT INTO "Authors" (
            "UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
            "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified"
        )
        SELECT %s, %s, COALESCE(MAX("AuthorOrder"), 0) + 1, FALSE, 1.0, 'doi_submission_self_added', %s, TRUE
        FROM "Authors" WHERE "PaperID" = %s
        ON CONFLICT ("UserID", "PaperID") DO NOTHING''',
        (researcher_id, existing_paper_id, name, existing_paper_id),
    )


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
     reviewer_id, reviewer_scope, submission_type, existing_paper_id,
     researcher_author_order, claimed_author_id) = row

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

    if submission_type == SUBMISSION_TYPE_CLAIM:
        # Phase 3.3: CLAIM never creates a ResearchPaper -- it only links
        # the researcher into the ALREADY-existing paper's Authors. No
        # re-verification-against-the-snapshot is needed here the way NEW
        # needs one below: existing_paper_id is read fresh from the LOCKED
        # PaperSubmission row (not from client input, not from a stale
        # snapshot), and _approve_claim()'s own UPDATE re-validates
        # claimability atomically at the exact moment of approval.
        #
        # Review fix (real bug): re-check already-linked HERE too, before
        # any write -- the researcher could have become linked to this
        # SAME paper via a different Authors row (a different submission,
        # or manual entry) in the time between submission and approval.
        # Without this, _approve_claim()'s own UPDATE/INSERT would hit
        # uq_authors_user_paper and raise a raw IntegrityError (-> bare
        # 500, submission stuck PENDING_REVIEW forever) instead of this
        # clean, specific, retryable-by-the-client code. Checked BEFORE
        # the "UPDATE PaperSubmission SET Status" below too, so a raise
        # here leaves genuinely zero writes for transaction.atomic() to
        # roll back.
        if _researcher_already_linked_to_paper(cur, existing_paper_id, researcher_id):
            raise SubmissionError("already_linked")
        paper_id = existing_paper_id
        journal_id = None
        _approve_claim(cur, researcher_id, existing_paper_id, claimed_author_id)
    else:
        # Phase 3.3 correction 5: re-verify global DOI existence AGAIN,
        # here, at approval time -- not just at submission-creation time.
        # Between submission and approval, someone else could have
        # created (or claimed-and-approved) a ResearchPaper for this same
        # DOI; _create_paper_from_snapshot()'s own IntegrityError catch
        # would otherwise surface this as a generic "doi_conflict" 409,
        # which doesn't tell the researcher what to do next. Caught here
        # first, it returns a specific code so the client knows to offer
        # "resubmit as a claim" instead of just "try again."
        now_existing_paper_id = find_existing_paper_by_doi_global(cur, doi)
        if now_existing_paper_id is not None:
            raise SubmissionError("paper_now_exists",
                                   f"DOI {doi} now belongs to PaperID {now_existing_paper_id}")
        paper_id, journal_id = _create_paper_from_snapshot(cur, tenant_id, doi, snapshot)
        _apply_researcher_author_position(cur, paper_id, researcher_id, researcher_author_order)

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

    source_record_id = f"doi:{doi}"
    import_run_id = import_provenance.find_doi_submission_import_run(cur, submission_id)
    pending = import_provenance.find_pending_approval_record(cur, import_run_id) if import_run_id else None

    if submission_type == SUBMISSION_TYPE_CLAIM:
        # Phase 3.3: a CLAIM changes no ResearchPaper field -- only an
        # Authors linkage -- so its PaperImportRecord resolves to SKIPPED
        # with NO PaperFieldProvenance rows at all (never
        # write_doi_submission_provenance(), which would have nothing
        # non-empty to write anyway).
        if pending is not None:
            record_id, _pir_tenant_id, _pir_researcher_id = pending
            import_provenance.mark_pending_approval_claimed(cur, record_id, paper_id)
            import_provenance.recompute_import_run_counts(cur, import_run_id)
        else:
            import_provenance.create_legacy_import_run_and_record(
                cur, tenant_id, researcher_id, paper_id, submission_id, source_record_id,
                operation_type='SKIPPED')
        return paper_id

    # Phase 3.2, Slice 4 (NEW path, unchanged): resolve the ImportRun/
    # PaperImportRecord created at submission time (NEVER by DOI -- see
    # find_doi_submission_import_run()), transition it to CREATED/RESOLVED
    # in this SAME atomic block, and attribute each applied field to its
    # real provider from the frozen snapshot's own field_sources. A
    # submission that predates this wiring (no ImportRun found, or one
    # found with no PENDING_APPROVAL record on it) gets a retroactive
    # "legacy" ImportRun + record instead, written in this same
    # transaction.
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
     reviewer_id, reviewer_scope, submission_type, existing_paper_id,
     researcher_author_order, claimed_author_id) = row
    # submission_type/existing_paper_id/researcher_author_order/claimed_author_id
    # are unused here -- a rejection never touches ResearchPaper/Authors
    # regardless of SubmissionType -- unpacked only because
    # _lock_submission_for_tenant()'s SELECT shape is shared with
    # approve_submission() above.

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
