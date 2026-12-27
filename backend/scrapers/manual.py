import os
import sys
import time
import io
import re
import argparse
from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import Json

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
except Exception:
    pass

load_dotenv()
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "noreply@example.com")
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY")


RESEARCHERS = {
    24: {
        "name": "Elturabi Osman Ahmed Habib",
        "lastname_validators": ["habib"],
        "papers": [
            {"title": "Sustainable Learning of Computer Programming Languages Using Mind Mapping",
             "year": 2023, "journal": "Intelligent Automation and Soft Computing"},
            {"title": "Multi-Class Skin Cancer Detection and Classification Using Hybrid Features Extraction Techniques",
             "year": 2020, "journal": "Journal of Medical Imaging and Health Informatics"},
        ],
    },
    47: {
        "name": "Reem Aljoufi",
        "lastname_validators": ["aljoufi", "joufi"],
        "papers": [
            {"title": "Multi-task Learning for Intrusion Detection and Analysis of Computer Network Traffic", "year": 2021},
            {"title": "MPKMS: A Matrix-based Pairwise Key Management Scheme for Wireless Sensor Networks", "year": 2014},
        ],
    },
    61: {
        "name": "Abdulaziz Alomari",
        "lastname_validators": ["alomari", "omari"],
        "papers": [
            {"title": "Determinants of Medical Internet of Things Adoption in Healthcare and the Role of Demographic Factors Incorporating Modified UTAUT",
             "year": 2023, "doi": "10.14569/IJACSA.2023.0140703",
             "journal": "International Journal of Advanced Computer Science and Applications"},
            {"title": "Knowledge and Perceptions of Hospital Care Staff towards Medical Internet of Things and the Role of Awareness Videos: A Quasi Experimental Study",
             "year": 2023, "doi": "10.4236/ait.2023.134007",
             "journal": "Advances in Internet of Things"},
            {"title": "Influences and Barriers in the Kingdom of Saudi Arabia Affecting Technology Adoption in Healthcare: A Review Paper",
             "year": 2023, "doi": "10.22937/IJCSNS.2023.23.6.7",
             "journal": "International Journal of Computer Science and Network Security"},
            {"title": "Defining the Scope of the Internet of Things with a Particular Focus on Medical Internet of Things",
             "year": 2023,
             "journal": "International Journal of Computer Science and Network Security"},
        ],
    },
    85: {
        "name": "Mohammed Alzahrani (Khadran)",
        "lastname_validators": ["alzahrani", "zahrani"],
        "papers": [
            {"title": "Smart Scholarship Approval System by Using Blockchain and Sentiment Analysis", "year": 2026},
            {"title": "Survey on Multi-Task Learning in Smart Transportation", "year": 2024},
        ],
    },
    86: {
        "name": "Mohammed A Al Qurashi",
        "lastname_validators": ["qurashi", "alqurashi"],
        "papers": [
            {"title": "Energy-Efficient Multi-Factor Authentication for IIoT Devices Using Blockchain Technology", "year": 2026},
            {"title": "Digital Forensics in Cybersecurity: Roles, Responsibilities, and Strategies", "year": 2024},
            {"title": "Harnessing Privacy-Preserving Federated Learning with Blockchain for Secure IoMT Applications in Smart Healthcare Systems", "year": 2024},
            {"title": "Securing Hypervisors in Cloud Computing Environments against Malware Injection", "year": 2023},
            {"title": "Security Tradeoff in Network Virtualization and Their Countermeasures", "year": 2023},
            {"title": "Comparative Analysis of the Use of Pre-Trained Models to Profile Authors Ages and Genders", "year": 2022},
            {"title": "An architecture for resilient intrusion detection in ad-hoc networks", "year": 2020},
            {"title": "An Architecture for Resilient Intrusion Detection in IoT Networks", "year": 2020},
            {"title": "Efficient Intrusion Detection in Ad-Hoc Networks", "year": 2019},
        ],
    },
    99: {
        "name": "Mumdouh Mirghani Mohamed Hassan",
        "lastname_validators": ["mumdouh", "mamdouh", "hassan"],
        "papers": [
            {"title": "Using GIS to Find the Best Safe Route between Khartoum and Arqin-Crossing", "year": 2023},
            {"title": "Smart Sensors and Intelligent Systems: Applications in Engineering Monitoring", "year": 2024},
            {"title": "Investigating the Effects of Organizational E-Portals on Customer Satisfaction", "year": 2022},
            {"title": "Using Online Appraising Performance during Covid 19", "year": 2022},
            {"title": "Using Intelligent Transportation Systems the Modern Traffic Safety on the Highway in the Sudan", "year": 2019},
            {"title": "The Internet of Things (IoT) and its Application Domains", "year": 2019},
            {"title": "The Internet-of-Things (IoT) Security: A Technological Perspective and Review", "year": 2019},
        ],
    },
}


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from litrix_db import db
from analytics import import_provenance
import book_part_exclusion
import crossref_dates
import author_linking
from author_linking import link_blocked
# Phase 3.6, Slice 3: affiliation_verifier is deliberately NOT imported
# here at module level -- see _maybe_verify_created_or_updated_papers()'s
# own docstring for why it is imported lazily, inside that function, with
# both ImportError and SystemExit caught around the import itself.

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'citations'))
from openalex_client import OpenAlexClient

# No search_budget: this is a tiny one-off manual backfill for ~6 named
# researchers (RESEARCHERS dict above), a handful of papers each -- the
# original had no cap either, and there is no batch-loop lockout risk here.
_oa_client = OpenAlexClient(contact_email=CONTACT_EMAIL, api_key=OPENALEX_API_KEY)


class TenantResolutionError(Exception):
    """Raised by upsert_paper() when a user's TenantID cannot be resolved --
    never silently inserts a NULL TenantID into ResearchPaper. Phase 3.2,
    Slice 6 (self-contained copy of orcid.py's own Slice 5 class -- Slice
    6's rules keep manual.py independent of orcid.py, same as before this
    slice)."""


# Phase 3.2, Slice 6: per-process cache, same reasoning as orcid.py's own
# _tenant_cache (Slice 5) -- keyed by user_id, a None result cached too.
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


def title_jaccard(a, b):
    ta = set(normalize_title(a).split())
    tb = set(normalize_title(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def has_lastname_match(authorships, lastnames):
    text = ' '.join(
        (a.get("author", {}).get("display_name") or '').lower()
        for a in (authorships or [])
    )
    text = ''.join(c if c.isalpha() else ' ' for c in text)
    return any(ln.lower() in text for ln in lastnames)


def openalex_by_doi(doi):
    if not doi:
        return None
    return _oa_client.lookup_by_doi(doi)


def openalex_search_paper(title, expected_year, lastnames):
    n_target = normalize_title(title)
    if len(n_target) < 15:
        return None
    data = _oa_client.search_by_title(title, per_page=10)
    if not data:
        return None
    best = None
    best_score = 0.0
    for w in (data.get("results") or []):
        oa_title = w.get("title") or ""
        jac = title_jaccard(title, oa_title)
        n_oa = normalize_title(oa_title)
        title_ok = (n_oa == n_target) or (jac >= 0.65)
        if not title_ok:
            continue
        oa_year = w.get("publication_year") or 0
        if expected_year and abs(oa_year - expected_year) > 2:
            continue
        if not has_lastname_match(w.get("authorships"), lastnames):
            continue
        if jac > best_score:
            best_score = jac
            best = w
    return best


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


def upsert_paper(cur, p_meta, user_id, oa=None, *, tenant_id=None, import_run_id=None,
                  source_record_id=None):
    """Insert-or-enrich one paper from RESEARCHERS' hardcoded config,
    optionally enriched by an OpenAlex match (oa).

    Phase 3.2, Slice 6: tenant_id/import_run_id/source_record_id are
    OPTIONAL keyword-only args, same hybrid pattern as orcid.py's Slice 5
    upsert_work(). TenantID correctness is unconditional: if tenant_id
    isn't given, it's resolved here from Users.TenantID (cached per
    user_id) and, if still None, this raises TenantResolutionError --
    never inserts a NULL TenantID. Provenance is written ONLY when
    import_run_id is given. (Verified, Slice 6 report: no caller of this
    function exists outside manual.py itself, so there is no out-of-
    scope-caller concern here the way Slice 5 had for orcid.py.)

    Per-field SourceProvider mapping (Slice 6 decision):
      Title     -> always 'Manual' (always from the RESEARCHERS config,
                   even when oa matched -- the config's title string is
                   literally what's inserted/looked-up, never oa's own
                   title text)
      PubYear   -> 'OpenAlex' if oa had a publication_year, else 'Manual'
                   (the config's own year)
      DOI       -> 'OpenAlex' if oa had a doi, else 'Manual' (the
                   config's own doi, when present -- Slice 6 ADDS this
                   fallback: before this slice, DOI only ever came from
                   oa whenever oa was truthy, silently dropping a
                   config-supplied doi hint when oa matched but had no
                   DOI of its own -- see this slice's report)
      JournalID -> 'OpenAlex' if oa's own source resolved a journal
                   name, else 'Manual' (the config's own journal, when
                   present)
    --manual mode (oa is always None) -> every field 'Manual', unchanged.
    """
    title = p_meta["title"].strip()
    norm = normalize_title(title)

    if tenant_id is None:
        tenant_id = _resolve_tenant_cached(cur, user_id)
    if tenant_id is None:
        raise TenantResolutionError(
            f"UserID {user_id}: TenantID could not be resolved -- refusing "
            f"to insert/update ResearchPaper with a NULL tenant."
        )

    cur.execute(
        'SELECT "PaperID", "DOI", "JournalID" FROM "ResearchPaper" '
        'WHERE "NormalizedTitle" = %s OR LOWER("Title") = LOWER(%s) LIMIT 1',
        (norm, title),
    )
    row = cur.fetchone()

    pub_year_source = doi_source = journal_source = 'Manual'
    if oa:
        oa_doi = (oa.get("doi") or "").replace("https://doi.org/", "").lower() or None
        oa_pub_year = oa.get("publication_year")
        cited = oa.get("cited_by_count") or 0
        primary_loc = oa.get("primary_location") or {}
        source = primary_loc.get("source") or {}
        issn = source.get("issn_l")
        oa_journal_name = source.get("display_name")
        authors_str = ", ".join(
            (a.get("author", {}).get("display_name") or "")
            for a in (oa.get("authorships") or [])
        )

        if oa_doi:
            doi = oa_doi
            doi_source = 'OpenAlex'
        else:
            doi = p_meta.get("doi")
            doi_source = 'Manual'

        if oa_pub_year:
            pub_year = oa_pub_year
            pub_year_source = 'OpenAlex'
        else:
            pub_year = p_meta.get("year")
            pub_year_source = 'Manual'

        if oa_journal_name:
            journal_name = oa_journal_name
            journal_source = 'OpenAlex'
        else:
            journal_name = p_meta.get("journal")
            journal_source = 'Manual'
    else:
        doi = p_meta.get("doi")
        pub_year = p_meta.get("year")
        cited = 0
        issn = None
        journal_name = p_meta.get("journal")
        authors_str = ""

    # Phase 3.2, Slice 6 fix: DOI ownership guard -- before using ANY doi
    # (oa's own, or the config fallback), check whether another
    # ResearchPaper already owns it, same query scholar.py's own
    # enrichment path uses (Slice 2) to avoid a UniqueViolation on
    # uq_paper_doi_normalized. `row` is already known at this point (the
    # lookup above), so this one check covers BOTH the existing-row
    # (UPDATE) case -- excluding the row's own PaperID, so a paper never
    # conflicts with its own already-stored doi -- and the new-paper
    # (INSERT) case, where no PaperID exists yet to exclude. If owned
    # elsewhere: drop it (doi = None) -- the paper itself is still
    # inserted/linked, just without a DOI, and no DOI provenance row is
    # written (gated by `if doi:` below either way).
    if doi:
        existing_paper_id = row[0] if row else None
        if existing_paper_id is not None:
            cur.execute(
                'SELECT "PaperID" FROM "ResearchPaper" WHERE LOWER("DOI") = %s AND "PaperID" <> %s',
                (doi.lower(), existing_paper_id),
            )
        else:
            cur.execute('SELECT "PaperID" FROM "ResearchPaper" WHERE LOWER("DOI") = %s', (doi.lower(),))
        owner = cur.fetchone()
        if owner:
            print(f"    DOI {doi} already belongs to PaperID {owner[0]} -- dropping it for this paper.")
            doi = None

    raw_log = {
        "title": title, "authors": authors_str,
        "publication": journal_name, "year": pub_year,
        "doi": doi, "issn_l": issn,
        "cited_by_count": cited,
    }
    provider_by_field = {
        'Title': 'Manual',
        'PubYear': pub_year_source,
        'DOI': doi_source,
        'JournalID': journal_source,
    }

    if row:
        paper_id, existing_doi, existing_journal = row
        jid = existing_journal or find_journal_id(cur, issn, journal_name)
        cur.execute('''
            UPDATE "ResearchPaper"
            SET "DOI"       = COALESCE("DOI", %s),
                "JournalID" = COALESCE("JournalID", %s),
                "RawData_Log" = jsonb_set(
                    COALESCE("RawData_Log", '{}'::jsonb),
                    '{cited_by_count}', to_jsonb(%s::int)
                )
            WHERE "PaperID" = %s
        ''', (doi, jid, cited, paper_id))

        # Phase 3.2, Slice 6 fix: "actually filled" rule -- same as
        # Slice 5 -- UPDATED only when a field was empty BEFORE and a
        # real value is supplied NOW. Replaces the old 'enriched' flag,
        # which fired on (doi or jid) being merely truthy even when
        # COALESCE kept the EXISTING value unchanged.
        operation_type = 'SKIPPED'
        provenance_fields = {}
        if not existing_doi and doi:
            provenance_fields['DOI'] = doi
            operation_type = 'UPDATED'
        if not existing_journal and jid:
            provenance_fields['JournalID'] = jid
            operation_type = 'UPDATED'

        if import_run_id is not None:
            import_provenance.record_outcome_psycopg2(
                cur, import_run_id, tenant_id, user_id, paper_id,
                source_record_id, operation_type, provenance_fields,
                source_provider='Manual', provider_by_field=provider_by_field,
            )
        status = 'existing' if operation_type == 'SKIPPED' else 'enriched'
        return paper_id, status

    jid = find_journal_id(cur, issn, journal_name)
    # Legacy "Source" column -- semantics unchanged by Slice 6.
    src = 'OpenAlex' if oa else 'Manual'
    pub_year, provider_by_field['PubYear'] = crossref_dates.year_for_new_paper(doi, pub_year, pub_year_source)
    try:
        cur.execute('SAVEPOINT sp_paper')
        cur.execute('''
            INSERT INTO "ResearchPaper" (
                "TenantID", "Title", "NormalizedTitle", "PubYear", "DOI", "JournalID",
                "Source", "RawData_Log", "ScrapedAt", "IsVerified"
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), TRUE)
            RETURNING "PaperID"
        ''', (tenant_id, title, norm, pub_year, doi, jid, src, Json(raw_log)))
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
            # Phase 3.2, Slice 6 decision: raise instead of silently
            # returning (None, 'existing') -- same reasoning as Slice 5's
            # identical fallback. The caller's own SAVEPOINT/except
            # wrapper rolls back, records FAILED, and continues.
            raise RuntimeError(
                f"UniqueViolation on insert, no existing row found by title: {e}")
        paper_id = r[0]
        if import_run_id is not None:
            import_provenance.record_outcome_psycopg2(
                cur, import_run_id, tenant_id, user_id, paper_id,
                source_record_id, 'SKIPPED', {}, source_provider='Manual',
            )
        return paper_id, 'existing'
    else:
        # Phase 3.2, Slice 6 fix: the CREATED provenance write lives in
        # this try/except's `else` clause -- same reasoning as Slice 5's
        # fix 2 (reached only on genuine INSERT success, outside the
        # `except psycopg2.errors.UniqueViolation` handler's scope, so a
        # failure while recording can never be misread as a duplicate
        # paper or attempt ROLLBACK TO an already-released savepoint).
        if import_run_id is not None:
            provenance_fields = {}
            if title:
                provenance_fields['Title'] = title
            if pub_year:
                provenance_fields['PubYear'] = pub_year
            if doi:
                provenance_fields['DOI'] = doi
            if jid:
                provenance_fields['JournalID'] = jid
            import_provenance.record_outcome_psycopg2(
                cur, import_run_id, tenant_id, user_id, paper_id,
                source_record_id, 'CREATED', provenance_fields,
                source_provider='Manual', provider_by_field=provider_by_field,
            )
        return paper_id, 'new'


def link_author(cur, user_id, paper_id, name_raw):
    blocked = link_blocked(cur, paper_id, user_id)
    if blocked:
        print(f"    not linked ({blocked}): PaperID {paper_id}")
        return
    cur.execute('''
        INSERT INTO "Authors" (
            "UserID", "PaperID", "AuthorOrder",
            "IsCorrespondingAuthor", "MappingConfidence", "MappingCriteria",
            "AuthorNameRaw", "Is_Verified"
        )
        VALUES (%s, %s, 1, FALSE, 1.0, 'manual_profile', %s, TRUE)
        ON CONFLICT ("UserID", "PaperID") DO NOTHING
    ''', (user_id, paper_id, name_raw or ''))


def process_researcher(conn, uid, info, manual=False, tenant_id=None, import_run_id=None,
                        seen_source_record_ids=None):
    """Phase 3.2, Slice 6: tenant_id/import_run_id wire this into
    ImportRun/PaperImportRecord/PaperFieldProvenance. seen_source_record_ids
    is the WHOLE RUN's in-run dedup set (shared across every researcher a
    batch invocation processes), not just this one researcher's -- same
    reasoning as Slices 2/3/5's own seen_source_record_ids.

    Per-paper SAVEPOINT sp_article now wraps the OpenAlex lookup itself
    too, not just the DB write: on ANY exception (including the lookup
    raising), ROLLBACK TO SAVEPOINT undoes whatever this one paper did,
    a FAILED record is written independently, and the loop continues to
    the next paper -- fixes the pre-Slice-6 bug where a single OpenAlex
    hiccup crashed the whole script and lost every paper already
    upserted for the CURRENT researcher (nothing had been committed yet;
    the per-researcher commit only happens once, at the end). Only
    BaseException (e.g. KeyboardInterrupt) escapes this and propagates to
    the caller's own outer try/except, which closes the WHOLE run FAILED
    -- consistent with "keep the per-researcher commit": a crash mid-
    researcher loses that researcher's not-yet-committed papers too (none
    of them were committed yet either), but any EARLIER, already-
    committed researchers in a batch run keep their own work.
    """
    if seen_source_record_ids is None:
        seen_source_record_ids = set()
    cur = conn.cursor()
    cur.execute('SELECT "FullName_Ar" FROM "Users" WHERE "UserID" = %s', (uid,))
    row = cur.fetchone()
    if not row:
        print(f"  UID {uid} not found")
        cur.close()
        # Phase 3.2, Slice 6: raise instead of a silent return -- same
        # reasoning as orcid.py's Slice 5 mode_sync fix. In practice this
        # is now unreachable via main()'s two call sites (both pre-
        # resolve/validate the tenant, which already requires the user to
        # exist, before ever calling this function) -- kept as a
        # defensive guard against a race/deletion between that check and
        # here, same spirit as scholar.py's analogous "resolved earlier,
        # now missing" RuntimeError.
        raise RuntimeError(f"UID {uid} not found at process_researcher stage "
                            f"(resolved earlier, now missing -- race or deletion)")
    print(f"\n{'='*60}")
    print(f"UID={uid}  {row[0]}  ({info['name']})")
    print(f"{'='*60}")

    n_oa = n_manual = n_existing = n_failed = n_duplicate_in_run = 0
    for p in info["papers"]:
        title = p["title"]
        norm = normalize_title(title)
        print(f"\n  • {title[:75]}")

        cur.execute('SAVEPOINT sp_article')
        source_record_id = None
        try:
            if manual:
                oa = None
                print(f"    manual mode")
            else:
                time.sleep(0.3)
                if p.get("doi"):
                    oa = openalex_by_doi(p["doi"])
                else:
                    oa = openalex_search_paper(title, p.get("year"), info["lastname_validators"])
                if oa:
                    doi_preview = (oa.get('doi') or '').replace('https://doi.org/', '')
                    print(f"    OpenAlex: DOI={doi_preview}, cites={oa.get('cited_by_count') or 0}")
                else:
                    print(f"    no match — using manual metadata")

            # SourceRecordID (Slice 6 decision): doi:<doi> -> openalex:<work_id>
            # -> manual:<uid>:<normalized title>. The doi tier uses
            # whichever doi upsert_paper() will actually end up using --
            # oa's own doi when it has one, else the config's own "doi"
            # key (same fallback upsert_paper() applies) -- not JUST
            # oa's doi, so a config-supplied doi hint (e.g. UID 61's
            # papers) still gets a stable, precise SourceRecordID even
            # when oa is None or has no doi of its own.
            effective_doi = (oa.get('doi') or '').replace('https://doi.org/', '').lower() if oa else ''
            if not effective_doi:
                effective_doi = (p.get('doi') or '').lower()
            oa_work_id = ((oa.get('id') or '').replace('https://openalex.org/', '')
                          if oa else None) or None
            if effective_doi:
                source_record_id = f"doi:{effective_doi}"
            elif oa_work_id:
                source_record_id = f"openalex:{oa_work_id}"
            else:
                source_record_id = f"manual:{uid}:{norm}"

            if source_record_id in seen_source_record_ids:
                n_duplicate_in_run += 1
                print(f"    duplicate in run, skipped (no record): {source_record_id}")
                cur.execute('ROLLBACK TO SAVEPOINT sp_article')
                continue
            seen_source_record_ids.add(source_record_id)

            paper_id, status = upsert_paper(
                cur, p, uid, oa, tenant_id=tenant_id,
                import_run_id=import_run_id, source_record_id=source_record_id,
            )
            if not paper_id:
                print(f"    insert failed")
                cur.execute('ROLLBACK TO SAVEPOINT sp_article')
                continue

            # The book rules look at a new paper only.
            review = book_part_exclusion.apply_to_new_paper(
                cur, paper_id, uid, oa.get('type') if oa else None) if status == 'new' else None
            if review:
                author_linking.lock_for_link_review(cur, paper_id, 'manual_profile')
                author_linking.enqueue(cur, paper_id, uid, review)
            else:
                link_author(cur, uid, paper_id, info["name"])
            cur.execute('RELEASE SAVEPOINT sp_article')

            if status == 'new':
                if oa: n_oa += 1
                else:  n_manual += 1
                print(f"    + PaperID={paper_id}  ({'OpenAlex' if oa else 'Manual'})")
            else:
                n_existing += 1
                print(f"    ↺ PaperID={paper_id}  ({status})")
        except Exception as e:
            try:
                cur.execute('ROLLBACK TO SAVEPOINT sp_article')
            except psycopg2.Error:
                raise e
            n_failed += 1
            print(f"    error: {e}")
            if import_run_id is not None:
                try:
                    import_provenance.record_failure_independently_psycopg2(
                        db, import_run_id, tenant_id, uid,
                        source_record_id or f"manual:{uid}:{norm}",
                        'FAILED', f"{type(e).__name__}: {e}"[:500],
                    )
                except Exception as record_exc:
                    print(f"    WARNING: failed to record FAILED for {source_record_id}: "
                          f"{type(record_exc).__name__}: {record_exc}", file=sys.stderr)

    conn.commit()
    cur.close()
    print(f"\n  Summary: {n_oa} new (OpenAlex), {n_manual} new (manual), {n_existing} existing, "
          f"{n_failed} failed, {n_duplicate_in_run} duplicate in run")


def _maybe_verify_created_or_updated_papers(import_run_id):
    """Phase 3.6, Slice 3: runs affiliation_verifier.cmd_verify() IN-PROCESS
    (never a subprocess -- manual.py already runs as its own standalone
    process, whether invoked directly from the CLI or via accounts/
    sync_views.py's trigger_sync; there is no Django-side wrapper able to
    run the verifier after it exits the way _run_scraper() does for
    scholar.py/orcid.py), scoped to exactly this run's own ImportRunID via
    the Phase 3.6 Slice 1 --import-run selector, and ONLY if this run
    actually created or updated at least one paper -- a run that touched
    nothing (every paper already existed, unchanged) has nothing new for
    the verifier to look at. Uses a fresh connection, entirely independent
    of manual.py's own main `conn` (which may still be open/in use by the
    caller) -- the exact same connection-per-call shape affiliation_verifier.
    main() itself uses. Never raises -- a verification failure must never
    be mistaken for a failure of the scrape run that already completed.

    affiliation_verifier is imported LAZILY, here, rather than at module
    level -- it runs module-level DB-config-loading code at import time
    (see its own module docstring on keeping a Django-settings-aware
    variant) that can call sys.exit() (raising SystemExit, NOT a plain
    Exception) if that config is missing/invalid in whatever environment
    manual.py happens to run in. manual.py must keep working -- and this
    run must still be reported as the success it is -- even when the
    verifier can't even be imported, so SystemExit is caught explicitly
    alongside Exception/ImportError, logged, and skipped."""
    try:
        import affiliation_verifier
    except (ImportError, SystemExit) as exc:
        print(f"[verify] ImportRun {import_run_id}: affiliation_verifier could "
              f"not be imported, skipping verification: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return

    check_conn = db()
    try:
        check_cur = check_conn.cursor()
        check_cur.execute(
            'SELECT COUNT(*) FROM "PaperImportRecord" '
            'WHERE "ImportRunID" = %s AND "OperationType" IN (\'CREATED\', \'UPDATED\')',
            (import_run_id,),
        )
        touched_count = check_cur.fetchone()[0]
    except Exception as exc:
        print(f"[verify] ImportRun {import_run_id}: could not check for "
              f"created/updated papers, skipping verification: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return
    finally:
        check_conn.close()

    if touched_count == 0:
        print(f"[verify] ImportRun {import_run_id}: nothing created/updated -- "
              f"skipping affiliation verification.")
        return

    print(f"[verify] ImportRun {import_run_id}: {touched_count} paper(s) "
          f"created/updated -- running affiliation verification...")
    try:
        verify_conn = psycopg2.connect(connect_timeout=15, **affiliation_verifier.DB_KWARGS)
    except Exception as exc:
        print(f"[verify] ImportRun {import_run_id}: could not connect for "
              f"verification: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    try:
        verify_args = argparse.Namespace(
            tier=None, source=None, limit=None, resume=True, re_verify=False,
            retry_pending=False, years=None, user=None, department=None,
            attributed=False, all_years=False, only_status=None,
            include_manual_review=False, skip_current_revision=False,
            import_run=import_run_id, paper_id=None, apply=True, mode='strict',
        )
        affiliation_verifier.cmd_verify(verify_conn, verify_args)
    except Exception as exc:
        print(f"[verify] ImportRun {import_run_id}: verification failed: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        verify_conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", type=int, default=None)
    ap.add_argument("--manual", action="store_true")
    # Phase 3.2, Slice 6 fix: documented no-op -- manual.py has no
    # cooldown gate to bypass (unlike scholar.py/orcid.py), but
    # sync_views.py's trigger_sync() always appends --force when the
    # caller requests a forced sync, for ANY source including 'manual'.
    # Without this, argparse rejected it as unrecognized and exited 2,
    # so a forced manual-source sync from the production UI always
    # crashed. Accepted and ignored.
    ap.add_argument("--force", action="store_true",
                    help="No-op -- manual.py has no cooldown gate. Accepted "
                         "so the sync UI's force-sync doesn't crash.")
    # Phase 3.6, Slice 3: same no-op-acceptance reasoning as --force above --
    # accounts/sync_views.py's trigger_sync() appends --run-token uniformly
    # to every source's args, including 'manual'. manual.py doesn't need it
    # (it verifies itself in-process using its own import_run_id, never a
    # lookup by token -- see --run-token's docstring in orcid.py/scholar.py
    # for why THEY need one and this script doesn't), but must still accept
    # it so a Django-triggered manual sync doesn't crash with "unrecognized
    # arguments".
    ap.add_argument("--run-token", dest="run_token", default=None,
                    help="No-op here -- accepted so the sync UI's trigger "
                         "doesn't crash. See module comment.")
    args = ap.parse_args()

    if args.uid is not None and args.uid not in RESEARCHERS:
        print(f"UID {args.uid} not in config. Available: {list(RESEARCHERS.keys())}")
        # Phase 3.2, Slice 6: behavior change -- this used to be a plain
        # `return` (exit 0), which made the production sync button
        # (trigger_sync, source='manual', args=['--uid', <id>]) report
        # SUCCESS for a run that did nothing at all. No ImportRun is
        # created for this case either (nothing was attempted).
        sys.exit(1)

    import_type = 'MANUAL_SCRAPE'

    # Phase 3.2, Slice 6: resolve TenantID FIRST for --uid mode, before
    # any OpenAlex call -- NULL tenant or missing user -> ImportRun
    # FAILED, exit 1 (same as orcid.py's single-subject rule). Batch mode
    # (no --uid) resolves/validates per researcher INSIDE the loop
    # instead -- one bad researcher must not abort the rest.
    run_tenant_id = None
    if args.uid is not None:
        tenant_conn = db()
        tenant_cur = tenant_conn.cursor()
        run_tenant_id = import_provenance.resolve_tenant_for_user_psycopg2(tenant_cur, args.uid)
        tenant_conn.close()
        if run_tenant_id is None:
            failed_run_id = import_provenance.create_and_commit_import_run_psycopg2(
                db, tenant_id=None, initiated_by_user_id=None, import_type=import_type)
            import_provenance.record_tenant_resolution_failure_psycopg2(
                db, failed_run_id, args.uid, "Users.TenantID is NULL or UserID not found")
            print(f"UID {args.uid}: TenantID could not be resolved -- aborting.")
            sys.exit(1)

    config_snapshot = {
        "script": "manual",
        # Phase 3.6, Slice 3: 'user' is the unified key name orcid.py/
        # scholar.py also use. 'uid' is KEPT alongside it, unchanged, for
        # backward compatibility with any existing ConfigurationSnapshot
        # reader/report that still looks for manual.py's original key.
        "user": args.uid,
        "uid": args.uid,
        "manual_mode": bool(args.manual),
    }
    import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
        db, tenant_id=run_tenant_id, initiated_by_user_id=None,
        import_type=import_type, config_snapshot=config_snapshot)

    conn = db()
    # Run-level error list (NULL-tenant skips in batch mode) -- joined
    # into ImportRun.ErrorSummary at close. Separate from per-paper
    # FAILED PaperImportRecord rows.
    errors = []
    # In-run dedup across the WHOLE run (all researchers in batch mode) --
    # same reasoning as Slices 2/3/5's own seen_source_record_ids.
    seen_source_record_ids = set()

    try:
        if args.uid is not None:
            process_researcher(conn, args.uid, RESEARCHERS[args.uid], args.manual,
                                tenant_id=run_tenant_id, import_run_id=import_run_id,
                                seen_source_record_ids=seen_source_record_ids)
        else:
            for uid, info in RESEARCHERS.items():
                tcur = conn.cursor()
                researcher_tenant = import_provenance.resolve_tenant_for_user_psycopg2(tcur, uid)
                tcur.close()
                if researcher_tenant is None:
                    # Phase 3.2, Slice 6: never insert a NULL TenantID --
                    # skip BEFORE any OpenAlex call for them.
                    errors.append(f"UID {uid}: TenantID is NULL or user not found")
                    print(f"[skip] UID {uid} ({info['name']}) — TenantID is NULL")
                    continue
                process_researcher(conn, uid, info, args.manual,
                                    tenant_id=researcher_tenant, import_run_id=import_run_id,
                                    seen_source_record_ids=seen_source_record_ids)

        import_provenance.close_import_run_with_aggregate_counts_psycopg2(
            db, import_run_id, 'COMPLETED',
            error_summary=('; '.join(errors) if errors else None),
            had_run_level_errors=bool(errors),
        )
    except BaseException as exc:
        summary = f"{type(exc).__name__}: {exc}"[:500]
        if errors:
            summary = '; '.join(errors) + ' | ' + summary
        try:
            import_provenance.close_import_run_with_aggregate_counts_psycopg2(
                db, import_run_id, 'FAILED', error_summary=summary,
                had_run_level_errors=bool(errors),
            )
        except Exception as close_exc:
            print(f"  WARNING: failed to close ImportRun {import_run_id} "
                  f"as FAILED: {type(close_exc).__name__}: {close_exc}", file=sys.stderr)
        raise
    finally:
        conn.close()

    # Phase 3.6, Slice 3: deliberately OUTSIDE the try/except above -- the
    # run is already recorded as COMPLETED at this point (the try block
    # re-raises on any failure, so this line is unreachable otherwise), so
    # a problem during verification itself must never retroactively flip
    # that already-correct status to FAILED. See
    # _maybe_verify_created_or_updated_papers()'s own docstring for why
    # this is in-process, scoped by import_run_id directly (no --run-token
    # lookup needed here).
    _maybe_verify_created_or_updated_papers(import_run_id)

    print("\nDone")


if __name__ == "__main__":
    main()
