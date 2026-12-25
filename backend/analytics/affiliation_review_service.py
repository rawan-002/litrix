"""
Phase 3.5, Slice 1 -- Affiliation Attestation & Reviewer Queue: service
layer for the REVIEWER_DIRECT entry point only (a `review_affiliation`
holder decides a single AffiliationVerified IS NULL ResearchPaper TRUE or
FALSE, with a mandatory reason). RESEARCHER_ATTESTATION (the researcher-
facing "is this my paper / is it Al-Baha's" flow) is Slice 2+ -- nothing
in this file creates or reads that entry point.

Pattern mirrors paper_submission_service.py exactly: a raw `cur` (a
django.db.connection cursor) is passed in by the caller, which wraps every
write in its own `transaction.atomic()`; a single AffiliationReviewError
exception type (code + message) instead of a raw ValueError/IntegrityError
leaking to the view layer; a pessimistic FOR UPDATE row lock instead of a
version column for concurrency (same shape as
paper_submission_service._lock_submission_for_tenant()).

TENANT SCOPING WARNING: every query here against ResearchPaper is scoped
via Authors.UserID -> Users.TenantID, NEVER via ResearchPaper.TenantID.
See docs/phase3_known_issues.md (b): ResearchPaper is a globally-shared
table (no per-tenant unique indexes), and its own TenantID column records
only the FIRST tenant that ever imported the paper -- filtering on it
directly would silently miss every paper a tenant's own researchers are
credited on that some other tenant happened to import first. This is a
real, previously-documented footgun in this codebase, not a style choice.
"""
import json
import re

from django.utils import timezone

from doi_pipeline.normalize import normalize_doi
from wos_export import record_url

from .paper_enrichment import fetch_paper_enrichment


class AffiliationReviewError(Exception):
    def __init__(self, code, message=None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


# ---------------------------------------------------------------------------
# Reviewer queue -- lists ResearchPaper rows directly (NOT AffiliationAttestation
# rows: a REVIEWER_DIRECT decision never leaves a PENDING row behind, so
# there is nothing attestation-shaped to list yet in Slice 1).
# ---------------------------------------------------------------------------

MAX_SEARCH_LENGTH = 200
_DOI_PREFIX_RE = re.compile(r'(?:https?://)?(?:dx\.|www\.)?doi\.org/|\bdoi:\s*', re.IGNORECASE)


def _build_search_where(tenant_id, q):
    """(SQL, params) for the search box, or None when `q` is empty. Every word must
    be found in the title, the DOI, a printed author name, or the Arabic or English
    name of a linked member of this tenant; different words may be found in
    different places. A number also finds the paper with that ID."""
    q = (q or '').replace('\x00', '').strip()[:MAX_SEARCH_LENGTH].strip()
    if not q:
        return None
    clauses, params = [], []
    for word in (_DOI_PREFIX_RE.sub('', q) or q).split():
        # "Alghamdi, Saeed" and a DOI copied with the full stop after it.
        word = normalize_doi(word) or word.strip(',;') or word
        pattern = '%' + re.sub(r'([\\%_])', r'\\\1', word) + '%'
        clauses.append('''(rp."Title" ILIKE %s OR rp."DOI" ILIKE %s OR EXISTS (
            SELECT 1 FROM "Authors" sa
            LEFT JOIN "Users" su ON su."UserID" = sa."UserID" AND su."TenantID" = %s
            WHERE sa."PaperID" = rp."PaperID"
              AND CONCAT_WS(' ', sa."AuthorNameRaw", su."FullName_Ar", su."ScholarDisplayName",
                            su."FirstName", su."MiddleName", su."LastName") ILIKE %s
        ))''')
        params += [pattern, pattern, tenant_id, pattern]
    sql = ' AND '.join(clauses)
    if q.isdecimal():
        sql = f'({sql} OR rp."PaperID" = %s)'
        params.append(int(q))
    return sql, params


def _build_null_affiliation_where(tenant_id, year_min, department_id, has_doi, source, q=None):
    """Shared WHERE-clause + params for both the list and count queries
    below, so the two can never silently drift apart. Every ResearchPaper
    row is matched via EXISTS (never a JOIN) specifically so no DISTINCT is
    needed anywhere -- a paper with several co-authors in the same tenant,
    or in the queried department, is still counted/returned exactly once."""
    where = ['rp."AffiliationVerified" IS NULL', 'rp."ExcludedReason" IS NULL']
    params = []

    # Tenant scoping -- see this module's own docstring warning above.
    where.append('''EXISTS (
        SELECT 1 FROM "Authors" a
        JOIN "Users" u ON u."UserID" = a."UserID"
        WHERE a."PaperID" = rp."PaperID" AND u."TenantID" = %s
    )''')
    params.append(tenant_id)

    if year_min is not None:
        where.append('rp."PubYear" >= %s')
        params.append(year_min)

    if has_doi is True:
        where.append('rp."DOI" IS NOT NULL')
    elif has_doi is False:
        where.append('rp."DOI" IS NULL')

    if source is not None:
        where.append('rp."VerificationSource" = %s')
        params.append(source)

    if department_id is not None:
        where.append('''EXISTS (
            SELECT 1 FROM "Authors" a2
            JOIN "Works_In" wi ON wi."UserID" = a2."UserID" AND wi."IsCurrentPosition" = TRUE
            WHERE a2."PaperID" = rp."PaperID" AND wi."DepartmentID" = %s
        )''')
        params.append(department_id)

    search = _build_search_where(tenant_id, q)
    if search:
        where.append(search[0])
        params += search[1]

    return ' AND '.join(where), params


def _identity_check_for_display(check, own_members):
    """Why the verifier's author identity check sent this paper to review,
    or None when it did not. Members of another tenant are left out."""
    if not check or check.get("status") not in ("other_unit", "not_albaha", "no_match"):
        return None
    members = [
        {"status": m["status"], "message": m["message"], "affiliation": m.get("affiliation"),
         "middleInitialConflict": bool(m.get("middle_initial_conflict"))}
        for m in check.get("members") or [] if m["user_id"] in own_members
    ]
    if not members:
        return None
    return {"status": check["status"], "possibleShift": bool(check.get("possible_shift")), "members": members}


def fetch_wos_evidence(cur, tenant_id, paper_ids):
    """{PaperID: evidence} from the papers' Web of Science records: how each
    linked member's name and address are printed. Evidence for a person to read;
    it decides nothing. Callers must have checked `review_affiliation`: printed
    addresses never leave through any other endpoint. Members no longer linked to
    the paper, or of another tenant, are left out."""
    cur.execute('''
        SELECT w."PaperID", w."WosID", w."DocumentType", w."ExportDate", w."MemberAddresses",
               (SELECT json_object_agg(u."UserID", COALESCE(NULLIF(u."ScholarDisplayName", ''),
                           NULLIF(TRIM(CONCAT_WS(' ', u."FirstName", u."LastName")), ''), u."FullName_Ar"))
                  FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
                 WHERE a."PaperID" = w."PaperID" AND u."TenantID" = w."TenantID") AS linked
          FROM "PaperWosRecord" w
         WHERE w."TenantID" = %s AND w."PaperID" = ANY(%s)
    ''', [tenant_id, list(paper_ids)])
    evidence = {}
    for pid, wos_id, document_type, export_date, members, linked in cur.fetchall():
        members, linked = (json.loads(v) if isinstance(v, str) else v for v in (members, linked))
        evidence[pid] = {
            "wosId": wos_id, "url": record_url(wos_id), "documentType": document_type,
            "exportDate": export_date.isoformat() if export_date else None,
            "members": [
                {"userId": m["user_id"], "member": linked[str(m["user_id"])],
                 "printedName": m["printed_name"], "addresses": m["addresses"]}
                for m in members if str(m["user_id"]) in (linked or {})
            ],
        }
    return evidence


def get_wos_evidence(cur, user, paper_id):
    """One paper's evidence, or None when it has no Web of Science record. Same
    permission and tenant rules as the queue."""
    if not user.has_litrix_perm('review_affiliation'):
        raise AffiliationReviewError("permission_denied")
    return fetch_wos_evidence(cur, user.tenant_id, [paper_id]).get(paper_id)


def list_null_affiliation_papers(cur, user, year_min=2024, department_id=None,
                                  has_doi=None, source=None, limit=50, offset=0, q=None):
    """Tenant-scoped (via Authors -> Users.TenantID, see module docstring),
    default `year_min=2024` per the Phase 3.5 brief's stated priority --
    pass `year_min=None` to see every year including PubYear IS NULL rows
    (which `>= 2024` would otherwise silently exclude, matching how the
    brief's own "no year: 42/19" bucket is disjoint from "2024+: 63/23").
    Does NOT require the `review_affiliation` permission by itself (the
    view layer gates the endpoint; this function only builds the query) --
    callers should still only expose this behind that permission."""
    if not user.has_litrix_perm('review_affiliation'):
        raise AffiliationReviewError("permission_denied")

    where_sql, params = _build_null_affiliation_where(
        user.tenant_id, year_min, department_id, has_doi, source, q)

    cur.execute(
        f'''SELECT rp."PaperID", rp."Title", rp."PubYear", rp."DOI", rp."VerificationSource",
                   (SELECT array_agg(a."AuthorNameRaw" ORDER BY a."AuthorOrder")
                      FROM "Authors" a WHERE a."PaperID" = rp."PaperID") AS authors,
                   rp."VerificationDetails"->'identity_check' AS identity_check
              FROM "ResearchPaper" rp
             WHERE {where_sql}
             ORDER BY rp."PubYear" DESC NULLS LAST, rp."PaperID" ASC
             LIMIT %s OFFSET %s''',
        params + [limit, offset],
    )
    rows = cur.fetchall()

    cur.execute(f'SELECT COUNT(*) FROM "ResearchPaper" rp WHERE {where_sql}', params)
    total = cur.fetchone()[0]

    checks = {r[0]: json.loads(r[6]) if isinstance(r[6], str) else r[6] for r in rows if r[6]}
    member_ids = [m["user_id"] for c in checks.values() for m in c.get("members") or []]
    cur.execute('SELECT "UserID" FROM "Users" WHERE "TenantID" = %s AND "UserID" = ANY(%s)',
                [user.tenant_id, member_ids])
    own_members = {r[0] for r in cur.fetchall()}
    wos_evidence = fetch_wos_evidence(cur, user.tenant_id, [r[0] for r in rows])
    enrichment = fetch_paper_enrichment(cur, user.tenant_id, [r[0] for r in rows])

    papers = [
        {
            "paperId": r[0], "title": r[1], "pubYear": r[2], "doi": r[3],
            "verificationSource": r[4], "authors": list(r[5]) if r[5] else [],
            "identityCheck": _identity_check_for_display(checks.get(r[0]), own_members),
            "pubDateDisplay": enrichment[r[0]]["pub_date_display"],
            "wosEvidence": wos_evidence.get(r[0]),
        }
        for r in rows
    ]
    return papers, total


# ---------------------------------------------------------------------------
# REVIEWER_DIRECT decision
# ---------------------------------------------------------------------------

def decide_reviewer_direct(cur, user, paper_id, decision_value, reason):
    """REVIEWER_DIRECT: a `review_affiliation` holder decides a single
    AffiliationVerified IS NULL paper TRUE or FALSE, with a mandatory
    reason. Creates and decides one AffiliationAttestation row atomically
    (Status goes straight to 'APPROVED' -- there is no PENDING state for
    this entry point: it is the decision's own audit record, not a queue
    item), writes the decision onto ResearchPaper itself with
    VerificationSource='manual-review' (protects the row from
    affiliation_verifier.py's automated re-verify, same convention as
    Phase 3.4 Slice 1b), and supersedes any other still-PENDING ALBAHA/
    NOT_ALBAHA attestation for the same paper (Slice 2+ -- a genuine part
    of this function's contract, just a no-op today since no
    RESEARCHER_ATTESTATION rows exist in the schema's current usage).

    AuditLog is written by the CALLER (the view), after this function
    returns and the transaction commits -- never from inside here, same
    division of labor as paper_submission_views.approve_submission().

    Returns {"attestationId", "paperId", "decisionValue",
    "supersededAttestationIds", "supersededResearcherUserIds"} -- the view
    uses the superseded lists to schedule a notification per superseded
    researcher."""
    if not isinstance(decision_value, bool):
        raise AffiliationReviewError("invalid_decision_value", "decision must be true or false")
    if not reason or not reason.strip():
        raise AffiliationReviewError("reason_required", "a reason is required for every decision")
    reason = reason.strip()

    # Conflict of interest -- checked FIRST and unconditionally, before the
    # permission check, exactly like paper_submission_service.py's
    # self-approval block (approve_submission()/reject_submission()): the
    # review_affiliation permission never overrides this. REVIEWER_DIRECT
    # has no ResearcherUserID of its own to compare against (it is a
    # paper-level decision, not tied to one author's claim) -- the
    # equivalent check here is "is the deciding user themselves linked as
    # an author of this exact paper," regardless of tenant (an author link
    # is an author link; this check is not tenant-scoped on purpose).
    cur.execute('SELECT 1 FROM "Authors" WHERE "PaperID" = %s AND "UserID" = %s',
                (paper_id, user.user_id))
    if cur.fetchone() is not None:
        raise AffiliationReviewError(
            "conflict_of_interest",
            "you are linked as an author of this paper and may not decide its affiliation")

    if not user.has_litrix_perm('review_affiliation'):
        raise AffiliationReviewError("permission_denied")

    # Tenant check -- the SAME EXISTS rule _build_null_affiliation_where()
    # uses for the queue listing (Authors -> Users.TenantID; see this
    # module's own docstring on why ResearchPaper.TenantID is NOT the
    # right column). Checked AFTER the permission check but BEFORE the
    # FOR UPDATE lock below, which has no tenant filter of its own (it
    # only locates the row by PaperID) -- without this check, a
    # review_affiliation holder in ANY tenant could decide a paper that
    # happens to have no author in their own tenant at all. Raises the
    # SAME "not_found" code as a genuinely nonexistent PaperID -- a holder
    # in another tenant must never be able to distinguish "doesn't exist"
    # from "exists, but not in my tenant."
    cur.execute(
        '''SELECT EXISTS (
               SELECT 1 FROM "Authors" a
               JOIN "Users" u ON u."UserID" = a."UserID"
               WHERE a."PaperID" = %s AND u."TenantID" = %s
           )''',
        (paper_id, user.tenant_id),
    )
    if not cur.fetchone()[0]:
        raise AffiliationReviewError("not_found")

    # Row lock on ResearchPaper itself -- there is no AffiliationAttestation
    # row to lock yet for REVIEWER_DIRECT (one is created in this same
    # call), so the paper row is the thing two concurrent reviewers could
    # race on. Mirrors _lock_submission_for_tenant()'s FOR UPDATE shape.
    cur.execute(
        'SELECT "AffiliationVerified", "VerificationSource" '
        'FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE',
        (paper_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise AffiliationReviewError("not_found")
    prev_verified, prev_source = row
    if prev_verified is not None:
        raise AffiliationReviewError(
            "illegal_transition",
            f"PaperID {paper_id} already has AffiliationVerified={prev_verified}, not NULL")

    decided_at = timezone.now()

    cur.execute(
        '''INSERT INTO "AffiliationAttestation" (
               "TenantID", "PaperID", "ResearcherUserID", "EntryPoint",
               "AttestationChoice", "Status", "DecisionValue",
               "CreatedByUserID", "CreatedAt",
               "DecidedByUserID", "DecidedAt", "DecisionReason",
               "PreviousVerified", "PreviousSource"
           ) VALUES (
               %s, %s, NULL, 'REVIEWER_DIRECT',
               NULL, 'APPROVED', %s,
               %s, %s,
               %s, %s, %s,
               %s, %s
           ) RETURNING "AttestationID"''',
        (user.tenant_id, paper_id, decision_value,
         user.user_id, decided_at,
         user.user_id, decided_at, reason,
         prev_verified, prev_source),
    )
    attestation_id = cur.fetchone()[0]

    details_patch = json.dumps({
        "manual_decision": {
            "decided_by": user.user_id,
            "decided_at": decided_at.isoformat(),
            "reason": reason,
            "via": "reviewer",
            "attestation_id": attestation_id,
            "previous": {"verified": prev_verified, "source": prev_source},
        }
    })

    cur.execute(
        '''UPDATE "ResearchPaper" SET
               "AffiliationVerified" = %s,
               "VerificationSource" = 'manual-review',
               "VerifiedAt" = %s,
               "VerificationDetails" = COALESCE("VerificationDetails", '{}'::jsonb) || %s::jsonb
           WHERE "PaperID" = %s''',
        (decision_value, decided_at, details_patch, paper_id),
    )

    # SUPERSEDED fan-out (Slice 2+ -- see module/migration docstrings).
    # NOT_MY_PAPER attestations are per-researcher and are deliberately
    # excluded from this UPDATE (the AttestationChoice IN (...) clause).
    cur.execute(
        '''UPDATE "AffiliationAttestation"
               SET "Status" = 'SUPERSEDED'
             WHERE "PaperID" = %s AND "Status" = 'PENDING'
               AND "AttestationChoice" IN ('ALBAHA', 'NOT_ALBAHA')
           RETURNING "AttestationID", "ResearcherUserID"''',
        (paper_id,),
    )
    superseded = cur.fetchall()

    return {
        "attestationId": attestation_id,
        "paperId": paper_id,
        "decisionValue": decision_value,
        "supersededAttestationIds": [r[0] for r in superseded],
        "supersededResearcherUserIds": [r[1] for r in superseded],
    }
