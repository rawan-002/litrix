"""
OpenAlex scraper for researchers who have NO Google Scholar profile.

=============================================================================
WHY THIS EXISTS (see LITRIX_AI_CHATBOT.md-adjacent planning notes, 2026-08-09)
=============================================================================
The existing "Scrape" button (scholar_new_papers.py, wired via
accounts/sync_views.py::trigger_new_papers_scrape) only covers researchers
with a Scholar_ID. Anyone with a confirmed Researcher.OpenAlex_AuthorID but
NO Scholar_ID was invisible to it entirely. This script closes that gap as
a THIRD step in the same job chain - scholar_new_papers.py is UNTOUCHED.

STRICT ISOLATION (non-negotiable, confirmed with the user):
    WHERE r."OpenAlex_AuthorID" IS NOT NULL
      AND (u."Scholar_ID" IS NULL OR u."Scholar_ID" = '')
A researcher with BOTH identifiers is Scholar's alone - never touched here,
never scraped twice. No identifier is ever guessed, searched for, or
created in this script - only identifiers already confirmed in the DB
(by the separate discovery/staging/merge pipeline) are used.

Unlike scholar_new_papers.py, this does NOT do a "stop at the first known
paper" cutoff - that optimization exists purely to save PAID SerpAPI
credits, and OpenAlex is free. Instead it fetches the researcher's full
work list every time and relies on upsert_work's own DOI/OpenAlexWorkID/
title dedup (see scrapers/orcid.py) to insert only genuinely new papers -
same end result ("only new papers land in the DB"), simpler mechanism.

FAILURE VISIBILITY (the actual bug this exists to not repeat): a raw
author-lookup call first records the author's real `works_count`. If the
full fetch afterward returns fewer works than a large gap would explain,
that researcher is flagged 'suspected_fetch_failure' rather than silently
reported as "found N papers" - and LastSyncedAt is deliberately NOT
updated for them, so the next run retries automatically instead of the
gap being mistaken for "this person just doesn't have more papers."

One researcher's exception never aborts the batch - it's caught, logged
into that researcher's own report entry, and the loop continues.

USAGE:
    python scrapers/openalex_new_papers.py --dry-run            # report only
    python scrapers/openalex_new_papers.py --apply              # all eligible
    python scrapers/openalex_new_papers.py --apply --user 106   # one researcher
"""
import sys
import time
import json
import argparse
from pathlib import Path
from datetime import date, datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
from orcid import (  # noqa: E402
    db, openalex_get, normalize_title,
    link_author, print_link_report, source_record_id_for_work, sync_work,
)
# orcid's own import above already put backend/ on sys.path (its
# sys.path.insert runs as a module-level side effect), so this resolves
# the same way scholar.py's own `from analytics import import_provenance`
# does -- Phase 3.2, Slice 5.
from analytics import import_provenance  # noqa: E402
import author_linking  # noqa: E402
from non_paper_filter import print_skipped, skipped_line  # noqa: E402

INTER_RESEARCHER_SLEEP = 0.6  # be gentle with OpenAlex's free/polite pool

# Phase 3.2, Slice 5 fix: a module-level constant (rather than inlining the
# Path computation inside main()) so tests can monkeypatch
# openalex_new_papers.REPORTS_DIR to a temp directory instead of writing
# real run-report JSON into the repo's own backend/reports/.
REPORTS_DIR = Path(__file__).resolve().parent.parent / 'reports'

# -----------------------------------------------------------------------------
# Pagination-status-aware works fetch
# -----------------------------------------------------------------------------
# Deliberately NOT a change to orcid.py's openalex_works_by_author_id() --
# that function has other live, already-committed call sites (orcid.py's own
# --openalex-id CLI path, an internal ORCID/OpenAlex merge helper, and
# scrapers/scopus.py) that this fix must not touch or risk. This is a
# separate, narrowly-scoped function used only by this script.
#
# The bug this exists to close: orcid.openalex_works_by_author_id() returns
# a bare list in ALL THREE of these cases, identically and silently:
#   (a) genuine completion (cursor/results ran out naturally)
#   (b) an openalex_get() call failed outright
#   (c) max_pages was exhausted while OpenAlex's own next_cursor said there
#       was still more data waiting (i.e. this specific author has more than
#       max_pages * per-page works)
# A caller has no way to tell (a) apart from (b)/(c) from the return value
# alone -- a truncated/failed fetch looks exactly like "this researcher
# genuinely has this many papers, no more."
PAGINATION_COMPLETE = 'pagination_complete'
PAGINATION_INCOMPLETE = 'pagination_incomplete'
FETCH_FAILED = 'fetch_failed'


def openalex_works_with_status(author_id, max_pages=10):
    """Same retrieval logic and endpoint as orcid.openalex_works_by_author_id()
    (per-page 200, cursor pagination), but returns (works, status) instead of
    a bare list. `status` is one of PAGINATION_COMPLETE / PAGINATION_INCOMPLETE
    / FETCH_FAILED -- see module-level note above for what each means. Only
    PAGINATION_COMPLETE means `works` is safe to treat as this author's full,
    current work list; the other two mean `works` (even if non-empty, from
    pages fetched before a later failure) must not be trusted as complete.
    """
    works = []
    cursor = "*"
    aid = author_id.strip()
    if not aid.startswith("A") and not aid.startswith("https://"):
        aid = "A" + aid.lstrip("A")
    for _ in range(max_pages):
        data = openalex_get("works", {
            "filter": f"author.id:{aid}",
            "per-page": 200,
            "cursor": cursor,
        })
        if not data:
            return works, FETCH_FAILED
        results = data.get("results") or []
        works.extend(results)
        cursor = (data.get("meta") or {}).get("next_cursor")
        if not cursor or not results:
            return works, PAGINATION_COMPLETE
        time.sleep(0.2)
    # max_pages exhausted while a cursor (and results) were still present on
    # the last page fetched -- there IS more data we chose not to fetch.
    return works, PAGINATION_INCOMPLETE


def _eligible_researchers(cur, only_user=None):
    where = (
        'r."OpenAlex_AuthorID" IS NOT NULL AND r."OpenAlex_AuthorID" != \'\' '
        'AND (u."Scholar_ID" IS NULL OR u."Scholar_ID" = \'\')'
    )
    params = []
    if only_user:
        where += ' AND u."UserID" = %s'
        params.append(only_user)
    cur.execute(f'''
        SELECT u."UserID", u."FullName_Ar", r."OpenAlex_AuthorID", u."TenantID"
        FROM "Users" u JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE u."UserType" = 'Researcher' AND {where}
        ORDER BY u."UserID"
    ''', params)
    return cur.fetchall()


def process_researcher(cur, user_id, name, openalex_id, apply_mode,
                        tenant_id=None, import_run_id=None, seen_source_record_ids=None):
    """Returns a run-report dict for this one researcher. Never raises -
    any failure is captured into the dict's error/status fields instead.

    Phase 3.2, Slice 5: tenant_id/import_run_id wire this into ImportRun/
    PaperImportRecord/PaperFieldProvenance, same batch pattern as
    scholar_new_papers.py (Slice 3). seen_source_record_ids is the WHOLE
    RUN's in-run dedup set (shared across every researcher this
    invocation processes), not just this one researcher's."""
    if seen_source_record_ids is None:
        seen_source_record_ids = set()
    started_at = datetime.now(timezone.utc).isoformat()
    record = {
        'researcher_id': user_id, 'name': name, 'identifier_used': openalex_id,
        'source': 'openalex', 'started_at': started_at, 'finished_at': None,
        'papers_found': 0, 'papers_new': 0, 'papers_updated': 0,
        'papers_failed': 0, 'status': None, 'error': None,
        'pagination_status': None,
        # Works that were not linked, and why (author_linking.report_line()).
        'papers_to_review': 0, 'papers_report_only': 0, 'papers_blocked': 0, 'link_report': [],
        # Works that are not papers (non_paper_filter.skipped_line()).
        'papers_skipped': 0, 'skipped_works': [],
    }
    if not apply_mode:
        record['new_works'] = []  # every work that is not stored yet, with its decision
    try:
        author = openalex_get(f'authors/{openalex_id}')
        expected_count = (author or {}).get('works_count')

        works, pagination_status = openalex_works_with_status(openalex_id)
        record['papers_found'] = len(works)
        record['pagination_status'] = pagination_status

        # Gate 1 (new): the fetch itself must have completed cleanly. A
        # truncated or failed fetch returns the exact same shape as a
        # genuine result -- pagination_status is the only thing that tells
        # them apart. This catches both an outright API failure AND an
        # author with more works than max_pages*per-page can reach (neither
        # of which the works_count comparison below is guaranteed to catch:
        # see openalex_works_with_status()'s docstring).
        if pagination_status != PAGINATION_COMPLETE:
            record['status'] = 'suspected_fetch_failure'
            record['error'] = (
                f'works fetch did not complete cleanly (pagination_status='
                f'{pagination_status}, papers_found_so_far={len(works)}) - '
                f'treating as an unreliable fetch, not a real result. '
                f'LastSyncedAt will NOT be updated so the next run retries.'
            )
            record['finished_at'] = datetime.now(timezone.utc).isoformat()
            return record

        # Gate 2 (pre-existing): the exact failure mode from the 2026-08-09
        # session: a fetch that COMPLETES (per Gate 1) but silently returns
        # far fewer works than the author actually has, e.g. because the
        # author-lookup and works-list calls saw an inconsistent snapshot.
        # A wide gap (not just "one less than expected") is the signal -
        # OpenAlex's works_count itself can be a hair stale, so don't flag
        # on trivial differences. Independent of Gate 1 - either can fire
        # on its own.
        if expected_count and len(works) < expected_count * 0.5:
            record['status'] = 'suspected_fetch_failure'
            record['error'] = (
                f'author reports works_count={expected_count} but fetch '
                f'returned only {len(works)} - treating as an unreliable '
                f'fetch, not a real result. LastSyncedAt will NOT be '
                f'updated so the next run retries.'
            )
            record['finished_at'] = datetime.now(timezone.utc).isoformat()
            return record

        member = author_linking.load_member(cur.connection, user_id, openalex_id=openalex_id)

        def count(result, w):
            skipped = result['action'] == 'skipped'
            if not apply_mode and (result['was_new'] or skipped and not result['paper_id']):
                line = skipped_line(w, result.get('reason'))
                record['new_works'].append({
                    'title': line['title'], 'doi': line['doi'], 'year': w.get('publication_year'),
                    'type': line['type'], 'decision': result['action'],
                    'reason': line['reason'] or (result['report'] or {}).get('reason')})
            if skipped:
                record['papers_skipped'] += 1
                record['skipped_works'].append(skipped_line(w, result['reason'], result['paper_id']))
                return
            stored = result['was_new'] and result['action'] != author_linking.REPORT
            if stored or not result['was_new']:
                record['papers_new' if stored else 'papers_updated'] += 1
            if result['report']:
                record['link_report'].append(result['report'])
                record[{author_linking.REVIEW: 'papers_to_review', author_linking.REPORT: 'papers_report_only',
                        author_linking.BLOCKED: 'papers_blocked'}[result['action']]] += 1

        for w in works:
            if not apply_mode:
                # The same decision as --apply, so the preview is honest. Reads only.
                count(sync_work(cur, w, member, 'openalex_author_id', apply=False), w)
                continue
            title = (w.get('title') or '').strip()
            norm = normalize_title(title) if title else ''
            source_record_id = source_record_id_for_work(w, norm)
            if source_record_id in seen_source_record_ids:
                print(f'    duplicate in run, skipped (no record): {source_record_id}')
                continue
            seen_source_record_ids.add(source_record_id)

            try:
                cur.execute('SAVEPOINT sp_researcher_paper')
                result = sync_work(
                    cur, w, member, 'openalex_author_id', tenant_id=tenant_id,
                    import_run_id=import_run_id, source_record_id=source_record_id, link=link_author,
                )
                if result['action'] == 'skipped':
                    cur.execute('ROLLBACK TO SAVEPOINT sp_researcher_paper')
                else:
                    cur.execute('RELEASE SAVEPOINT sp_researcher_paper')
                count(result, w)
            except Exception as e:
                cur.execute('ROLLBACK TO SAVEPOINT sp_researcher_paper')
                record['papers_failed'] += 1
                print(f'    [error] one paper for {name}: {e}')
                if import_run_id is not None:
                    try:
                        import_provenance.record_failure_independently_psycopg2(
                            db, import_run_id, tenant_id, user_id, source_record_id,
                            'FAILED', f"{type(e).__name__}: {e}"[:500],
                        )
                    except Exception as record_exc:
                        print(f'    WARNING: failed to record FAILED for {source_record_id}: '
                              f'{type(record_exc).__name__}: {record_exc}', file=sys.stderr)

        if apply_mode:
            cur.execute('UPDATE "Researcher" SET "LastSyncedAt" = NOW() WHERE "UserID" = %s', [user_id])
        record['status'] = 'applied' if apply_mode else 'dry_run'
    except Exception as e:
        record['status'] = 'error'
        record['error'] = f'{type(e).__name__}: {e}'

    record['finished_at'] = datetime.now(timezone.utc).isoformat()
    return record


def print_new_works(lines):
    """Dry run: every work that is not stored yet and what --apply would do."""
    if lines:
        print(f"\nNew works: {len(lines)}")
    for n in lines or []:
        print(f"  [{n['decision']}] {(n['title'] or '-')[:90]!r} | DOI {n['doi'] or '-'} | "
              f"{n['year'] or '-'} | type {n['type'] or '-'} | {n['reason'] or 'strong evidence'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true',
                      help='Fetch + report what WOULD happen. Writes nothing.')
    mode.add_argument('--apply', action='store_true',
                      help='Insert new papers + author links, update LastSyncedAt.')
    ap.add_argument('--user', type=int, default=None, help='One researcher only (UserID).')
    args = ap.parse_args()

    conn = db()
    cur = conn.cursor()
    researchers = _eligible_researchers(cur, only_user=args.user)
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN'} | "
          f"OpenAlex-only eligible researchers: {len(researchers)}\n")

    # Phase 3.2, Slice 5: --user mode targets exactly ONE researcher -- a
    # NULL tenant for THAT researcher means this run could never do
    # anything, so it fails immediately (same as orcid.py's single-subject
    # rule). Batch mode (no --user) instead SKIPS just that one researcher
    # in the loop below and keeps going with the others. Deliberately
    # OUTSIDE the try/except BaseException below, so the crash handler
    # there never re-closes this same run. --dry-run never reaches here
    # (no writes, no ImportRun, per the explicit "dry-run writes nothing"
    # decision).
    run_tenant_id = None
    if args.apply and args.user:
        run_tenant_id = import_provenance.resolve_tenant_for_user_psycopg2(cur, args.user)
        if run_tenant_id is None:
            failed_run_id = import_provenance.create_and_commit_import_run_psycopg2(
                db, tenant_id=None, initiated_by_user_id=None, import_type='OPENALEX')
            import_provenance.record_tenant_resolution_failure_psycopg2(
                db, failed_run_id, args.user, "TenantID is NULL")
            print(f"UserID {args.user}: TenantID could not be resolved -- aborting.")
            cur.close()
            conn.close()
            sys.exit(1)

    run_log = []
    # Run-level error list (NULL-tenant skips) -- joined into
    # ImportRun.ErrorSummary at close. Separate from per-paper FAILED
    # PaperImportRecord rows.
    errors = []
    import_run_id = None
    # In-run dedup across the WHOLE batch run, all researchers -- same
    # reasoning as scholar_new_papers.py's own seen_source_record_ids.
    seen_source_record_ids = set()

    try:
        if args.apply:
            # Phase 3.2, Slice 5: one ImportRun per invocation, created
            # BEFORE any write. --dry-run never reaches this branch at
            # all -- no ImportRun, no records, no papers.
            config_snapshot = {
                "script": "openalex_new_papers",
                "mode": "batch",
                "user": args.user,
            }
            import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
                db, tenant_id=run_tenant_id, initiated_by_user_id=None,
                import_type='OPENALEX', config_snapshot=config_snapshot)

        for i, (user_id, name, openalex_id, tenant_id) in enumerate(researchers):
            if i:
                time.sleep(INTER_RESEARCHER_SLEEP)

            if args.apply and tenant_id is None:
                # Phase 3.2, Slice 5: never insert a NULL TenantID into
                # ResearchPaper -- skip BEFORE any OpenAlex call for them.
                errors.append(f"UID {user_id}: TenantID is NULL")
                print(f"[skip] {name} (UID {user_id}) — TenantID is NULL")
                continue

            record = process_researcher(
                cur, user_id, name, openalex_id, args.apply,
                tenant_id=tenant_id, import_run_id=import_run_id,
                seen_source_record_ids=seen_source_record_ids,
            )
            if args.apply:
                conn.commit()  # per-researcher commit -> safe to interrupt/resume
            run_log.append(record)

            label = record['status']
            print(f"[{label}] {name} (UID {user_id}, {openalex_id}): "
                  f"found={record['papers_found']} new={record['papers_new']} "
                  f"updated={record['papers_updated']} failed={record['papers_failed']} "
                  f"to_review={record['papers_to_review']} report_only={record['papers_report_only']} "
                  f"blocked={record['papers_blocked']} skipped={record['papers_skipped']}"
                  + (f" -- {record['error']}" if record['error'] else ''))
            print_new_works(record.get('new_works'))
            print_link_report(record['link_report'])
            print_skipped(record['skipped_works'])

        today = date.today().isoformat()
        out_path = REPORTS_DIR / (
            f"openalex_new_papers_{today}{'_apply' if args.apply else '_dryrun'}.json"
        )
        out_path.parent.mkdir(exist_ok=True)
        with open(out_path, 'w', encoding='utf-8') as f:
            json.dump({'mode': 'apply' if args.apply else 'dry_run', 'runs': run_log}, f,
                       ensure_ascii=False, indent=2)

        n_ok = sum(1 for r in run_log if r['status'] in ('dry_run', 'applied'))
        n_suspect = sum(1 for r in run_log if r['status'] == 'suspected_fetch_failure')
        n_err = sum(1 for r in run_log if r['status'] == 'error')
        total_new = sum(r['papers_new'] for r in run_log)
        total_updated = sum(r['papers_updated'] for r in run_log)
        total_failed_papers = sum(r['papers_failed'] for r in run_log)
        print(f"\nWrote {out_path}")
        print(f"{n_ok} ok, {n_suspect} suspected fetch failures (not retried automatically "
              f"until next run), {n_err} errored")
        print(f"Papers: {total_new} new, {total_updated} enriched, {total_failed_papers} failed, "
              f"{sum(r['papers_skipped'] for r in run_log)} skipped (not papers)")
        if not args.apply:
            print('This was a DRY RUN - no database writes happened. Pass --apply to write.')

        if args.apply:
            import_provenance.close_import_run_with_aggregate_counts_psycopg2(
                db, import_run_id, 'COMPLETED',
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
                print(f"  WARNING: failed to close ImportRun {import_run_id} "
                      f"as FAILED: {type(close_exc).__name__}: {close_exc}", file=sys.stderr)
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == '__main__':
    main()
