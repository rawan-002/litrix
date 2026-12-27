import os
import sys
import time
import io
import re
from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import Json

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True)
except Exception:
    pass

load_dotenv()
SERP_KEY = os.getenv("SERP_API_KEY")
if not SERP_KEY:
    print("Missing SERP_API_KEY")
    sys.exit(1)
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "noreply@example.com")
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY")


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from litrix_db import db
from analytics import import_provenance
import author_linking
import book_part_exclusion
import crossref_dates
from non_paper_filter import classify_non_paper_title, non_paper_type, print_skipped, skipped_line
from preprint_filter import should_auto_exclude_preprint, preprint_doi_needs_review
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'citations'))
from openalex_client import OpenAlexClient
from serpapi_client import SerpApiClient

# One client, reused for the whole run (one researcher's articles) --
# search_by_title() is paid (OpenAlex title SEARCH), capped here the same
# way citations/refresh_hybrid.py caps its own: so a single researcher sync
# can never silently burn an unbounded chunk of the $1/day OpenAlex budget.
# DOI lookups elsewhere in the pipeline (not used by this script) stay free.
_oa_client = OpenAlexClient(contact_email=CONTACT_EMAIL, api_key=OPENALEX_API_KEY, search_budget=300)
_serp_client = SerpApiClient(SERP_KEY)


def normalize_title(t):
    return ''.join(c for c in (t or '').lower() if c.isalnum() or c.isspace()).strip()


def normalize_issn(issn):
    if not issn:
        return None
    return ''.join(c for c in str(issn).upper() if c.isalnum())


def extract_lastnames(authors_str):
    if not authors_str:
        return set()
    out = set()
    for chunk in authors_str.split(','):
        tokens = chunk.strip().split()
        if not tokens:
            continue
        last = ''.join(c for c in tokens[-1].lower() if c.isalpha())
        if len(last) >= 4:
            out.add(last)
    return out


class ScholarFetchError(Exception):
    """Scholar could not be read, which is not the same as an empty profile.
    for_everyone: no other researcher can be read either (no searches left,
    invalid key, account disabled, hourly limit)."""

    def __init__(self, reason, for_everyone=False):
        super().__init__(reason)
        self.for_everyone = for_everyone


NO_RESULTS = re.compile(r"hasn.t returned any results", re.I)
FOR_EVERYONE = re.compile(
    r"out of searches|no searches left|searches.{0,40}exhausted"
    r"|(invalid|missing|incorrect|wrong).{0,20}api.?key|unauthorized"
    r"|account.{0,40}(disabled|suspended|deactivated|blocked|inactive|not active|deleted)"
    r"|(exceed|hourly).{0,60}(limit|throughput|searches)", re.I)


def check_searches_left():
    """Print the SerpAPI searches left (a free call). Raises ScholarFetchError
    at 0. When the check itself fails, the run goes on."""
    try:
        left = _serp_client.searches_left()
    except Exception as e:
        print(f"[warning] Could not read the remaining SerpAPI searches ({_clean(e)}). Continuing.")
        return
    print(f"SerpAPI searches left: {left}")
    if left <= 0:
        raise ScholarFetchError("No SerpAPI searches are left on the account.", for_everyone=True)


def _clean(text):
    return str(text).replace(SERP_KEY, '***').strip()[:300]


def serp_page(scholar_id, start, sort=None):
    """(articles, raw answer) of one page. No articles means that Scholar has
    none here; raw['error'] is then set when Google said so itself. Raises
    ScholarFetchError when the page could not be read."""
    problem = None
    for _ in range(5):
        try:
            params = {
                "engine": "google_scholar_author",
                "author_id": scholar_id,
                "num": 100,
                "start": start,
            }
            if sort:
                params["sort"] = sort
            r = _serp_client.execute(params)
        except Exception as e:
            problem = _clean(e)
            time.sleep(2)
            continue
        if r.get("error"):
            message = _clean(r["error"])
            if NO_RESULTS.search(message):
                return [], r
            raise ScholarFetchError(f"SerpAPI: {message}", for_everyone=bool(FOR_EVERYONE.search(message)))
        if "articles" not in r and "author" not in r:
            raise ScholarFetchError("SerpAPI returned an answer without a Scholar profile")
        return r.get("articles") or [], r
    raise ScholarFetchError(f"SerpAPI did not answer after 5 attempts ({problem})")


def fetch_scholar_profile(scholar_id):
    """(articles, citation graph) of the whole profile. Raises ScholarFetchError
    when any page fails: half a profile must not pass for a full sync."""
    all_articles = {}
    cited_by_graph = []
    for sort in [None, "pubdate", "title"]:
        start = 0
        empty_streak = 0
        pages = 0
        while True:
            articles, raw = serp_page(scholar_id, start, sort=sort)
            if not cited_by_graph and raw:
                cb = raw.get("cited_by") or {}
                cited_by_graph = cb.get("graph") or []
            if not articles:
                empty_streak += 1
                if empty_streak >= 3 or (raw or {}).get("error"):
                    break
                start += 100
                time.sleep(1.5)
                continue
            empty_streak = 0
            for a in articles:
                t = (a.get("title") or "").strip()
                if not t:
                    continue
                key = (
                    a.get("cites_id")
                    or a.get("citation_id")
                    or a.get("link")
                    or normalize_title(t)
                )
                all_articles.setdefault(key, a)
            pages += 1
            if len(articles) < 100:
                break
            start += 100
            time.sleep(0.7)
            if pages >= 30:
                break
    return list(all_articles.values()), cited_by_graph


# The last title search. author_linking.py needs the same works to see who wrote
# the paper, and a second search would be paid again.
# (title, works that are papers, works that are not)
_last_search = (None, [], [])


def _same_work(w, title, lastnames):
    """Same title, and a shared surname."""
    if normalize_title(w.get("title") or "") != normalize_title(title):
        return False
    oa_authors = ' '.join(
        (ship.get("author", {}).get("display_name") or '').lower()
        for ship in (w.get("authorships") or [])
    )
    oa_authors = ''.join(c if c.isalpha() else ' ' for c in oa_authors)
    return any(ln in oa_authors for ln in lastnames)


def matched_non_paper(title, scholar_authors_str, year):
    """The OpenAlex record of this Scholar article when openalex_enrich() just
    found it only as something that is not a paper (non_paper_type()), else
    None. A real paper can share its title with its own dataset or erratum, so
    a paper among the results wins, and a different year is another work."""
    if _last_search[0] != title:
        return None
    _, papers, others = _last_search
    lastnames = extract_lastnames(scholar_authors_str)
    if any(_same_work(w, title, lastnames) for w in papers):
        return None
    for w in others:
        found_year = w.get("publication_year")
        if _same_work(w, title, lastnames) and (not year or not found_year or year == found_year):
            return w
    return None


def searched_works(title):
    """What openalex_enrich() just found for this title. Never searches."""
    return _last_search[1] if _last_search[0] == title else []


def book_rules(cur, paper_id, title, user_id):
    """For a paper inserted a moment ago, see book_part_exclusion.py. Returns
    the review reason, or None."""
    same = [w for w in searched_works(title) if normalize_title(w.get("title") or "") == normalize_title(title)]
    return book_part_exclusion.apply_to_new_paper(cur, paper_id, user_id, same[0].get("type") if same else None)


def openalex_enrich(title, scholar_authors_str):
    global _last_search
    _last_search = (None, [], [])
    n_target = normalize_title(title)
    if len(n_target) < 15:
        return None, None, None
    lastnames = extract_lastnames(scholar_authors_str)
    if not lastnames:
        return None, None, None
    data = _oa_client.search_by_title(title, per_page=5)
    if not data:
        return None, None, None
    results = data.get("results", []) or []
    papers = [w for w in results if not non_paper_type(w)]
    _last_search = (title, papers, [w for w in results if non_paper_type(w)])
    for w in papers:
        if not _same_work(w, title, lastnames):
            continue
        doi = (w.get("doi") or "").replace("https://doi.org/", "").lower() or None
        primary_loc = w.get("primary_location") or {}
        source = primary_loc.get("source") or {}
        return doi, source.get("display_name"), source.get("issn_l")
    return None, None, None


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
            jid = r[0]
            cur.execute(
                'UPDATE "Journals" SET "ISSN_Print" = COALESCE("ISSN_Print", %s) WHERE "JournalID" = %s',
                (issn_norm, jid),
            )
            return jid
        cur.execute('SELECT "RankingID" FROM "ISSN_Mapping" WHERE "ISSN" = %s LIMIT 1', (issn_norm,))
        r = cur.fetchone()
        if r:
            cur.execute(
                'SELECT "JournalID" FROM "JournalRankings" WHERE "RankingID" = %s LIMIT 1',
                (r[0],),
            )
            r2 = cur.fetchone()
            if r2 and r2[0]:
                return r2[0]
    if journal_name:
        cur.execute(
            'SELECT "JournalID" FROM "Journals" WHERE LOWER("JournalName") = LOWER(%s) LIMIT 1',
            (journal_name,),
        )
        r = cur.fetchone()
        if r:
            if issn_norm:
                cur.execute(
                    'UPDATE "Journals" SET "ISSN_Print" = COALESCE("ISSN_Print", %s) WHERE "JournalID" = %s',
                    (issn_norm, r[0]),
                )
            return r[0]
    return None


def set_issue_year(cur, paper_id, doi, year, provenance_fields, provider_by_field):
    """For a paper inserted a moment ago, whose DOI is known only now. Scholar
    shows the year the paper went online; `year` is that one."""
    issue_year, provider_by_field['PubYear'] = crossref_dates.year_for_new_paper(doi, year, 'Scholar')
    if issue_year != year:
        cur.execute('UPDATE "ResearchPaper" SET "PubYear" = %s WHERE "PaperID" = %s', (issue_year, paper_id))
        provenance_fields['PubYear'] = issue_year


# Must stay in sync with backend/accounts/sync_views.py. Guards against direct
# CLI runs that bypass the API layer's gate and would burn a SerpAPI call on a
# researcher synced only days ago (--force overrides).
SYNC_COOLDOWN_DAYS = 7


def check_cooldown(conn, user_id):
    # Returns (eligible, info). When eligible is False the caller exits before
    # hitting any external API.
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
            'reason': 'in_cooldown',
            'last_synced_at': last_synced.isoformat(),
            'papers': papers,
            'cooldown_until': cooldown_until.isoformat(),
        }
    return True, {
        'reason': 'cooldown_elapsed',
        'last_synced_at': last_synced.isoformat(),
        'papers': papers,
    }


def main():
    if len(sys.argv) < 3:
        print("Usage: python scrapers/scholar.py <scholar_id> <user_id> [--force] [--run-token TOKEN]")
        sys.exit(1)
    scholar_id = sys.argv[1]
    user_id = int(sys.argv[2])
    force = '--force' in sys.argv[3:]
    # Phase 3.6, Slice 3: an opaque token the caller (accounts/sync_views.py's
    # trigger_sync) generates per invocation and stores in this run's own
    # ImportRun.ConfigurationSnapshot -- same mechanism as orcid.py's own
    # --run-token, added here for consistency, not used by scholar.py itself.
    run_token = None
    if '--run-token' in sys.argv:
        idx = sys.argv.index('--run-token')
        if idx + 1 < len(sys.argv):
            run_token = sys.argv[idx + 1]

    # Phase 3.2, Slice 2: resolve TenantID FIRST -- before the cooldown
    # check, before any API call (Scholar fetch or OpenAlex enrichment).
    # Never insert a NULL TenantID into ResearchPaper or PaperImportRecord.
    tenant_conn = db()
    tenant_cur = tenant_conn.cursor()
    tenant_id = import_provenance.resolve_tenant_for_user_psycopg2(tenant_cur, user_id)
    tenant_conn.close()
    if tenant_id is None:
        import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
            db, tenant_id=None, initiated_by_user_id=None, import_type='SCHOLAR')
        import_provenance.record_tenant_resolution_failure_psycopg2(
            db, import_run_id, user_id, "Users.TenantID is NULL or UserID not found")
        print(f"UserID {user_id}: TenantID could not be resolved -- aborting.")
        sys.exit(1)

    # Check the cooldown before spending a SerpAPI call. Nothing is
    # imported if this stops the run, so no ImportRun is created here.
    guard_conn = db()
    eligible, info = check_cooldown(guard_conn, user_id)
    guard_conn.close()
    if not eligible and not force:
        print(f"[SKIP] {info['reason']}: papers={info.get('papers', 0)}, "
              f"last_synced_at={info.get('last_synced_at')}, "
              f"cooldown_until={info.get('cooldown_until')}")
        print("[SKIP] Pass --force to override.")
        sys.exit(0)
    if force and info.get('reason') == 'in_cooldown':
        print(f"[FORCE] Overriding cooldown — papers already stored: "
              f"{info.get('papers', 0)}")

    print(f"=== Sync (Scholar={scholar_id}, UID={user_id}, "
          f"force={force}) ===\n")
    print("Fetching Scholar profile (3-pass)...")
    try:
        check_searches_left()
        articles, cited_by_graph = fetch_scholar_profile(scholar_id)
    except ScholarFetchError as e:
        # Nothing was written: not the papers, not LastSyncedAt. The website
        # shows the last "ERROR:" line of stderr (accounts/sync_views.py).
        print(f"ERROR: Google Scholar could not be read, so nothing was changed. {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Got {len(articles)} unique articles, {len(cited_by_graph)} year-points\n")

    if not articles:
        print("ERROR: This Google Scholar profile has no articles, so nothing was changed. "
              "Check the Scholar ID.", file=sys.stderr)
        # Same reasoning as the cooldown-skip above: nothing to import,
        # so no ImportRun is created.
        sys.exit(1)

    # Phase 3.2, Slice 2: ImportRun created now that there is real work to
    # do. Everything from here on is wrapped so ANY exception -- including
    # KeyboardInterrupt -- marks it FAILED instead of leaving it stuck at
    # RUNNING (per the explicit decision to catch BaseException at this
    # outer level).
    # Phase 3.6, Slice 3: scholar.py previously passed no config_snapshot
    # at all. 'user' is added for consistency with orcid.py's/manual.py's
    # own key name (not strictly needed by any lookup here), and
    # 'run_token' is what accounts/sync_views.py's post-scrape
    # verification step actually looks this ImportRun up by.
    import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
        db, tenant_id=tenant_id, initiated_by_user_id=None, import_type='SCHOLAR',
        config_snapshot={"script": "scholar", "user": user_id, "run_token": run_token})

    conn = db()
    cur = conn.cursor()
    try:
        cur.execute('SELECT "FullName_Ar" FROM "Users" WHERE "UserID" = %s', (user_id,))
        row = cur.fetchone()
        if not row:
            print(f"UserID {user_id} not found")
            raise RuntimeError(f"UserID {user_id} not found at main-loop stage "
                                f"(resolved earlier, now missing -- race or deletion)")
        print(f"Researcher: {row[0]}\n")

        member = author_linking.load_member(conn, user_id)

        # Preloaded once per run (same pattern as affiliation_verifier.py's
        # load_known_dois()) -- signal (b) for classify_non_paper_title()
        # below: a scraped title that's just a venue name, not a paper.
        cur.execute(
            'SELECT LOWER(TRIM("JournalName")) FROM "Journals" WHERE "JournalName" IS NOT NULL '
            'UNION SELECT LOWER(TRIM("NormalizedName")) FROM "Journals" WHERE "NormalizedName" IS NOT NULL'
        )
        known_venue_names = {r[0] for r in cur.fetchall() if r[0]}

        n_inserted = n_existing = n_linked_new = n_link_blocked = n_to_review = n_report_only = 0
        n_enriched = n_journal_linked = 0
        n_skipped_non_paper = 0
        skipped_works = []
        n_auto_excluded_preprint = 0
        n_preprint_needs_review = 0
        n_duplicate_in_run = 0
        # Phase 3.2 Slice 3 fix: SourceRecordIDs already attempted THIS
        # run. A duplicate within one fetch (e.g. Scholar's own paging
        # returning the same article twice) must be skipped BEFORE any
        # write is attempted -- a second PaperImportRecord insert with the
        # same (ImportRunID, SourceRecordID) hits uq_paperimportrecord_run_source,
        # and the resulting failure-recording path then self-deadlocks:
        # record_failure_independently_psycopg2's own INSERT (on a SEPARATE
        # connection) blocks waiting for THIS connection's still-uncommitted
        # row with the same key to resolve, while this connection's only
        # thread is the one stuck waiting on that call -- a permanent hang,
        # empirically confirmed before this fix.
        seen_source_record_ids = set()

        for i, a in enumerate(articles, 1):
            title = (a.get("title") or "").strip()
            if not title:
                continue
            norm = normalize_title(title)
            scholar_authors_str = a.get("authors") or ""
            # SourceRecordID namespace (Phase 3.1C Task 4): scholar IDs are
            # scoped per-author-profile, not globally unique, so the
            # profile's own scholar_id is part of the namespace -- same
            # fallback chain this script's own dedup key already uses.
            source_record_id = (
                f"scholar:{scholar_id}:"
                f"{a.get('cites_id') or a.get('citation_id') or a.get('link') or norm}"
            )
            if source_record_id in seen_source_record_ids:
                n_duplicate_in_run += 1
                print(f"  duplicate in run, skipped (no record): {source_record_id}")
                continue
            seen_source_record_ids.add(source_record_id)

            # Per-article safety net (Test 3/Test 7's requirement): an
            # unexpected failure on ONE article must not abort the whole
            # run, AND must not leave a half-done write (e.g. a successful
            # INSERT with a failing enrichment afterward) sitting in the
            # open transaction to be silently committed later even though
            # its only PaperImportRecord says FAILED. SAVEPOINT sp_article
            # wraps the ENTIRE per-article body -- on any exception,
            # ROLLBACK TO SAVEPOINT sp_article undoes everything this
            # article did (INSERT, cited_by UPDATE, enrichment UPDATE,
            # Authors link), so the FAILED record's claim ("nothing
            # happened for this item") is actually true. Only
            # BaseException (not a plain Exception -- e.g. KeyboardInterrupt)
            # escapes this and is handled by the outer try/except below,
            # which marks the WHOLE run FAILED.
            cur.execute('SAVEPOINT sp_article')
            try:
                # Policy decision (Phase 3.2 Slice 2, 2026-11-25): papers
                # are SHARED across tenants -- this lookup is deliberately
                # NOT TenantID-scoped, matching ResearchPaper's global
                # unique indexes (researchpaper_title_unique,
                # uq_paper_normalized_title, uq_paper_doi_normalized --
                # none of them include TenantID). A paper found here, no
                # matter which tenant first imported it, keeps its
                # existing ResearchPaper.TenantID; only the new
                # PaperImportRecord.TenantID reflects the importing
                # tenant. See docs/phase3_known_issues.md for the
                # consequences this has elsewhere (Manual Entry, reports).
                cur.execute(
                    'SELECT "PaperID", "DOI", "JournalID" FROM "ResearchPaper" '
                    'WHERE "NormalizedTitle" = %s OR LOWER("Title") = LOWER(%s) LIMIT 1',
                    (norm, title),
                )
                existing = cur.fetchone()

                operation_type = None
                provenance_fields, provider_by_field = {}, {}

                if existing:
                    paper_id, existing_doi, existing_journal = existing
                    n_existing += 1
                    operation_type = 'SKIPPED'  # upgraded to UPDATED below if actually enriched
                elif classify_non_paper_title(title, known_venue_names):
                    # Not an existing-row false negative to fix retroactively
                    # (reports/non_paper_scholar_records_audit_2026-12-09.sql)
                    # -- never write it at all. Only the two ingestion-safe
                    # signals reach here (see non_paper_filter.py's module
                    # docstring for why the audit's other two signals stay
                    # retroactive-only).
                    n_skipped_non_paper += 1
                    print(f"  skipped (non-paper record): {title[:80]!r}")
                    cur.execute('RELEASE SAVEPOINT sp_article')
                    continue
                else:
                    year = a.get("year")
                    try:
                        year = int(year) if year else None
                    except (ValueError, TypeError):
                        year = None
                    cited_by_count = 0
                    try:
                        cb = a.get("cited_by") or {}
                        cited_by_count = int(cb.get("value") or 0)
                    except (ValueError, TypeError):
                        pass
                    raw_log = dict(a)
                    raw_log['cited_by_count'] = cited_by_count

                    try:
                        cur.execute('SAVEPOINT before_insert')
                        cur.execute('''
                            INSERT INTO "ResearchPaper" (
                                "TenantID", "Title", "NormalizedTitle", "PubYear",
                                "Source", "RawData_Log", "ScrapedAt", "IsVerified"
                            )
                            VALUES (%s, %s, %s, %s, 'Scholar', %s, NOW(), TRUE)
                            RETURNING "PaperID"
                        ''', (tenant_id, title, norm, year, Json(raw_log)))
                        paper_id = cur.fetchone()[0]
                        cur.execute('RELEASE SAVEPOINT before_insert')
                        existing_doi = existing_journal = None
                        n_inserted += 1
                        operation_type = 'CREATED'
                        provenance_fields['Title'] = title
                        provenance_fields['PubYear'] = year
                    except psycopg2.errors.UniqueViolation as e:
                        cur.execute('ROLLBACK TO SAVEPOINT before_insert')
                        cur.execute(
                            'SELECT "PaperID", "DOI", "JournalID" FROM "ResearchPaper" '
                            'WHERE LOWER("Title") = LOWER(%s) LIMIT 1',
                            (title,),
                        )
                        r = cur.fetchone()
                        if not r:
                            # Handled uniformly by the outer per-article
                            # except below (rollback sp_article, record
                            # FAILED, continue) -- not recorded here
                            # directly, to keep failure-recording in one
                            # place.
                            raise RuntimeError(
                                f"UniqueViolation on insert, no existing row found by title: {e}")
                        paper_id, existing_doi, existing_journal = r
                        n_existing += 1
                        operation_type = 'SKIPPED'

                try:
                    cb = a.get("cited_by") or {}
                    scholar_cited = int(cb.get("value") or 0)
                    cur.execute('''
                        UPDATE "ResearchPaper"
                        SET "RawData_Log" = jsonb_set(
                            COALESCE("RawData_Log", '{}'::jsonb),
                            '{cited_by_count}', to_jsonb(%s::int)
                        )
                        WHERE "PaperID" = %s
                    ''', (scholar_cited, paper_id))
                except (ValueError, TypeError):
                    pass

                if not existing_doi or not existing_journal:
                    time.sleep(0.15)
                    doi, journal_name, issn = openalex_enrich(title, scholar_authors_str)
                    non_paper = operation_type == 'CREATED' and matched_non_paper(title, scholar_authors_str, year)
                    if non_paper:
                        # The type is known only now; undo the INSERT above.
                        cur.execute('ROLLBACK TO SAVEPOINT sp_article')
                        n_inserted -= 1
                        n_skipped_non_paper += 1
                        skipped_works.append(skipped_line(non_paper, 'openalex_type'))
                        continue
                    if doi or journal_name:
                        final_doi = doi
                        if final_doi:
                            cur.execute(
                                'SELECT "PaperID" FROM "ResearchPaper" '
                                'WHERE LOWER("DOI") = %s AND "PaperID" <> %s',
                                (final_doi.lower(), paper_id),
                            )
                            if cur.fetchone():
                                final_doi = None
                        jid = find_journal_id(cur, issn, journal_name)
                        cur.execute('''
                            UPDATE "ResearchPaper"
                            SET "DOI"       = COALESCE("DOI", %s),
                                "JournalID" = COALESCE("JournalID", %s)
                            WHERE "PaperID" = %s
                        ''', (final_doi, jid, paper_id))
                        n_enriched += 1
                        if jid:
                            n_journal_linked += 1
                        # Phase 3.2, Slice 2 (item B): COALESCE only fills
                        # a column that was previously empty -- so a field
                        # gets a provenance row ONLY when it was actually
                        # empty beforehand AND a real value was supplied
                        # now. "Attempted" (doi/jid computed) is not the
                        # same as "actually filled" (existing_doi/
                        # existing_journal was falsy AND the new value is
                        # truthy) -- COALESCE silently keeps the old value
                        # otherwise, and no row is written for that case.
                        if operation_type == 'CREATED' and final_doi:
                            set_issue_year(cur, paper_id, final_doi, year, provenance_fields, provider_by_field)
                        if not existing_doi and final_doi:
                            provenance_fields['DOI'] = final_doi
                            if operation_type != 'CREATED':
                                operation_type = 'UPDATED'
                        if not existing_journal and jid:
                            provenance_fields['JournalID'] = jid
                            if operation_type != 'CREATED':
                                operation_type = 'UPDATED'

                        # Policy decision (2026-12-09): preprints are not
                        # counted. Auto-exclude ON INSERT only (never a
                        # pre-existing row -- that's the separate,
                        # human-reviewed retroactive CSV's job) when the
                        # newly-resolved DOI belongs to a known preprint
                        # server AND the scraped venue doesn't contradict
                        # it (should_auto_exclude_preprint() -- see
                        # preprint_filter.py's 2026-12-09 revision note;
                        # PaperID 4742 is the negative case this guards
                        # against: a preprint-prefixed DOI on an actually-
                        # published paper). Still visible to admins, never
                        # deleted -- same reversible "ExcludedReason"
                        # mechanism as the non-paper exclusion. A DOI on a
                        # preprint prefix that ISN'T auto-stamped (venue
                        # contradicts it, or it's a review-only prefix like
                        # Zenodo) is logged for human review instead.
                        if operation_type == 'CREATED' and final_doi:
                            if should_auto_exclude_preprint(final_doi, journal_name):
                                cur.execute('''
                                    UPDATE "ResearchPaper"
                                    SET "ExcludedReason" = 'preprint', "ExcludedAt" = NOW()
                                    WHERE "PaperID" = %s AND "ExcludedReason" IS NULL
                                ''', (paper_id,))
                                n_auto_excluded_preprint += 1
                                print(f"  auto-excluded (preprint DOI): {title[:80]!r}")
                            elif preprint_doi_needs_review(final_doi, journal_name):
                                n_preprint_needs_review += 1
                                print(f"  preprint-prefixed DOI, needs review (not auto-excluded): "
                                      f"{title[:80]!r} (DOI {final_doi}, venue {journal_name!r})")

                # The profile only suggests the link; the paper has to prove it.
                was_new = operation_type == 'CREATED'
                decision = author_linking.link_from_scholar(
                    cur, paper_id, member, searched_works(title), was_new,
                    book_review=book_rules(cur, paper_id, title, user_id) if was_new else None)

                import_provenance.record_outcome_psycopg2(
                    cur, import_run_id, tenant_id, user_id, paper_id,
                    source_record_id, operation_type, provenance_fields,
                    source_provider='Scholar', provider_by_field=provider_by_field,
                )
                cur.execute('RELEASE SAVEPOINT sp_article')
                n_linked_new += decision.action == author_linking.LINK
                n_to_review += decision.action == author_linking.REVIEW
                n_report_only += decision.action == author_linking.REPORT
                n_link_blocked += decision.action == author_linking.BLOCKED
                if decision.action not in (author_linking.LINK, author_linking.ALREADY):
                    print(f"  not linked, {decision.action} ({decision.reason}): PaperID {paper_id}")
            except Exception as e:
                # Any failure for this one article -- application-level
                # (e.g. a mocked/real openalex_enrich exception) or a
                # genuine psycopg2.Error -- is recovered the same way:
                # roll back everything this article did, record it FAILED
                # independently, and move on to the next article. Only if
                # the rollback itself fails is the connection genuinely
                # broken (not just this article's transaction) -- that
                # case re-raises to the outer handler, which closes the
                # whole run.
                try:
                    cur.execute('ROLLBACK TO SAVEPOINT sp_article')
                except psycopg2.Error:
                    raise e
                try:
                    import_provenance.record_failure_independently_psycopg2(
                        db, import_run_id, tenant_id, user_id, source_record_id,
                        'FAILED', f"{type(e).__name__}: {e}"[:500],
                    )
                except Exception as record_exc:
                    # Phase 3.2 Slice 3 fix: the independent connection now
                    # sets lock_timeout, so a conflicting in-flight write
                    # (e.g. a duplicate SourceRecordID -- see
                    # seen_source_record_ids above) raises here instead of
                    # hanging forever. Log and continue to the next
                    # article -- never let recording a failure become a
                    # second failure that takes down the whole run.
                    print(f"  WARNING: failed to record FAILED for {source_record_id}: "
                          f"{type(record_exc).__name__}: {record_exc}", file=sys.stderr)
                continue

            if i % 50 == 0:
                print(f"  progress: {i}/{len(articles)} (enriched={n_enriched}, journals={n_journal_linked})")
                conn.commit()

        cby_dict = {
            str(item.get("year")): int(item.get("citations") or 0)
            for item in cited_by_graph
            if item.get("year") is not None
        } or None

        cur.execute('''
            INSERT INTO "Researcher" ("UserID", "CitationsByYear", "LastSyncedAt")
            VALUES (%s, %s, NOW())
            ON CONFLICT ("UserID") DO UPDATE
            SET "CitationsByYear" = COALESCE(EXCLUDED."CitationsByYear", "Researcher"."CitationsByYear"),
                "LastSyncedAt"    = NOW()
        ''', (user_id, Json(cby_dict) if cby_dict else None))

        conn.commit()
        print_skipped(skipped_works)
        print(f"\nDone")
        print(f"  Articles:        {len(articles)}")
        print(f"  Inserted:        {n_inserted}")
        print(f"  Existing:        {n_existing}")
        print(f"  New links:       {n_linked_new}")
        print(f"  To review:       {n_to_review} (Author Reconciliation)")
        print(f"  Not linked:      {n_report_only} (another tenant's paper)")
        print(f"  Links blocked:   {n_link_blocked} (a person already decided)")
        print(f"  Enriched:        {n_enriched}")
        print(f"  Journal linked:  {n_journal_linked}")
        print(f"  Duplicate in run:{n_duplicate_in_run}")
        print(f"  Skipped (non-paper): {n_skipped_non_paper}")
        print(f"  Auto-excluded (preprint): {n_auto_excluded_preprint}")
        print(f"  Preprint DOI, needs review: {n_preprint_needs_review}")
        import_provenance.close_import_run_with_aggregate_counts_psycopg2(
            db, import_run_id, 'COMPLETED')
    except BaseException as exc:
        # Phase 3.2, Slice 2 fix: close with the REAL aggregate counts
        # (whatever was actually committed before the crash), not a
        # forced 0/0 -- record_unexpected_failure_psycopg2 is for the
        # genuinely-nothing-was-attempted case (e.g. tenant resolution),
        # not a mid-run crash where earlier articles/failures are real.
        summary = f"{type(exc).__name__}: {exc}"[:500]
        try:
            import_provenance.close_import_run_with_aggregate_counts_psycopg2(
                db, import_run_id, 'FAILED', error_summary=summary)
        except Exception as close_exc:
            # The close itself failing (e.g. the independent connection it
            # opens can't be made) must never replace the ORIGINAL crash --
            # log it and still re-raise exc below. Same pattern as the
            # manual-entry path's record_unexpected_failure wrapping.
            print(f"  WARNING: failed to close ImportRun {import_run_id} "
                  f"as FAILED: {type(close_exc).__name__}: {close_exc}", file=sys.stderr)
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
