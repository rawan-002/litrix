"""
Incremental Scholar scraper — NEW papers only.

=============================================================================
WHY THIS EXISTS (user requirement)
=============================================================================
The full scraper (scrapers/scholar.py) re-fetches a researcher's ENTIRE
Scholar profile in 3 passes — correct for first-time sync, wasteful for
keeping profiles fresh. This script does the opposite:

    For each researcher:
      1. cutoff = the year BEFORE MAX(PubYear) of the papers already linked to
         them in the DB (at most the current year): Scholar lists some papers
         months late, when a newer one is already stored
      2. Fetch their Scholar profile sorted by PUBDATE (newest first)
      3. Walk the list; the moment we hit a paper OLDER than the cutoff,
         STOP — everything after it is older still (sorted), so no further
         pages and no further SerpAPI credits.
      4. Insert only the genuinely-new papers (same dedup + enrichment +
         author-link logic as scholar.py, so nothing existing is duplicated
         and a paper a co-author already has is not re-added). The profile
         does not prove who wrote a paper: author_linking.py links the member
         on strong evidence only, everything else goes to Author
         Reconciliation.

WHAT IT NEVER DOES
    • Never re-downloads or rewrites existing papers (dedup check first;
      enrichment uses COALESCE so it only fills NULL DOI/JournalID).
    • Never deletes anything.
    • Never touches Researcher.CitationsByYear or LastSyncedAt — so the
      7-day full-sync cooldown is unaffected by incremental runs.

A PROFILE THAT COULD NOT BE READ is printed as [error], never as "up to date".
Articles fetched before a later page failed are kept and the researcher is
marked incomplete: the next run stops one year before the newest stored year and
may not see the missing ones, so that researcher needs the full sync. When the reason
applies to everyone (no searches left, invalid key, account disabled) the run
stops and prints the --after value to continue with. Exit code 3 then, and
whenever a profile could not be read completely.

CREDITS: 1 SerpAPI call per page (100 articles). A researcher with no new
papers costs exactly 1 call. --budget hard-caps the total calls per run. The
searches left on the account are read first (free).

USAGE:
    python scrapers/scholar_new_papers.py --dry-run            # report only
    python scrapers/scholar_new_papers.py --apply              # all researchers
    python scrapers/scholar_new_papers.py --apply --user 106   # one researcher
    python scrapers/scholar_new_papers.py --apply --budget 80
    python scrapers/scholar_new_papers.py --apply --after 106  # continue a run
"""
import sys
import time
import argparse
from pathlib import Path

import psycopg2
from psycopg2.extras import Json

# Reuse the battle-tested helpers from the full scraper (db switch, title
# normalization, SerpAPI paging, OpenAlex enrichment, journal matching).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from scholar import (  # noqa: E402
    db, normalize_title, serp_page, openalex_enrich, find_journal_id, searched_works,
    matched_non_paper, check_searches_left, ScholarFetchError, set_issue_year, book_rules,
)
# scholar's own import above already put backend/ on sys.path (its
# sys.path.insert runs as a module-level side effect), so this resolves
# the same way scholar.py's own `from analytics import import_provenance`
# does -- Phase 3.2, Slice 3.
from analytics import import_provenance  # noqa: E402
import author_linking  # noqa: E402
from non_paper_filter import print_skipped, skipped_line  # noqa: E402

MAX_PAGES_PER_RESEARCHER = 3   # 300 newest articles — plenty for "new only"
EXIT_INCOMPLETE = 3   # accounts/sync_views.py: job failed, but its next steps still run


def latest_pub_year(cur, user_id):
    """Year of the researcher's most recent stored paper (None = no papers).
    Never a future year: "PubYear" is the year of the issue, which can be next
    year's, and this year's articles would then look old. main() stops the walk
    one year before it."""
    cur.execute('''
        SELECT LEAST(MAX(rp."PubYear"), EXTRACT(YEAR FROM NOW())::int)
        FROM "ResearchPaper" rp
        JOIN "Authors" a ON a."PaperID" = rp."PaperID"
        WHERE a."UserID" = %s
    ''', (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def fetch_new_articles(scholar_id, cutoff_year, budget_left):
    """Newest-first fetch that STOPS at the first article older than cutoff.

    Returns (articles, calls_used, problem). problem: None, or why the list is
    not complete (ScholarFetchError, 'budget'), or 'empty' for a profile without
    any article.
    Articles with no parseable year are skipped — "new only" means we never
    guess; undated entries are left for a full re-sync to handle.
    """
    new_articles = []
    calls = 0
    start = 0
    for _ in range(MAX_PAGES_PER_RESEARCHER):
        if calls >= budget_left:
            return new_articles, calls, 'budget'
        calls += 1
        try:
            articles, _raw = serp_page(scholar_id, start, sort="pubdate")
        except ScholarFetchError as e:
            return new_articles, calls, e
        if not articles:
            return new_articles, calls, None if start else 'empty'
        for a in articles:
            year = a.get("year")
            try:
                year = int(year) if year else None
            except (ValueError, TypeError):
                year = None
            if year is None:
                continue                      # undated → not provably new
            if year < cutoff_year:
                return new_articles, calls, None   # sorted: rest is older
            new_articles.append(a)
        if len(articles) < 100:
            return new_articles, calls, None
        start += 100
        time.sleep(0.7)
    return new_articles, calls, None


class NotAPaper(Exception):
    """OpenAlex knows this new article only as software, a dataset, ... The
    caller rolls back, which undoes the INSERT. `work` is that record."""

    def __init__(self, work):
        super().__init__(work.get('type'))
        self.work = work


def process_article(cur, a, title, norm, user_id, tenant_id, import_run_id, source_record_id, member=None):
    """Insert-or-link one Scholar article (ported from scholar.py main loop;
    Phase 3.2 Slice 3 -- now TenantID-aware on INSERT and provenance-wired).

    `member`: author_linking.load_member(), read here when not given.

    Returns 'inserted' (new and linked) | 'inserted_review' (new, waits for a
    person) | 'linked_existing' | 'already_linked' | 'review' | 'report_only'
    (another tenant's paper) | 'blocked' (a person already decided against this
    link), see author_linking.py, for the human-readable totals/print output. Raises
    NotAPaper for a new article that must not be stored, and on a genuine failure (e.g.
    a UniqueViolation whose fallback lookup finds nothing) -- the CALLER's
    SAVEPOINT/except wrapper (main()) is what rolls back, records it
    FAILED, and continues, same pattern as scholar.py. The caller has
    already verified `title` is non-empty and computed `norm` -- an empty
    title is a skip-with-no-record handled entirely by the caller.
    """
    scholar_authors_str = a.get("authors") or ""

    cur.execute(
        'SELECT "PaperID", "DOI", "JournalID" FROM "ResearchPaper" '
        'WHERE "NormalizedTitle" = %s OR LOWER("Title") = LOWER(%s) LIMIT 1',
        (norm, title),
    )
    existing = cur.fetchone()

    provenance_fields, provider_by_field = {}, {}
    if existing:
        paper_id, existing_doi, existing_journal = existing
        was_new = False
        operation_type = 'SKIPPED'  # upgraded to UPDATED below if actually enriched
    else:
        year = a.get("year")
        try:
            year = int(year) if year else None
        except (ValueError, TypeError):
            year = None
        cited_by_count = 0
        try:
            cited_by_count = int((a.get("cited_by") or {}).get("value") or 0)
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
            was_new = True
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
                # Phase 3.2 Slice 3: handled uniformly by the caller's
                # per-article except (ROLLBACK TO SAVEPOINT sp_article,
                # record FAILED, continue) -- same as scholar.py. Used to
                # silently return 'skipped' here; that swallowed a real
                # failure with no PaperImportRecord at all.
                raise RuntimeError(
                    f"UniqueViolation on insert, no existing row found by title: {e}")
            paper_id, existing_doi, existing_journal = r
            was_new = False
            operation_type = 'SKIPPED'

    # Enrich ONLY missing fields (COALESCE -- never overwrites existing
    # data). Provenance row only when the field was actually empty before
    # AND a real value was supplied now -- same "actually filled" rule as
    # scholar.py Slice 2 (COALESCE silently keeps the old value otherwise,
    # and no row is written for that case).
    if not existing_doi or not existing_journal:
        time.sleep(0.15)
        doi, journal_name, issn = openalex_enrich(title, scholar_authors_str)
        non_paper = was_new and matched_non_paper(title, scholar_authors_str, year)
        if non_paper:
            raise NotAPaper(non_paper)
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
            if was_new and final_doi:
                set_issue_year(cur, paper_id, final_doi, year, provenance_fields, provider_by_field)
            if not existing_doi and final_doi:
                provenance_fields['DOI'] = final_doi
                if operation_type != 'CREATED':
                    operation_type = 'UPDATED'
            if not existing_journal and jid:
                provenance_fields['JournalID'] = jid
                if operation_type != 'CREATED':
                    operation_type = 'UPDATED'

    member = member or author_linking.load_member(cur.connection, user_id)
    decision = author_linking.link_from_scholar(
        cur, paper_id, member, searched_works(title), was_new,
        book_review=book_rules(cur, paper_id, title, user_id) if was_new else None)
    linked = decision.action == author_linking.LINK
    if not linked and decision.action != author_linking.ALREADY:
        print(f'    not linked, {decision.action} ({decision.reason}): PaperID {paper_id}')

    import_provenance.record_outcome_psycopg2(
        cur, import_run_id, tenant_id, user_id, paper_id,
        source_record_id, operation_type, provenance_fields, source_provider='Scholar',
        provider_by_field=provider_by_field,
    )

    if was_new:
        return 'inserted' if linked else 'inserted_review'
    return 'linked_existing' if linked else decision.action


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="Fetch + report what WOULD be inserted (uses SerpAPI "
                           "credits for the fetch, but writes nothing).")
    mode.add_argument("--apply", action="store_true",
                      help="Insert new papers + author links.")
    ap.add_argument("--user", type=int, default=None,
                    help="One researcher only (UserID).")
    ap.add_argument("--budget", type=int, default=100,
                    help="HARD cap on SerpAPI calls this run (default 100; "
                         "a researcher with no new papers costs 1 call).")
    ap.add_argument("--after", type=int, default=None, metavar="USERID",
                    help="Only researchers with a UserID above this one: "
                         "continues a run that stopped.")
    args = ap.parse_args()

    conn = db()
    cur = conn.cursor()

    where = 'u."Scholar_ID" IS NOT NULL AND u."Scholar_ID" <> \'\''
    params = []
    if args.user:
        where += ' AND u."UserID" = %s'
        params.append(args.user)
    if args.after is not None:
        where += ' AND u."UserID" > %s'
        params.append(args.after)
    cur.execute(f'''
        SELECT u."UserID", u."FullName_Ar", u."Scholar_ID", u."TenantID"
        FROM "Users" u
        WHERE {where}
        ORDER BY u."UserID"
    ''', params)
    researchers = cur.fetchall()
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN'} | "
          f"researchers with Scholar_ID: {len(researchers)} | "
          f"SerpAPI budget: {args.budget}\n")

    totals = {'inserted': 0, 'inserted_review': 0, 'review': 0, 'report_only': 0, 'linked_existing': 0, 'already_linked': 0, 'blocked': 0,
              'skipped': 0, 'not_a_paper': 0, 'no_papers_skipped': 0, 'failed': 0,
              'duplicate_in_run': 0, 'calls': 0, 'fetch_failed': 0, 'incomplete': 0}
    # In-memory, run-level error list (NULL-tenant skips, budget
    # exhaustion) -- joined into ImportRun.ErrorSummary at close. Separate
    # from per-article FAILED PaperImportRecord rows.
    errors = []
    unread, stop = [], None     # UserIDs to run again; (why the run stopped, researchers finished)
    skipped_works = []
    import_run_id = None
    # Phase 3.2 Slice 3 fix: SourceRecordIDs already attempted THIS run,
    # across ALL researchers (the scholar_id namespace prefix already
    # keeps different researchers' keys apart -- see the self-deadlock
    # explanation at scholar.py's own seen_source_record_ids). A duplicate
    # is skipped BEFORE any write, same reasoning as scholar.py.
    seen_source_record_ids = set()
    run_tenant_id = None

    if args.apply and args.user:
        run_tenant_id = import_provenance.resolve_tenant_for_user_psycopg2(cur, args.user)
        if run_tenant_id is None:
            # Phase 3.2 Slice 3 fix: --user mode targets exactly ONE
            # researcher -- a NULL tenant for THAT researcher means this
            # run could never do anything, so it fails immediately,
            # consistent with scholar.py's single-subject rule. Batch
            # mode (no --user) instead SKIPS just that one researcher
            # inside the loop below and keeps going with the others.
            # Deliberately OUTSIDE the try/except BaseException below, so
            # the crash handler there never re-closes this same run.
            failed_run_id = import_provenance.create_and_commit_import_run_psycopg2(
                db, tenant_id=None, initiated_by_user_id=None, import_type='SCHOLAR')
            import_provenance.record_tenant_resolution_failure_psycopg2(
                db, failed_run_id, args.user, "TenantID is NULL")
            print(f"UserID {args.user}: TenantID could not be resolved -- aborting.")
            cur.close()
            conn.close()
            sys.exit(1)

    try:
        if args.apply:
            # Phase 3.2, Slice 3: one ImportRun per invocation, created
            # BEFORE any write. --dry-run never reaches this branch at
            # all -- no ImportRun, no records, no papers, per the
            # explicit decision that --dry-run writes NOTHING.
            config_snapshot = {
                "script": "scholar_new_papers",
                "mode": "incremental",
                "user": args.user,
                "budget": args.budget,
            }
            if args.after is not None:
                config_snapshot["after"] = args.after
            import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
                db, tenant_id=run_tenant_id, initiated_by_user_id=None,
                import_type='SCHOLAR', config_snapshot=config_snapshot)

        try:
            check_searches_left()
        except ScholarFetchError as e:
            stop = (str(e), 0)

        for idx, (user_id, name, scholar_id, tenant_id) in enumerate(researchers):
            if stop:
                break
            if totals['calls'] >= args.budget:
                stop = ('budget', idx)
                break

            latest = latest_pub_year(cur, user_id)
            if latest is None:
                # No stored papers → nothing to be "newer than". A first-time
                # researcher needs the FULL sync (admin/sync table), not this.
                totals['no_papers_skipped'] += 1
                print(f"[skip] {name} (UID {user_id}) — no stored papers; "
                      f"use the full Sync button instead")
                continue

            if args.apply and tenant_id is None:
                # Phase 3.2, Slice 3: never insert a NULL TenantID into
                # ResearchPaper -- skip BEFORE any SerpAPI call.
                errors.append(f"UID {user_id}: TenantID is NULL")
                print(f"[skip] {name} (UID {user_id}) — TenantID is NULL")
                continue

            cutoff = latest - 1
            articles, calls, problem = fetch_new_articles(
                scholar_id, cutoff, args.budget - totals['calls'])
            totals['calls'] += calls

            if problem == 'empty':
                print(f"[empty] {name} (UID {user_id}) — the Scholar profile lists no articles; "
                      f"check the Scholar ID ({calls} call)")
                continue
            if problem:
                reason = 'the call budget ran out' if problem == 'budget' else str(problem)
                errors.append(f"UID {user_id}: {'incomplete' if articles else 'not read'}, {reason}")
                if articles:
                    print(f"[error] {name} (UID {user_id}) — INCOMPLETE, a later page failed: {reason}. "
                          f"The articles below are kept; run the full Sync for the rest")
                else:
                    print(f"[error] {name} (UID {user_id}) — Scholar profile not read: {reason}")
                if problem == 'budget' or problem.for_everyone:
                    # Kept articles raise the newest stored year, so a second
                    # incremental run would not help: go on after this one.
                    stop = (reason if problem != 'budget' else 'budget', idx + 1 if articles else idx)
                if articles or not stop:    # else it is one of the "not processed"
                    totals['incomplete' if articles else 'fetch_failed'] += 1
                    unread.append(user_id)
                if not articles:
                    continue
            elif not articles:
                print(f"[ok]   {name} (UID {user_id}) — up to date "
                      f"(nothing from {cutoff} or later on the profile, {calls} call)")
                continue

            member = author_linking.load_member(conn, user_id) if args.apply else None
            print(f"[new]  {name} (UID {user_id}) — {len(articles)} candidate(s) "
                  f"with year >= {cutoff}:")
            for a in articles:
                title = (a.get("title") or "").strip()
                if not args.apply:
                    print(f"        candidate        [{a.get('year')}] {title[:70]}")
                    continue
                if not title:
                    # Skip with NO record -- same as scholar.py.
                    totals['skipped'] += 1
                    print(f"        {'skipped':<16} [{a.get('year')}] (no title)")
                    continue
                norm = normalize_title(title)
                source_record_id = (
                    f"scholar:{scholar_id}:"
                    f"{a.get('cites_id') or a.get('citation_id') or a.get('link') or norm}"
                )
                if source_record_id in seen_source_record_ids:
                    totals['duplicate_in_run'] += 1
                    print(f"        {'duplicate':<16} [{a.get('year')}] {title[:70]} "
                          f"-- duplicate in run, skipped (no record)")
                    continue
                seen_source_record_ids.add(source_record_id)
                cur.execute('SAVEPOINT sp_article')
                try:
                    status = process_article(
                        cur, a, title, norm, user_id, tenant_id,
                        import_run_id, source_record_id, member)
                    cur.execute('RELEASE SAVEPOINT sp_article')
                    totals[status] += 1
                    print(f"        {status:<16} [{a.get('year')}] {title[:70]}")
                except NotAPaper as e:
                    cur.execute('ROLLBACK TO SAVEPOINT sp_article')
                    totals['not_a_paper'] += 1
                    skipped_works.append(skipped_line(e.work, 'openalex_type'))
                    print(f"        {'not a paper':<16} [{a.get('year')}] {title[:70]}")
                except Exception as e:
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
                        # Phase 3.2 Slice 3 fix: same guard as scholar.py --
                        # the independent connection now sets lock_timeout,
                        # so a conflicting in-flight write raises here
                        # instead of hanging forever. Log and continue.
                        print(f"        WARNING: failed to record FAILED for {source_record_id}: "
                              f"{type(record_exc).__name__}: {record_exc}", file=sys.stderr)
                    totals['failed'] += 1
                    print(f"        {'FAILED':<16} [{a.get('year')}] {title[:70]} "
                          f"-- {type(e).__name__}: {e}")
            if args.apply:
                conn.commit()

        if stop:
            reason, finished = stop
            remaining = len(researchers) - finished
            after = researchers[finished - 1][0] if finished else (args.after or 0)
            if reason == 'budget':
                errors.append(f"budget exhausted after {finished} researchers; {remaining} not processed")
                print(f"\n[BUDGET] {args.budget} SerpAPI calls used — stopping.")
            else:
                errors.append(f"stopped after {finished} researchers: {reason}; {remaining} not processed")
                print(f"\n[STOPPED] {reason}")
            print(f"  Researchers not processed: {remaining}")
            if remaining:
                print(f"  To continue: --after {after}")

        print_skipped(skipped_works)
        print(f"\n{'=' * 70}")
        print(f"  SerpAPI calls used   : {totals['calls']}/{args.budget}")
        if args.apply:
            print(f"  New papers inserted  : {totals['inserted'] + totals['inserted_review']}")
            print(f"  Linked to existing   : {totals['linked_existing']}")
            print(f"  Already linked       : {totals['already_linked']}")
            print(f"  To review            : {totals['inserted_review'] + totals['review']} "
                  f"({totals['inserted_review']} new, Author Reconciliation)")
            print(f"  Other tenant's paper : {totals['report_only']} (not linked)")
            print(f"  Not linked (decided) : {totals['blocked']}")
            print(f"  Skipped (no title)   : {totals['skipped']}")
            print(f"  Skipped (not a paper): {totals['not_a_paper']}")
            print(f"  Duplicate in run     : {totals['duplicate_in_run']}")
            print(f"  Failed (recorded)    : {totals['failed']}")
        print(f"  Researchers w/o papers: {totals['no_papers_skipped']} "
              f"(need full sync first)")
        print(f"  Profiles not read    : {totals['fetch_failed']}")
        print(f"  Profiles incomplete  : {totals['incomplete']} (need the full sync)")
        if unread:
            print(f"  UserIDs to run again : {', '.join(map(str, unread))}")

        nothing_read = stop and stop[0] != 'budget' and not stop[1]
        if args.apply:
            import_provenance.close_import_run_with_aggregate_counts_psycopg2(
                db, import_run_id, 'FAILED' if nothing_read else 'COMPLETED',
                error_summary=('; '.join(errors) if errors else None),
                had_run_level_errors=bool(errors),
            )
    except BaseException as exc:
        if args.apply and import_run_id is not None:
            summary = f"{type(exc).__name__}: {exc}"[:500]
            if errors:
                summary = '; '.join(errors) + ' | ' + summary
            try:
                import_provenance.close_import_run_with_aggregate_counts_psycopg2(
                    db, import_run_id, 'FAILED', error_summary=summary,
                    had_run_level_errors=bool(errors),
                )
            except Exception as close_exc:
                # Never let the close itself replace the ORIGINAL crash --
                # log it and still re-raise exc below. Same pattern as
                # scholar.py's fix 5.
                print(f"  WARNING: failed to close ImportRun {import_run_id} "
                      f"as FAILED: {type(close_exc).__name__}: {close_exc}", file=sys.stderr)
        raise
    finally:
        cur.close()
        conn.close()

    if totals['fetch_failed'] or totals['incomplete'] or (stop and stop[0] != 'budget'):
        # The website shows this line (accounts/sync_views.py).
        why = f"The run stopped: {stop[0]}" if stop and stop[0] != 'budget' else 'Some Scholar profiles were not read.'
        print(f"ERROR: {why} Not read: {totals['fetch_failed']}, incomplete: {totals['incomplete']}, "
              f"not processed: {len(researchers) - stop[1] if stop else 0}. "
              f"Articles that were fetched are saved.", file=sys.stderr)
        sys.exit(EXIT_INCOMPLETE)


if __name__ == "__main__":
    main()
