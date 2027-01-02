import json
import os
import sys
import time
import io
import argparse
from collections import namedtuple
from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import Json
import httpx

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True)
except Exception:
    pass

load_dotenv()
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "noreply@example.com")
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY")


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from litrix_db import db
from analytics import import_provenance
import author_linking
import book_part_exclusion
import crossref_dates
from author_affiliation import OPENALEX_LIST_AUTHOR_CAP
from non_paper_filter import classify_non_paper_title, non_paper_type, print_skipped, skipped_line
from preprint_filter import (
    is_preprint_doi, is_review_only_preprint_doi, should_auto_exclude_preprint, preprint_doi_needs_review)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'citations'))
from openalex_client import OpenAlexClient
from openalex_works import PAGINATION_COMPLETE, author_works_filter, fetch_works

# No search_budget: this module's batch paths (fetch_works_by_orcid,
# openalex_works_by_author_id) only ever use free filter/single-entity
# lookups. openalex_search_authors/openalex_resolve_institution_id are the
# only paid works?search=-style calls here, and both are single-shot,
# human-triggered (--search/--affiliation CLI), never looped -- so there is
# no lockout risk to cap against, unlike scholar.py/refresh_hybrid.py.
_oa_client = OpenAlexClient(contact_email=CONTACT_EMAIL, api_key=OPENALEX_API_KEY)


class TenantResolutionError(Exception):
    """Raised by upsert_work() when a user's TenantID cannot be resolved --
    never silently inserts a NULL TenantID into ResearchPaper. Phase 3.2,
    Slice 5."""


# Phase 3.2, Slice 5: per-process cache so a caller processing many works
# for the SAME user_id (orcid.py's own mode_sync, openalex_new_papers.py's
# process_researcher, and the two callers outside this slice's scope --
# scopus.py's mode_sync call and tools/sync_all_researchers.py's direct
# upsert_work call) doesn't re-query Users.TenantID for every single work.
# Keyed by user_id; a None result is cached too, so a user whose tenant
# genuinely can't be resolved fails fast on every subsequent work in the
# same run too, without hitting the DB again.
_tenant_cache = {}


def _resolve_tenant_cached(cur, user_id):
    if user_id not in _tenant_cache:
        _tenant_cache[user_id] = import_provenance.resolve_tenant_for_user_psycopg2(cur, user_id)
    return _tenant_cache[user_id]


def normalize_title(t):
    return ''.join(c for c in (t or '').lower() if c.isalnum() or c.isspace()).strip()


def normalize_issn(issn):
    if not issn:
        return None
    return ''.join(c for c in str(issn).upper() if c.isalnum())


def normalize_orcid(orcid):
    if not orcid:
        return None
    s = orcid.strip()
    for prefix in ("https://orcid.org/", "http://orcid.org/", "orcid.org/"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    return s.upper()


def openalex_get(path, params=None, retries=3):
    """Back-compat shim (Phase 2A OpenAlex consolidation) -- the real retry/
    backoff logic now lives in citations/openalex_client.py's OpenAlexClient,
    shared with scholar.py/refresh_hybrid.py/manual.py. `retries` is forwarded
    to the shared client's request() unchanged (same semantics as before:
    retries=3 means at most 3 attempts). Same contract as before (parsed
    JSON dict, or None on failure/404) -- scrapers/openalex_new_papers.py,
    scrapers/scopus.py, tools/backfill_abstracts.py, and
    tools/classify_publication_type.py import this name directly and are
    unaffected by the internal swap."""
    return _oa_client.request(path, params, retries=retries)


def openalex_resolve_institution_id(name):
    """OpenAlex institution ID (e.g. 'I52207611') for an institution name,
    or None. Used to scope an author search to a real institution filter -
    'affiliations.institution.display_name.search:<name>' (the filter this
    replaced) is not a valid OpenAlex filter path and silently matched
    nothing, so --affiliation on mode_search/openalex_search_authors was
    never actually narrowing results; this resolves a real institution ID
    and filters on that instead."""
    data = openalex_get("institutions", {"search": name, "per-page": 1})
    results = (data or {}).get("results") or []
    if not results:
        return None
    return (results[0].get("id") or "").replace("https://openalex.org/", "") or None


def openalex_search_authors(name, affiliation=None):
    params = {"search": name, "per-page": 10}
    if affiliation:
        inst_id = openalex_resolve_institution_id(affiliation)
        if inst_id:
            params["filter"] = f"affiliations.institution.id:{inst_id}"
    data = openalex_get("authors", params)
    return (data or {}).get("results", []) or []


def openalex_works_by_author_id(author_id):
    """All works of an OpenAlex author. A list that is not complete is returned
    as far as it was read, with a warning in the output."""
    works, status = fetch_works(openalex_get, author_works_filter(author_id))
    if status != PAGINATION_COMPLETE:
        print(f"  [openalex] WARNING: the works list of {author_id} is not complete ({status}): "
              f"only {len(works)} works were read.")
    return works


def orcid_api_works(orcid):
    """Pull works from ORCID's public API.

    Two cases we log separately so the operator can tell them apart: a 404 means
    the ORCID doesn't exist/is suspended; a 200 with an empty `group` means the
    profile exists but its works are private. The public API can't read private
    works — that needs an OAuth token from the researcher.
    """
    try:
        r = httpx.get(
            f"https://pub.orcid.org/v3.0/{orcid}/works",
            headers={"Accept": "application/json"},
            timeout=25,
        )
        if r.status_code == 404:
            print(f"  [orcid api] 404 — ORCID {orcid} not found.")
            return []
        if r.status_code != 200:
            print(f"  [orcid api] HTTP {r.status_code} — {r.text[:200]}")
            return []
        data = r.json()
    except Exception as e:
        print(f"  [orcid api] request failed: {e}")
        return []

    groups = data.get("group") or []
    if not groups:
        # Probe the person record to tell "private works" from "no works":
        # if the person resolves but works are empty it's almost always a
        # privacy setting.
        try:
            p = httpx.get(
                f"https://pub.orcid.org/v3.0/{orcid}/person",
                headers={"Accept": "application/json"},
                timeout=15,
            )
            if p.status_code == 200:
                pd = p.json()
                given  = (((pd.get('name') or {}).get('given-names') or {}).get('value') or '')
                family = (((pd.get('name') or {}).get('family-name') or {}).get('value') or '')
                full   = f'{given} {family}'.strip() or '(name hidden)'
                print(f"  [orcid api] profile resolves to '{full}' but the "
                      f"works section is empty — likely set to PRIVATE in "
                      f"the researcher's ORCID visibility settings.")
            else:
                print("  [orcid api] no public works and the profile is "
                      "unreadable — fully private or non-existent.")
        except Exception:
            print("  [orcid api] no public works (probe failed).")
        return []

    print(f"  [orcid api] {len(groups)} public work groups returned.")

    works = []
    for group in (data.get("group") or []):
        ext_ids = ((group.get("external-ids") or {}).get("external-id") or [])
        doi_val = None
        for ext in ext_ids:
            if (ext.get("external-id-type") or "").lower() == "doi":
                v = (ext.get("external-id-value") or "").strip()
                v = v.replace("https://doi.org/", "").replace("http://doi.org/", "").replace("doi.org/", "").lower()
                if v:
                    doi_val = v
                    break
        summaries = group.get("work-summary") or []
        if not summaries:
            continue
        s = summaries[0]
        title = (((s.get("title") or {}).get("title") or {}).get("value") or "").strip()
        if not title:
            continue
        year = ((s.get("publication-date") or {}).get("year") or {}).get("value")
        try:
            year = int(year) if year else None
        except Exception:
            year = None
        journal_title = (s.get("journal-title") or {}).get("value")
        works.append({
            "title": title,
            "year": year,
            "journal_title": journal_title,
            "doi": doi_val,
            # Phase 3.2, Slice 5: ORCID's own stable per-work identifier --
            # the 3rd tier of source_record_id_for_work()'s fallback chain,
            # for a work with neither a DOI nor an OpenAlex Work ID.
            "put_code": s.get("put-code"),
        })
    return works


def orcid_to_openalex_shape(ow):
    return {
        "title": ow.get("title"),
        "doi": ("https://doi.org/" + ow["doi"]) if ow.get("doi") else None,
        "publication_year": ow.get("year"),
        "cited_by_count": 0,
        "primary_location": {
            "source": {"display_name": ow.get("journal_title"), "issn_l": None}
        },
        "authorships": [],
        "id": None,
        "_orcid_fallback": True,
        "_orcid_put_code": ow.get("put_code"),
    }


def fetch_works_by_orcid(orcid, strict=False):
    """Pull a researcher's full publication list.

    Default mode unions three sources (OpenAlex orcid filter, OpenAlex author
    lookup, ORCID canonical record) for maximum coverage, but may pick up
    OpenAlex auto-attributions the researcher never claimed. Strict mode uses
    the ORCID canonical record only (OpenAlex just enriches metadata by DOI) so
    only papers the researcher explicitly claimed land in the DB — use it to
    mirror a curated ORCID record without name-collision false positives.
    """

    def _key(w):
        # DOI is the preferred dedup key — globally unique and tolerant of case
        # + URL-prefix differences. Fall back to a normalized title when there's
        # no DOI so two ORCID-only entries don't collide.
        doi = (w.get("doi") or "").lower().strip()
        if doi:
            doi = doi.replace("https://doi.org/", "").replace("http://doi.org/", "")
            return ("doi", doi)
        title = (w.get("title") or "").strip().lower()
        title = "".join(c for c in title if c.isalnum() or c.isspace()).strip()
        return ("title", title) if title else ("noop", id(w))

    merged = {}

    if strict:
        print("  [STRICT mode] OpenAlex orcid-filter / author-lookup skipped — "
              "ORCID-claimed papers only.")
    else:
        # OpenAlex works filtered by ORCID.
        cursor = "*"
        s1 = []
        for _ in range(10):
            data = openalex_get("works", {
                "filter":   f"author.orcid:{orcid}",
                "per-page": 200,
                "cursor":   cursor,
            })
            if not data:
                break
            results = data.get("results") or []
            s1.extend(results)
            cursor = (data.get("meta") or {}).get("next_cursor")
            if not cursor or not results:
                break
            time.sleep(0.2)
        print(f"  [strategy 1] OpenAlex orcid filter → {len(s1)} works")
        for w in s1:
            merged[_key(w)] = w

        # OpenAlex author lookup by ORCID.
        s2_added = 0
        author_data = openalex_get(f"authors/orcid:{orcid}")
        if author_data:
            aid = (author_data.get("id") or "").replace("https://openalex.org/", "")
            if aid:
                s2 = openalex_works_by_author_id(aid)
                for w in s2:
                    k = _key(w)
                    if k not in merged:
                        merged[k] = w
                        s2_added += 1
        print(f"  [strategy 2] OpenAlex author lookup → +{s2_added} new works")

    # ORCID canonical record — the authoritative list. Anything OpenAlex missed
    # is enriched via DOI lookup when possible, else kept in its ORCID-only
    # shape so the paper still lands in the DB.
    orcid_works = orcid_api_works(orcid) or []
    print(f"  [strategy 3] ORCID API → {len(orcid_works)} canonical entries")
    s3_added = 0
    for i, ow in enumerate(orcid_works, 1):
        k = _key(ow)
        if k in merged:
            continue
        # Upgrade to the OpenAlex shape via DOI when we can — richer metadata.
        if ow.get("doi"):
            time.sleep(0.15)
            w = openalex_get(f"works/doi:{ow['doi'].lower()}")
            if w:
                k2 = _key(w)
                if k2 not in merged:
                    merged[k2] = w
                    s3_added += 1
                continue
        merged[k] = orcid_to_openalex_shape(ow)
        s3_added += 1
        if i % 50 == 0:
            print(f"    enriched {i}/{len(orcid_works)} ORCID-only entries")
    print(f"  [strategy 3] added {s3_added} new works after DOI enrichment")

    works = list(merged.values())
    print(f"  [merged] total unique works: {len(works)}")
    return works
    return works


def find_journal_id(cur, issn, journal_name):
    issn_norm = normalize_issn(issn)
    if issn_norm:
        cur.execute('SELECT "JournalID" FROM "Journals" WHERE "ISSN_Print" = %s LIMIT 1', (issn_norm,))
        r = cur.fetchone()
        if r:
            return r[0]
        cur.execute('SELECT "JournalID" FROM "JournalRankings" WHERE "Issn" = %s LIMIT 1', (issn_norm,))
        r = cur.fetchone()
        if r and r[0]:
            return r[0]
    if journal_name:
        cur.execute(
            'SELECT "JournalID" FROM "Journals" WHERE LOWER("JournalName") = LOWER(%s) LIMIT 1',
            (journal_name,),
        )
        r = cur.fetchone()
        if r:
            return r[0]
    return None


def reconstruct_abstract(inverted_index):
    """Rebuild prose from OpenAlex's word->positions inverted index (they store
    abstracts that way for licensing reasons). Returns None on a missing/empty
    index so the caller can NULL the column cleanly.
    """
    if not inverted_index or not isinstance(inverted_index, dict):
        return None
    pairs = []
    for word, positions in inverted_index.items():
        if not positions:
            continue
        for pos in positions:
            try:
                pairs.append((int(pos), word))
            except (TypeError, ValueError):
                continue
    if not pairs:
        return None
    pairs.sort(key=lambda p: p[0])
    return ' '.join(w for _, w in pairs).strip() or None


def source_record_id_for_work(w, norm_title):
    """SourceRecordID for a work dict, shared by orcid.py's own mode_sync
    and openalex_new_papers.py's process_researcher -- Phase 3.2, Slice 5.

    Fallback chain: doi:<doi> -> openalex:<work_id> -> orcid:<put-code>
    (a pure-ORCID-only entry with neither a DOI nor an OpenAlex Work ID --
    see orcid_api_works()'s put_code capture, carried through
    orcid_to_openalex_shape() as _orcid_put_code) -> title:<normalized
    title> (last resort; should not fire in practice since ORCID's API
    always returns a put-code per work-summary group -- kept as the same
    safety net scholar.py/scholar_new_papers.py already use for their own
    SourceRecordID schemes)."""
    doi = (w.get("doi") or "").replace("https://doi.org/", "").lower()
    if doi:
        return f"doi:{doi}"
    openalex_id = (w.get("id") or "").replace("https://openalex.org/", "")
    if openalex_id:
        return f"openalex:{openalex_id}"
    put_code = w.get("_orcid_put_code")
    if put_code:
        return f"orcid:{put_code}"
    return f"title:{norm_title}"


def work_doi(w):
    return (w.get("doi") or "").replace("https://doi.org/", "").lower() or None


StoredPaper = namedtuple('StoredPaper', 'paper_id doi journal_id abstract work_id title year')


def find_existing_paper(cur, w, preview=None):
    """The StoredPaper this work is, or None. `preview` (a dry run's
    openalex_new_papers.RunPapers) also knows what the run would have stored.

    Dedup priority: DOI (globally unique) -> OpenAlex Work ID (equally
    unique, covers works OpenAlex hasn't DOI-matched yet) -> title as a
    last resort. Title-only matching used to be the ONLY check here -
    two sources describing the same paper with slightly different title
    formatting could both insert instead of the second one correctly
    recognizing the first. A DOI or Work ID match is definitionally the
    same paper; title match stays as the fallback for works with neither."""
    title = (w.get("title") or "").strip()
    doi = work_doi(w)
    openalex_work_id = (w.get("id") or "").replace("https://openalex.org/", "") or None
    for kind, value, where, params in (
            ('doi', doi, 'LOWER("DOI") = %s', (doi,)),
            ('work_id', openalex_work_id, '"OpenAlexWorkID" = %s', (openalex_work_id,)),
            ('title', title, '"NormalizedTitle" = %s OR LOWER("Title") = LOWER(%s)', (normalize_title(title), title))):
        if not value:
            continue
        cur.execute('SELECT "PaperID", "DOI", "JournalID", "Abstract", "OpenAlexWorkID", "Title", "PubYear" '
                    f'FROM "ResearchPaper" WHERE {where} LIMIT 1', params)
        row = cur.fetchone()
        if row:
            row = StoredPaper(*row)
            return preview.current(row) if preview else row
        if preview and preview.match(kind, value):
            return preview.match(kind, value)
    return None


def is_preprint_record(w):
    """A preprint or repository record: it has the title of the published paper,
    but its DOI, journal and OpenAlex ID are not those of that paper."""
    doi = work_doi(w)
    return (is_preprint_doi(doi) or is_review_only_preprint_doi(doi)
            or str(w.get('type') or '').strip().lower() == 'preprint')


def doi_to_fill(stored, w):
    """The DOI that this work may give a stored paper without one, else None.

    A paper without a DOI is matched by its title, and a preprint has the same
    title as the published paper. So never the DOI of a preprint server, Zenodo
    or an OpenAlex preprint, and never when the years are more than 1 apart.
    The year is checked for a match by OpenAlex ID too: that ID may itself come
    from an earlier match by title."""
    doi = work_doi(w)
    if stored.doi is not None or not doi or is_preprint_record(w):
        return None
    year = w.get('publication_year')
    if stored.year and year and abs(int(stored.year) - int(year)) > 1:
        return None
    return doi


def upsert_work(cur, w, user_id, *, tenant_id=None, import_run_id=None,
                 source_record_id=None, known_venue_names=None, link_review=None,
                 update_citations=True, book_excluded=None):
    """Insert-or-enrich one OpenAlex-shaped work dict into ResearchPaper.

    A stored paper gets a DOI only when doi_to_fill() allows it, no journal and
    no OpenAlex ID from an is_preprint_record(), and keeps its cited_by_count when update_citations is False.

    link_review: the criteria of a link that needs a person. A NEW paper is
    then stored with the link-review lock (author_linking.py); a stored one is
    never locked. book_excluded: the "ExcludedReason" that
    book_part_exclusion.py gives a NEW paper.

    Phase 3.2, Slice 5: tenant_id/import_run_id/source_record_id are
    OPTIONAL keyword-only args -- a hybrid of the Slice 1-4 provenance
    pattern and this function's pre-existing, wider set of callers:
    orcid.py's own mode_sync and openalex_new_papers.py's
    process_researcher pass all three; two callers outside this slice's
    file scope -- scrapers/scopus.py's mode_sync call and
    tools/sync_all_researchers.py's direct call -- pass none of them and
    are intentionally left untouched (see this slice's report).

    TenantID correctness is unconditional for EVERY caller: if tenant_id
    isn't given, it's resolved here from Users.TenantID (cached per
    user_id in _tenant_cache) and, if still None, this raises
    TenantResolutionError -- never inserts a NULL TenantID, regardless of
    which caller reached this point.

    Provenance (PaperImportRecord + PaperFieldProvenance, via
    import_provenance.record_outcome_psycopg2) is written ONLY when
    import_run_id is given -- the two in-scope callers pass it; the two
    out-of-scope callers don't, and behave exactly as before this slice
    except for the TenantID fix.
    """
    title = (w.get("title") or "").strip()
    if not title:
        return None, False

    if tenant_id is None:
        tenant_id = _resolve_tenant_cached(cur, user_id)
    if tenant_id is None:
        raise TenantResolutionError(
            f"UserID {user_id}: TenantID could not be resolved -- refusing "
            f"to insert/update ResearchPaper with a NULL tenant."
        )

    norm = normalize_title(title)
    doi = work_doi(w)
    openalex_work_id = (w.get("id") or "").replace("https://openalex.org/", "") or None
    pub_year = w.get("publication_year")
    cited = w.get("cited_by_count") or 0
    primary_loc = w.get("primary_location") or {}
    source = primary_loc.get("source") or {}
    issn = source.get("issn_l")
    journal_name = source.get("display_name")
    abstract = reconstruct_abstract(w.get("abstract_inverted_index"))
    authorships = w.get("authorships") or []
    authors_str = ", ".join(
        (a.get("author", {}).get("display_name") or "")
        for a in authorships
    )
    source_provider = 'ORCID' if w.get("_orcid_fallback") else 'OpenAlex'

    row = find_existing_paper(cur, w)

    # Software, a dataset, an erratum, ...: never a new paper, and its DOI,
    # abstract and citations are not those of a stored paper either.
    if non_paper_type(w):
        return row and row[0], False

    raw_log = {
        "title": title, "authors": authors_str,
        "publication": journal_name, "year": pub_year,
        "doi": doi, "issn_l": issn,
        "cited_by_count": cited,
        "openalex_id": w.get("id"),
        # Keep the full authorships array (institutions + raw_affiliation_strings)
        # so the paper-detail modal's Authors & Affiliations section renders
        # without another API call at view time.
        "authorships":  authorships,
    }

    if row:
        paper_id, existing_doi, existing_journal, existing_abstract, existing_oaid = row[:5]
        doi = doi_to_fill(row, w)
        if is_preprint_record(w):
            openalex_work_id, jid = None, existing_journal
        else:
            jid = existing_journal or find_journal_id(cur, issn, journal_name)
        # COALESCE so we only backfill DOI/journal/abstract when the row was
        # missing them — never overwrite data that's already there.
        cur.execute('''
            UPDATE "ResearchPaper"
            SET "DOI"            = COALESCE("DOI", %s),
                "JournalID"      = COALESCE("JournalID", %s),
                "Abstract"       = COALESCE("Abstract", %s),
                "OpenAlexWorkID" = COALESCE("OpenAlexWorkID", %s),
                "AbstractSource" = CASE WHEN "Abstract" IS NULL AND %s IS NOT NULL
                                        THEN 'openalex' ELSE "AbstractSource" END,
                "RawData_Log" = CASE WHEN %s THEN jsonb_set(
                    COALESCE("RawData_Log", '{}'::jsonb),
                    '{cited_by_count}', to_jsonb(%s::int)
                ) ELSE "RawData_Log" END
            WHERE "PaperID" = %s
        ''', (doi, jid, abstract, openalex_work_id, abstract, update_citations, cited, paper_id))

        # Phase 3.2, Slice 5: "actually filled" rule -- UPDATED only when a
        # field was empty BEFORE and a real value is supplied NOW (the
        # COALESCE above silently keeps the old value otherwise, and no
        # provenance row is written for that case). Same rule as
        # scholar.py/scholar_new_papers.py's own DOI/JournalID handling,
        # extended here to Abstract/OpenAlexWorkID too.
        operation_type = 'SKIPPED'
        provenance_fields = {}
        if not existing_doi and doi:
            provenance_fields['DOI'] = doi
            operation_type = 'UPDATED'
        if not existing_journal and jid:
            provenance_fields['JournalID'] = jid
            operation_type = 'UPDATED'
        if not existing_abstract and abstract:
            provenance_fields['Abstract'] = abstract
            operation_type = 'UPDATED'
        if not existing_oaid and openalex_work_id:
            provenance_fields['OpenAlexWorkID'] = openalex_work_id
            operation_type = 'UPDATED'

        if import_run_id is not None:
            import_provenance.record_outcome_psycopg2(
                cur, import_run_id, tenant_id, user_id, paper_id,
                source_record_id, operation_type, provenance_fields,
                source_provider=source_provider,
            )
        return paper_id, False

    # Ingestion-time skip (2026-12-09, same signals/reasoning as
    # scholar.py's own check and non_paper_filter.py's module docstring):
    # only reached for a would-be-NEW row, never an existing one.
    if classify_non_paper_title(title, known_venue_names):
        return None, False

    jid = find_journal_id(cur, issn, journal_name)
    # Legacy "Source" column -- NOT changed by Slice 5, kept exactly as it
    # was before this slice.
    src = 'Manual' if w.get("_orcid_fallback") else 'OpenAlex'
    abstract_source = 'openalex' if abstract else None
    # Policy decision (2026-12-09): preprints are not counted. Auto-exclude
    # ON INSERT only (never a pre-existing row -- that's the separate,
    # human-reviewed retroactive CSV's job) when this DOI belongs to a
    # known preprint server AND the scraped venue doesn't contradict it
    # (should_auto_exclude_preprint() -- see preprint_filter.py's
    # 2026-12-09 revision note; PaperID 4742 is the negative case this
    # guards against). Still visible to admins, never deleted -- same
    # reversible "ExcludedReason" mechanism as the non-paper exclusion. A
    # DOI on a preprint prefix that isn't auto-stamped (venue contradicts
    # it, or it's a review-only prefix like Zenodo) is logged for human
    # review instead.
    excluded_reason = 'preprint' if should_auto_exclude_preprint(doi, journal_name) else book_excluded
    if excluded_reason is None and preprint_doi_needs_review(doi, journal_name):
        print(f"  preprint-prefixed DOI, needs review (not auto-excluded): "
              f"{title[:80]!r} (DOI {doi}, venue {journal_name!r})")
    pub_year, year_source = crossref_dates.year_for_new_paper(doi, pub_year, source_provider)
    try:
        cur.execute('SAVEPOINT sp_paper')
        cur.execute('''
            INSERT INTO "ResearchPaper" (
                "TenantID", "Title", "NormalizedTitle", "PubYear", "DOI", "JournalID",
                "Abstract", "AbstractSource", "OpenAlexWorkID",
                "Source", "RawData_Log", "ScrapedAt", "IsVerified",
                "ExcludedReason", "ExcludedAt", "VerificationSource", "VerificationDetails"
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), TRUE,
                    %s, (CASE WHEN %s IS NOT NULL THEN NOW() END), %s, %s)
            RETURNING "PaperID"
        ''', (tenant_id, title, norm, pub_year, doi, jid, abstract, abstract_source,
              openalex_work_id, src, Json(raw_log), excluded_reason, excluded_reason,
              'manual-review' if link_review else None,
              Json(author_linking.link_review_details(link_review)) if link_review else None))
        paper_id = cur.fetchone()[0]
        cur.execute('RELEASE SAVEPOINT sp_paper')
    except psycopg2.errors.UniqueViolation as e:
        cur.execute('ROLLBACK TO SAVEPOINT sp_paper')
        cur.execute(
            'SELECT "PaperID" FROM "ResearchPaper" WHERE LOWER("Title") = LOWER(%s) LIMIT 1',
            (title,),
        )
        r = cur.fetchone()
        if not r:
            # Phase 3.2, Slice 5 decision: raise instead of silently
            # returning (None, False) -- same reasoning as scholar.py/
            # scholar_new_papers.py's identical fallback. The caller's own
            # SAVEPOINT/except wrapper rolls back, records FAILED, and
            # continues.
            raise RuntimeError(
                f"UniqueViolation on insert, no existing row found by title: {e}")
        paper_id = r[0]
        if import_run_id is not None:
            import_provenance.record_outcome_psycopg2(
                cur, import_run_id, tenant_id, user_id, paper_id,
                source_record_id, 'SKIPPED', {}, source_provider=source_provider,
            )
        return paper_id, False
    else:
        # Phase 3.2, Slice 5 fix: the CREATED provenance write lives in
        # this try/except's `else` clause -- reached only when the INSERT
        # above genuinely succeeded, and OUTSIDE the `except
        # psycopg2.errors.UniqueViolation` handler's scope. If
        # record_outcome_psycopg2() itself ever raised (e.g. a transient
        # DB error), the old structure would have let the
        # `except psycopg2.errors.UniqueViolation` clause catch it (if it
        # happened to raise that same error class) and misread a real
        # paper creation as a duplicate, or attempted
        # `ROLLBACK TO SAVEPOINT sp_paper` on an ALREADY-RELEASED
        # savepoint (itself an error). Here it can do neither: any
        # exception from this block simply propagates to the caller's own
        # SAVEPOINT/except wrapper (mode_sync/process_researcher), which
        # rolls back the correct, still-open outer savepoint.
        if import_run_id is not None:
            # Provenance: CREATED -> Title, PubYear, DOI, JournalID,
            # Abstract, OpenAlexWorkID (non-null only).
            provenance_fields = {}
            if title:
                provenance_fields['Title'] = title
            if pub_year:
                provenance_fields['PubYear'] = pub_year
            if doi:
                provenance_fields['DOI'] = doi
            if jid:
                provenance_fields['JournalID'] = jid
            if abstract:
                provenance_fields['Abstract'] = abstract
            if openalex_work_id:
                provenance_fields['OpenAlexWorkID'] = openalex_work_id
            import_provenance.record_outcome_psycopg2(
                cur, import_run_id, tenant_id, user_id, paper_id,
                source_record_id, 'CREATED', provenance_fields,
                source_provider=source_provider, provider_by_field={'PubYear': year_source},
            )
        return paper_id, True


def link_author(cur, user_id, paper_id, criteria, name_raw, author_order=None):
    """Create one link; author_linking.decide() must have allowed it."""
    return author_linking.insert_link(cur, user_id, paper_id, criteria, name_raw, author_order)


def _authorships(w):
    """The work's authors. A works LIST stops at 100 authors, so a longer
    list is read from the single work."""
    ships = w.get("authorships") or []
    if len(ships) == OPENALEX_LIST_AUTHOR_CAP and w.get("id"):
        full = openalex_get(f"works/{w['id'].rsplit('/', 1)[-1]}")
        ships = (full or {}).get("authorships") or ships
    return ships


def sync_work(cur, w, member, criteria, *, apply=True, tenant_id=None, import_run_id=None,
              source_record_id=None, known_venue_names=frozenset(), link=None,
              update_citations=True, hold=None, preview=None, narrow=None):
    """Store one fetched work and link `member` (author_linking.load_member())
    to it when the evidence allows. Used by every importer that starts from
    an ORCID, OpenAlex or Scopus author ID.

    hold: a function that says why a NEW work must wait for a person: (reason,
    the stored papers it may be a duplicate of), or None. Such a work is not
    stored: action 'held', with 'reason' and 'similar'. preview: see find_existing_paper(), used only with
    apply=False. narrow: a function that gets the Decision of author_linking.decide()
    and returns it, or a more careful one: it may send a link to review, never
    the other way.

    Returns {'paper_id', 'was_new', 'action', 'report'}, and 'doi_fill' for a
    stored paper that gets this DOI. `action` is one of
    author_linking's (linked / already_linked / review / report_only /
    blocked), or 'skipped' for a work that is not a paper; then `reason` is a
    key of non_paper_filter.SKIP_REASONS, and paper_id is set when the work
    matches a stored paper, which is left as it is. `report` is the
    line for the run report, None when there is nothing to tell. was_new is
    True for a new paper that is not stored too, so read it with `action`.
    apply=False decides the same way and writes nothing. `link` is the
    calling module's link_author.

    A new work that may not be stored leaves only a REJECTED
    PaperImportRecord. That row is a record for people: nothing reads it to
    skip the work, so the next run judges the work again."""
    title = (w.get("title") or "").strip()

    def skipped(reason, paper_id=None):
        return {'paper_id': paper_id, 'was_new': False, 'action': 'skipped', 'report': None, 'reason': reason}

    if not title:
        return skipped('no_title')
    if apply:
        preview = None
    existing = find_existing_paper(cur, w, preview)
    if non_paper_type(w):
        return skipped('openalex_type', existing and existing[0])
    if not existing and classify_non_paper_title(title, known_venue_names):
        return skipped('title_pattern')

    ships, doi = None, work_doi(w)

    def decide(paper_id):
        nonlocal ships
        state = preview and preview.states.get(paper_id)
        if paper_id and not state:
            state = author_linking.paper_state(cur, paper_id)
        done = author_linking.settled(state, member['UserID']) if state else None
        if done:
            return done
        if ships is None:
            ships = _authorships(w)
        found, failed = author_linking.judge(ships, doi, member)
        decision = author_linking.decide(state, member, found, failed)
        return narrow(decision) if narrow else decision

    decision = decide(existing and existing[0])
    paper_id, was_new = existing and existing[0], not existing

    def record(operation, details):
        """What happened to a work that is not stored, for people to read."""
        if apply and import_run_id is not None:
            cur.execute('''
                INSERT INTO "PaperImportRecord"
                    ("ImportRunID", "TenantID", "ResearcherID", "SourceRecordID", "OperationType", "ErrorDetails")
                VALUES (%s, %s, %s, %s, %s, %s)
            ''', (import_run_id, tenant_id, member['UserID'], source_record_id, operation,
                  json.dumps(details, ensure_ascii=False)))

    if was_new and hold and decision.action in (author_linking.LINK, author_linking.REVIEW):
        held = hold(w)
        if held:
            reason, similar = held
            record('DUPLICATE_CANDIDATE' if similar else 'REJECTED', {
                **author_linking.report_line(title, doi, decision), 'action': 'held', 'held_reason': reason,
                'similar': similar})
            return {'paper_id': None, 'was_new': True, 'action': 'held', 'report': None, 'reason': reason,
                    'similar': similar}

    # The book rules look at a new paper only, dry run included.
    book = book_part_exclusion.COUNTS
    if was_new and decision.action in (author_linking.LINK, author_linking.REVIEW):
        book = book_part_exclusion.judge_new_paper(cur, doi, member['UserID'], member['TenantID'], w.get('type'))
        book_part_exclusion.tell(book, title, doi)
        decision = author_linking.for_book(decision, book.review)

    doi_fill = existing and doi_to_fill(existing, w)
    stored = existing or decision.action != author_linking.REPORT

    if apply and stored:
        lock = criteria if was_new and decision.action == author_linking.REVIEW else None
        paper_id, created = upsert_work(
            cur, w, member['UserID'], tenant_id=tenant_id, import_run_id=import_run_id,
            source_record_id=source_record_id, known_venue_names=known_venue_names, link_review=lock,
            update_citations=update_citations, book_excluded=book.excluded)
        if not paper_id:
            return skipped('title_pattern')
        if was_new and not created:  # stored by someone else since we looked
            decision, was_new = decide(paper_id), False
        author_linking.apply_decision(cur, paper_id, member['UserID'], decision, criteria, link or link_author)
    elif apply:
        record('REJECTED', author_linking.report_line(title, doi, decision))
    elif preview and stored:
        paper_id = preview.store(cur, w, existing, doi_fill, decision, member, book.excluded)

    told = decision.action in (author_linking.REVIEW, author_linking.REPORT, author_linking.BLOCKED)
    report = {'paper_id': paper_id, 'stored': bool(stored),
              **author_linking.report_line(title, doi, decision)} if told else None
    return {'paper_id': paper_id, 'was_new': was_new, 'action': decision.action, 'report': report,
            'doi_fill': doi_fill and {'paper_id': paper_id, 'stored_title': existing.title,
                                      'stored_year': existing.year, 'new_doi': doi_fill, 'type': w.get('type'),
                                      'year': w.get('publication_year')}}


def print_link_report(lines):
    """The works that were not linked, for the run's output."""
    for action, heading in ((author_linking.REVIEW, 'Sent to Author Reconciliation'),
                            (author_linking.REPORT, 'Not linked, listed here only'),
                            (author_linking.BLOCKED, 'Not linked: a person already decided')):
        mine = [r for r in lines if r['action'] == action]
        if mine:
            print(f"\n{heading}: {len(mine)}")
        for r in mine:
            where = f"PaperID {r['paper_id']}" if r['paper_id'] else 'not stored'
            print(f"  [{where}] {r['title'][:90]!r} | {r['reason_text']} | printed: "
                  f"{r['printed_name'] or '-'} | {(r['printed_address'] or '-')[:120]}")


def mode_search(name, affiliation):
    print(f"Searching: {name!r}")
    candidates = openalex_search_authors(name, affiliation)
    if not candidates:
        print("  no results")
        return
    print(f"\n{len(candidates)} candidate(s):\n")
    for i, a in enumerate(candidates, 1):
        aid = (a.get("id") or "").replace("https://openalex.org/", "")
        works_n = a.get("works_count") or 0
        cited_n = a.get("cited_by_count") or 0
        orcid = a.get("orcid") or "—"
        last_inst = a.get("last_known_institutions") or []
        inst_names = ", ".join((x.get("display_name") or "") for x in last_inst[:2]) or "—"
        print(f"[{i}] {a.get('display_name')}")
        print(f"    OpenAlex : {aid}")
        print(f"    ORCID    : {orcid}")
        print(f"    Works    : {works_n}  Cites: {cited_n}")
        print(f"    Affil    : {inst_names}\n")
    print("Run: python scrapers/orcid.py --openalex-id <ID> --user <UID>")


def mode_sync(works, user_id, criteria, orcid=None, openalex_author_id=None,
              tenant_id=None, import_run_id=None):
    """Phase 3.2, Slice 5: tenant_id/import_run_id are OPTIONAL kwargs --
    orcid.py's own main() passes both; scrapers/scopus.py's call (outside
    this slice's file scope) passes neither and is left unchanged, but
    still gets the TenantID fix automatically via upsert_work()'s own
    internal resolution (see this slice's report)."""
    if not works:
        print("  No works")
        return
    print(f"  {len(works)} works\n")
    conn = db()
    cur = conn.cursor()
    try:
        cur.execute('SELECT "FullName_Ar" FROM "Users" WHERE "UserID" = %s', (user_id,))
        u = cur.fetchone()
        if not u:
            print(f"  UserID {user_id} not found")
            # Phase 3.2, Slice 5: raise instead of a silent return --
            # orcid.py's own main() closes the already-open ImportRun as
            # FAILED via its outer try/except BaseException with this
            # exact message. A silent return used to leave that run stuck
            # at RUNNING. For scopus.py (no import_run_id, no try/except
            # of its own around this call) this now propagates and
            # crashes the script instead -- both outcomes are acceptable
            # per the explicit Slice 5 decision that this case must never
            # be silent.
            raise RuntimeError(f"UserID {user_id} not found at mode_sync stage "
                                f"(resolved earlier, now missing -- race or deletion)")
        print(f"  Researcher: {u[0]}\n")

        # Preloaded once per run -- see scholar.py's identical preload for
        # why (signal (b) for classify_non_paper_title()).
        cur.execute(
            'SELECT LOWER(TRIM("JournalName")) FROM "Journals" WHERE "JournalName" IS NOT NULL '
            'UNION SELECT LOWER(TRIM("NormalizedName")) FROM "Journals" WHERE "NormalizedName" IS NOT NULL'
        )
        known_venue_names = {r[0] for r in cur.fetchall() if r[0]}

        member = author_linking.load_member(conn, user_id, orcid=orcid, openalex_id=openalex_author_id)
        n_new = n_existing = n_linked = n_failed = n_duplicate_in_run = 0
        n_skipped_non_paper = 0
        report, skipped_works = [], []
        # In-run dedup (Phase 3.2, Slice 5 -- same reasoning as scholar.py's
        # own seen_source_record_ids): a duplicate work within one fetch
        # must be skipped BEFORE any write, so a second PaperImportRecord
        # insert with the same (ImportRunID, SourceRecordID) never happens.
        seen_source_record_ids = set()
        for w in works:
            title = (w.get("title") or "").strip()
            norm = normalize_title(title) if title else ""
            source_record_id = source_record_id_for_work(w, norm)
            if source_record_id in seen_source_record_ids:
                n_duplicate_in_run += 1
                print(f"  duplicate in run, skipped (no record): {source_record_id}")
                continue
            seen_source_record_ids.add(source_record_id)

            try:
                cur.execute('SAVEPOINT outer_sp')
                result = sync_work(
                    cur, w, member, criteria, tenant_id=tenant_id,
                    import_run_id=import_run_id, source_record_id=source_record_id,
                    known_venue_names=known_venue_names, link=link_author,
                )
                if result['action'] == 'skipped':
                    cur.execute('ROLLBACK TO SAVEPOINT outer_sp')
                    n_skipped_non_paper += result['reason'] != 'no_title'
                    skipped_works.append(skipped_line(w, result['reason'], result['paper_id']))
                    continue
                cur.execute('RELEASE SAVEPOINT outer_sp')
                if result['report']:
                    report.append(result['report'])
                if result['paper_id'] and result['was_new']:
                    n_new += 1
                elif result['paper_id']:
                    n_existing += 1
                n_linked += result['action'] in (author_linking.LINK, author_linking.ALREADY)
            except Exception as e:
                try:
                    cur.execute('ROLLBACK TO SAVEPOINT outer_sp')
                except psycopg2.Error:
                    raise e
                n_failed += 1
                print(f"  error: {e}")
                if import_run_id is not None:
                    try:
                        import_provenance.record_failure_independently_psycopg2(
                            db, import_run_id, tenant_id, user_id, source_record_id,
                            'FAILED', f"{type(e).__name__}: {e}"[:500],
                        )
                    except Exception as record_exc:
                        print(f"  WARNING: failed to record FAILED for {source_record_id}: "
                              f"{type(record_exc).__name__}: {record_exc}", file=sys.stderr)
            if (n_new + n_existing) % 25 == 0 and (n_new + n_existing) > 0:
                conn.commit()

        conn.commit()
        print_link_report(report)
        print_skipped(skipped_works)
        count = {a: sum(r['action'] == a for r in report)
                 for a in (author_linking.REVIEW, author_linking.REPORT, author_linking.BLOCKED)}
        print(f"\nDone — new={n_new} existing={n_existing} linked={n_linked} "
              f"failed={n_failed} duplicate_in_run={n_duplicate_in_run} "
              f"skipped_non_paper={n_skipped_non_paper} "
              f"to_review={count[author_linking.REVIEW]} report_only={count[author_linking.REPORT]} "
              f"blocked={count[author_linking.BLOCKED]}")
    finally:
        # Phase 3.2, Slice 5: guaranteed close even on BaseException (e.g.
        # KeyboardInterrupt propagating out of the loop above) -- this
        # connection is private to this mode_sync call (not the same one
        # main() uses for tenant resolution/ImportRun creation), so
        # nothing else depends on it staying open past this point.
        cur.close()
        conn.close()


# Mirrors backend/accounts/sync_views.py.SYNC_COOLDOWN_DAYS. Won't call OpenAlex
# or the ORCID API for a researcher synced within this window unless --force.
SYNC_COOLDOWN_DAYS = 7


def check_cooldown(conn, user_id):
    cur = conn.cursor()
    cur.execute('''
        SELECT
            r."LastSyncedAt",
            (SELECT COUNT(*) FROM "Authors" a WHERE a."UserID" = %s) AS papers
        FROM "Users" u
        LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE u."UserID" = %s
    ''', (user_id, user_id))
    row = cur.fetchone()
    cur.close()
    if not row:
        return False, {'reason': 'user_not_found'}
    last_synced, papers = row[0], row[1] or 0
    if last_synced is None:
        return True, {'reason': 'never_synced', 'papers': papers}
    from datetime import datetime, timedelta, timezone as tz
    now = datetime.now(tz.utc) if last_synced.tzinfo else datetime.utcnow()
    cooldown_until = last_synced + timedelta(days=SYNC_COOLDOWN_DAYS)
    if now < cooldown_until:
        return False, {
            'reason': 'in_cooldown', 'last_synced_at': last_synced.isoformat(),
            'papers': papers, 'cooldown_until': cooldown_until.isoformat(),
        }
    return True, {
        'reason': 'cooldown_elapsed',
        'last_synced_at': last_synced.isoformat(), 'papers': papers,
    }


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--orcid", help="ORCID")
    g.add_argument("--openalex-id", help="OpenAlex author ID")
    g.add_argument("--search", help="Search OpenAlex authors")
    ap.add_argument("--user", type=int)
    ap.add_argument("--affiliation")
    ap.add_argument("--force", action="store_true",
                    help="Bypass the cooldown gate (admin override).")
    ap.add_argument("--strict", action="store_true",
                    help="ORCID-claimed only — skip OpenAlex orcid-filter "
                         "and author-lookup strategies. Use when you want "
                         "the researcher's curated ORCID record exactly.")
    ap.add_argument("--run-token", dest="run_token", default=None,
                    help="Phase 3.6, Slice 3: an opaque token the caller "
                         "(accounts/sync_views.py's trigger_sync) generates "
                         "per invocation and stores in this run's own "
                         "ImportRun.ConfigurationSnapshot. Lets the caller "
                         "look up exactly the ImportRun THIS invocation "
                         "created afterwards, without relying on "
                         "'the most recent ImportRun for this user' (a "
                         "concurrent sync for the same researcher would "
                         "race that). Not used by orcid.py itself.")
    args = ap.parse_args()

    if args.search:
        mode_search(args.search, args.affiliation)
        return

    if not args.user:
        print("--user required")
        sys.exit(1)

    import_type = 'ORCID' if args.orcid else 'OPENALEX'

    # Phase 3.2, Slice 5: resolve TenantID FIRST -- before the cooldown
    # check, before any API call. Never insert a NULL TenantID into
    # ResearchPaper or PaperImportRecord. Same pattern as scholar.py
    # (Slice 2).
    tenant_conn = db()
    tenant_cur = tenant_conn.cursor()
    tenant_id = import_provenance.resolve_tenant_for_user_psycopg2(tenant_cur, args.user)
    tenant_conn.close()
    if tenant_id is None:
        import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
            db, tenant_id=None, initiated_by_user_id=None, import_type=import_type)
        import_provenance.record_tenant_resolution_failure_psycopg2(
            db, import_run_id, args.user, "Users.TenantID is NULL or UserID not found")
        print(f"UserID {args.user}: TenantID could not be resolved -- aborting.")
        sys.exit(1)

    # Check the cooldown before any external API call. Nothing is
    # imported if this stops the run, so no ImportRun is created here.
    guard_conn = db()
    eligible, info = check_cooldown(guard_conn, args.user)
    guard_conn.close()
    if not eligible and not args.force:
        print(f"[SKIP] {info['reason']}: papers={info.get('papers', 0)}, "
              f"last_synced_at={info.get('last_synced_at')}, "
              f"cooldown_until={info.get('cooldown_until')}")
        print("[SKIP] Pass --force to override.")
        sys.exit(0)
    if args.force and info.get('reason') == 'in_cooldown':
        print(f"[FORCE] Overriding cooldown — papers already stored: "
              f"{info.get('papers', 0)}")

    # Phase 3.2, Slice 5: ImportRun created now that there is real work to
    # do. Everything from here on is wrapped so ANY exception -- including
    # KeyboardInterrupt -- marks it FAILED instead of leaving it stuck at
    # RUNNING, same as scholar.py.
    config_snapshot = {
        "script": "orcid",
        "mode": "orcid_lookup" if args.orcid else "openalex_author_id",
        "user": args.user,
        "strict": args.strict,
        "run_token": args.run_token,
    }
    import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
        db, tenant_id=tenant_id, initiated_by_user_id=None,
        import_type=import_type, config_snapshot=config_snapshot)

    try:
        if args.orcid:
            orcid_norm = normalize_orcid(args.orcid)
            print(f"ORCID: {orcid_norm}{'  [STRICT]' if args.strict else ''}")
            works = fetch_works_by_orcid(orcid_norm, strict=args.strict)
            mode_sync(works, args.user, "orcid_lookup", orcid=orcid_norm,
                      tenant_id=tenant_id, import_run_id=import_run_id)
        else:  # args.openalex_id
            aid = args.openalex_id.strip()
            print(f"OpenAlex: {aid}")
            works = openalex_works_by_author_id(aid)
            full_aid = aid if aid.startswith("A") else "A" + aid.lstrip("A")
            mode_sync(works, args.user, "openalex_author_id", openalex_author_id=full_aid,
                      tenant_id=tenant_id, import_run_id=import_run_id)

        import_provenance.close_import_run_with_aggregate_counts_psycopg2(
            db, import_run_id, 'COMPLETED')
    except BaseException as exc:
        summary = f"{type(exc).__name__}: {exc}"[:500]
        try:
            import_provenance.close_import_run_with_aggregate_counts_psycopg2(
                db, import_run_id, 'FAILED', error_summary=summary)
        except Exception as close_exc:
            print(f"  WARNING: failed to close ImportRun {import_run_id} "
                  f"as FAILED: {type(close_exc).__name__}: {close_exc}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
