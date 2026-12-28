"""
Tenant-scoped service layer for manual paper entry. Mirrors
duplicate_merge_service.py's shape exactly: every function takes the
ALREADY-AUTHENTICATED tenant_id as an explicit argument from the caller
(the view, which reads it from request.user.tenant_id -- never from
request data), and reuses the protected dedup_papers.py functions
(norm_title, block_key, load_papers_for_tenant) rather than
re-implementing title normalization or fuzzy matching.

This is the FIRST Django-facing write path for "ResearchPaper"/"Authors"
in this codebase (CLAUDE.md's "two write paths" doctrine -- until now,
only standalone psycopg2 scripts under backend/scrapers/, backend/tools/
wrote these tables; Django's own models are managed=False and, before
this feature, read-only in every view). Matching the just-committed
duplicate-merge feature's own precedent for "a new Django view that must
safely write into the psycopg2-owned domain schema", every write here
goes through a raw django.db.connection cursor with parameterized SQL
inside transaction.atomic() -- never the Django ORM's own .save()/
.create(), even though ResearchPaper/Authors are technically ORM-mapped.
"""
import json
import sys
from difflib import SequenceMatcher
from pathlib import Path

from django.db import IntegrityError

from . import import_provenance

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dedup_papers as dp  # noqa: E402

from doi_pipeline.normalize import normalize_doi  # noqa: E402

# Same default list_candidate_groups() uses for the exact same kind of
# title-similarity decision elsewhere in this codebase -- not a new,
# arbitrary number invented for this feature.
TITLE_SIMILARITY_THRESHOLD = 0.90

# Candidates are capped so a pathological title (one that blocks against
# a huge existing bucket) can't turn a single "check before you type the
# rest of the form" call into an unbounded-size response.
MAX_TITLE_CANDIDATES = 10


class DuplicateDoiConflict(Exception):
    """Raised when a normalized DOI already belongs to another paper in
    this tenant. Carries the existing paper's identity so the caller can
    build a 409 response without a second query."""
    def __init__(self, existing_paper):
        self.existing_paper = existing_paper
        super().__init__(f"DOI already used by PaperID {existing_paper.get('paper_id')}")


class TitleDuplicatesFound(Exception):
    """Raised by create_manual_paper() when fresh title-based candidates
    exist and the caller did not explicitly confirm they want to proceed
    anyway. Carries the candidates so the view can return them in the
    409 response without a second query."""
    def __init__(self, candidates):
        self.candidates = candidates
        super().__init__(f"{len(candidates)} title-based duplicate candidate(s) found")


def find_doi_exact_match(cur, tenant_id, doi):
    """Read-only. Returns a small dict describing the existing paper if
    `doi` (once normalized the same way the DB's own uq_paper_doi_normalized
    index does -- lower(trim(DOI))) already exists for this tenant, else
    None. Reuses doi_pipeline.normalize.normalize_doi() -- the same
    function the DOI-resolution pipeline already uses -- rather than a
    second, parallel normalization routine."""
    normalized = normalize_doi(doi)
    if not normalized:
        return None
    cur.execute(
        'SELECT "PaperID", "Title", "PubYear" FROM "ResearchPaper" '
        'WHERE "TenantID" = %s AND lower(trim("DOI")) = %s '
        'AND "ExcludedReason" IS NULL LIMIT 1',
        (tenant_id, normalized),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {"paper_id": row[0], "title": row[1], "pub_year": row[2]}


def find_title_candidates(cur, tenant_id, title, papers=None):
    """Read-only. Reuses dedup_papers.norm_title() for normalization and
    dedup_papers.block_key() for the same word-based blocking strategy
    detect_groups() uses, then the SAME SequenceMatcher threshold
    (TITLE_SIMILARITY_THRESHOLD, equal to list_candidate_groups()'s own
    default) and the SAME <15-char safety floor pair_confidence() already
    enforces (Phase 5AN.4.2.17 -- never trust SequenceMatcher.ratio() on
    a vacuously-short/empty fuzzy_key).

    Deliberately does NOT require shared authorship the way
    detect_groups()'s own fuzzy pass does. That gate exists there to keep
    the BATCH, auto-merge-eligible 'high' classification precise at
    scale; here, a human always reviews every candidate before any write
    happens (this function only ever returns candidates, never merges),
    so the correct tradeoff shifts toward recall -- a paper by an author
    genuinely new to this tenant must still be able to surface a
    near-duplicate title. This is a documented, deliberate divergence
    from detect_groups()'s batch-dedup design, not an accidental
    threshold invention.

    `papers`: load_papers_for_tenant() rows the caller already has, for one
    that asks about many titles."""
    fuzzy_key = dp.norm_title(title)
    if len(fuzzy_key) < 15:
        return []
    bk = dp.block_key(fuzzy_key)
    if not bk:
        return []

    if papers is None:
        papers = dp.load_papers_for_tenant(cur, tenant_id)
    candidates = []
    for pid, p in papers.items():
        if len(p["fuzzy_key"]) < 15:
            continue
        if dp.block_key(p["fuzzy_key"]) != bk:
            continue
        ratio = SequenceMatcher(None, fuzzy_key, p["fuzzy_key"]).ratio()
        if ratio >= TITLE_SIMILARITY_THRESHOLD:
            candidates.append({
                "paper_id": pid,
                "title": p["title"],
                "pub_year": p["pub_year"],
                "doi": p["doi"],
                "similarity": round(ratio, 4),
            })
    candidates.sort(key=lambda c: c["similarity"], reverse=True)
    return candidates[:MAX_TITLE_CANDIDATES]


def check_duplicates(cur, tenant_id, title, doi=None):
    """Read-only, combined check -- the shape both the dedicated
    check-duplicates endpoint and create_manual_paper()'s own internal
    re-check return."""
    return {
        "doi_exact_match": find_doi_exact_match(cur, tenant_id, doi) if doi else None,
        "title_candidates": find_title_candidates(cur, tenant_id, title),
    }


def _find_journal_id(cur, journal_name):
    """Read-only lookup by exact (case-insensitive) name. Deliberately
    does NOT create a new Journals row for an unmatched name -- auto-
    creating journal records from free-text user input risks seeding
    duplicate/misspelled journal entries with no review, which is exactly
    the kind of data-integrity problem this project's own attribution
    rules (CLAUDE.md) exist to prevent elsewhere. An unmatched journal
    name is preserved in RawData_Log instead (see create_manual_paper())
    so no information is lost -- just not resolved to a JournalID
    automatically. Documented limitation, not a silent gap."""
    if not journal_name or not journal_name.strip():
        return None
    cur.execute(
        'SELECT "JournalID" FROM "Journals" WHERE LOWER("JournalName") = LOWER(%s) LIMIT 1',
        (journal_name.strip(),),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _link_author(cur, paper_id, tenant_id, author, order):
    """One Authors INSERT. `user_id`, if given, is linked only when it
    identifies a real user of THIS tenant -- tenant isolation applies to
    every write this function makes, not just the ResearchPaper row
    itself; a cross-tenant UserID is silently treated as unlinked
    (AuthorNameRaw-only) rather than linking into another tenant's data
    or raising, matching how an unresolvable author name is already
    handled elsewhere in this project's scraper pipelines."""
    author_user_id = author.get("user_id")
    if author_user_id is not None:
        cur.execute(
            'SELECT 1 FROM "Users" WHERE "UserID" = %s AND "TenantID" = %s',
            (author_user_id, tenant_id),
        )
        if cur.fetchone() is None:
            author_user_id = None

    cur.execute(
        '''
        INSERT INTO "Authors" (
            "UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor",
            "MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified"
        )
        VALUES (%s, %s, %s, %s, %s, 'manual_entry', %s, FALSE)
        ON CONFLICT ("UserID", "PaperID") DO NOTHING
        ''',
        (
            author_user_id, paper_id, author.get("author_order") or order,
            bool(author.get("is_corresponding_author")),
            1.0 if author_user_id is not None else 0.0,
            author.get("name_raw") or "",
        ),
    )


def create_manual_paper(cur, user, data, import_run_id):
    """Performs the real write. Caller MUST already be inside
    transaction.atomic() (same convention every other write-issuing
    function in this project's protected tools/ follows) -- this
    function never opens, commits, or rolls one back itself.

    `import_run_id` (Phase 3.2, Slice 1): an ImportRun row the caller has
    ALREADY created and committed, in its own, separate transaction,
    before calling this function -- see import_provenance.py and
    manual_paper_views.py. On success, this function writes the
    corresponding PaperImportRecord/PaperFieldProvenance rows using the
    SAME cursor/transaction as the ResearchPaper write itself, so they
    commit together atomically. On a raised DuplicateDoiConflict/
    TitleDuplicatesFound, this function does NOT record anything against
    import_run_id -- that is the caller's job (manual_paper_views.py's
    except clauses), done in a fresh, independent transaction so the
    failure record survives this function's own transaction rolling back.

    Race-safety: the exact-DOI check is re-run HERE, immediately before
    the INSERT, inside the same transaction -- never trusting a result
    the client got from an earlier check-duplicates call, which could be
    stale by the time this request arrives. It is also backed by the
    database's own uq_paper_doi_normalized unique index as the final,
    authoritative guard against a genuine race between two concurrent
    requests for the same DOI. Caught as django.db.IntegrityError, NOT
    psycopg2.errors.UniqueViolation -- this write goes through
    django.db.connection, whose cursor wrapper (wrap_database_errors)
    always re-raises the backend driver's exception as Django's own
    IntegrityError instance before it reaches application code, so the
    original psycopg2 exception type is never actually catchable here
    (confirmed against Django's own DatabaseErrorWrapper source; the
    same mismatch exists, unfixed, in accounts/role_views.py's
    create_role(), which is outside this feature's scope to touch).
    The SAVEPOINT-and-retry shape itself still mirrors backend/scrapers/
    manual.py's own upsert_paper() -- that script talks to psycopg2
    directly with no Django wrapper in between, so psycopg2's own
    exception type is the correct one to catch there, just not here.

    The title-fuzzy check is also re-run here for the same reason, but
    has no equivalent database constraint (fuzzy similarity isn't
    something a unique index can express) -- so it is enforced purely at
    this layer: if fresh candidates are found and the caller did not
    explicitly set confirm_despite_duplicates=True, this raises
    TitleDuplicatesFound (never silently proceeds, and never silently
    bypasses a warning the caller didn't actually acknowledge for THIS
    specific request).

    Precise residual race (title-only, no DOI): under PostgreSQL's
    READ COMMITTED isolation, a transaction never sees another
    transaction's uncommitted writes, regardless of exactly when its own
    SELECT fires -- so the real window is NOT "the instant between this
    SELECT and the INSERT below", it is the FULL duration of any
    concurrently-open competing request's transaction.atomic() block
    (its own DOI check through its own author-linking loop). Two near-
    duplicate-titled, DOI-less submissions that both reach this function
    before either one has committed will both see zero candidates and
    both succeed -- a genuine duplicate pair, not merely a theoretical
    one. This is intentionally left unclosed: no unique index can
    express fuzzy title similarity, and adding one would mean inventing
    a new schema constraint, which is explicitly out of this feature's
    scope. The only full remedy is this project's own existing,
    deliberately human-reviewed duplicate-merge workflow, which these
    manually-created rows feed into exactly like any other paper.
    confirm_despite_duplicates=True sent on the very FIRST call (skipping
    check-duplicates/ entirely) is NOT a bypass of this safeguard -- it
    is the intended, documented explicit-override shape, the same pattern
    duplicate_merge_views.execute_merge() already uses (no endpoint here
    requires a specific prior HTTP call, only an explicit confirming
    value in THIS request). The exact-DOI check, by contrast, is never
    skippable by any flag -- see above, it runs unconditionally.

    Returns the new PaperID."""
    doi = (data.get("doi") or "").strip() or None
    normalized_doi = normalize_doi(doi) if doi else None

    existing = find_doi_exact_match(cur, user.tenant_id, doi) if doi else None
    if existing:
        raise DuplicateDoiConflict(existing)

    title_candidates = find_title_candidates(cur, user.tenant_id, data["title"])
    if title_candidates and not data.get("confirm_despite_duplicates"):
        raise TitleDuplicatesFound(title_candidates)

    journal_id = _find_journal_id(cur, data.get("journal_name"))
    title = data["title"].strip()
    norm_title = dp.norm_title(title)

    raw_log = {"source": "manual_entry", "entered_by_user_id": user.user_id}
    if data.get("url"):
        raw_log["url"] = data["url"]
    if data.get("journal_name") and journal_id is None:
        raw_log["unmatched_journal_name"] = data["journal_name"]

    try:
        cur.execute('SAVEPOINT sp_manual_paper')
        cur.execute(
            '''
            INSERT INTO "ResearchPaper" (
                "TenantID", "Title", "NormalizedTitle", "Abstract", "PubYear",
                "DOI", "JournalID", "Volume", "Issue", "Pages",
                "Source", "IsVerified", "ScrapedAt", "RawData_Log"
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Manual', FALSE, NOW(), %s::jsonb)
            RETURNING "PaperID"
            ''',
            (
                user.tenant_id, title, norm_title, data.get("abstract") or None,
                data.get("pub_year"), normalized_doi, journal_id,
                data.get("volume") or None, data.get("issue") or None, data.get("pages") or None,
                json.dumps(raw_log),
            ),
        )
        paper_id = cur.fetchone()[0]
        cur.execute('RELEASE SAVEPOINT sp_manual_paper')
    except IntegrityError:
        cur.execute('ROLLBACK TO SAVEPOINT sp_manual_paper')
        raise DuplicateDoiConflict(find_doi_exact_match(cur, user.tenant_id, doi) or {
            "paper_id": None, "title": title, "pub_year": data.get("pub_year"),
        })

    for order, author in enumerate(data.get("authors") or [], start=1):
        _link_author(cur, paper_id, user.tenant_id, author, order)

    import_provenance.record_success(
        cur, import_run_id, user.tenant_id, user.user_id, paper_id,
        source_record_id=f"doi:{normalized_doi}" if normalized_doi else None,
        field_values={
            "Title": title,
            "Abstract": data.get("abstract") or None,
            "PubYear": data.get("pub_year"),
            "DOI": normalized_doi,
            "JournalID": journal_id,
            "Volume": data.get("volume") or None,
            "Issue": data.get("issue") or None,
            "Pages": data.get("pages") or None,
        },
        source_provider="Manual",
        provider_by_field={"PubYear": data.get("pub_year_source", "Manual")},
    )

    return paper_id
