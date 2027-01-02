import os
import subprocess
import threading
import uuid
from pathlib import Path
from django.db import connection
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from analytics.stats import ACTIVE_USER_SQL


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
BACKEND_DIR = PROJECT_ROOT / 'backend'
SCRAPER_DIR = BACKEND_DIR / 'scrapers'

# Don't re-scrape researchers who already have papers on every whim — it
# burns SerpAPI quota and rarely finds anything new within a week. Enforced
# in two places: the trigger_sync API (409 unless force=true) and the
# scraper scripts themselves (so a direct CLI call can't bypass it).
SYNC_COOLDOWN_DAYS = 7

# Seconds each script of a job may run.
SCRAPER_TIMEOUT = 600
CITATION_REFRESH_TIMEOUT = 3600
NEW_PAPERS_TIMEOUT = 3600
VERIFY_TIMEOUT = 1800
OPENALEX_NEW_PAPERS_TIMEOUT = 3600   # every active member with an OpenAlex ID, about 25 minutes
OPENALEX_INSTITUTION_TIMEOUT = 1800

# The longest a job of each source can be 'queued' or 'running': all its script
# timeouts, plus a margin for starting, killing and saving. The verification
# after a single scrape is not in it: the job's final status is saved before it.
_JOB_MARGIN = 900
JOB_TIME_LIMITS = {
    'scholar': SCRAPER_TIMEOUT + _JOB_MARGIN,
    'orcid': SCRAPER_TIMEOUT + _JOB_MARGIN,
    'manual': SCRAPER_TIMEOUT + _JOB_MARGIN,
    'citations': CITATION_REFRESH_TIMEOUT + _JOB_MARGIN,
    'scrape_new': (NEW_PAPERS_TIMEOUT + OPENALEX_NEW_PAPERS_TIMEOUT + OPENALEX_INSTITUTION_TIMEOUT
                   + 2 * VERIFY_TIMEOUT) + _JOB_MARGIN,
}


def fail_dead_jobs():
    """Mark the jobs that died with the server as failed. A job runs on a thread
    of the web process, so a restart leaves its row at 'queued' or 'running'
    forever, and that row keeps the button disabled. A job with another source is
    left alone: its run time is not known."""
    with connection.cursor() as cur:
        cur.execute('''
            UPDATE "SyncJob" sj
            SET "Status" = 'failed', "FinishedAt" = NOW(),
                "ErrorMessage" = 'Stopped: the server restarted during this job'
            FROM unnest(%s::text[], %s::int[]) AS l(source, seconds)
            WHERE sj."Source" = l.source AND sj."Status" IN ('queued', 'running')
              AND COALESCE(sj."StartedAt", sj."CreatedAt") < NOW() - l.seconds * INTERVAL '1 second'
        ''', [list(JOB_TIME_LIMITS), list(JOB_TIME_LIMITS.values())])


def check_sync_eligibility(user_id: int) -> dict:
    """Decide whether a researcher should be (re-)scraped. Returns a dict:
    eligible (bool), reason (code), last_synced_at, papers_count,
    cooldown_until (ISO datetime when the cooldown expires)."""
    with connection.cursor() as cur:
        cur.execute('''
            SELECT
                r."LastSyncedAt",
                (SELECT COUNT(*) FROM "Authors" a WHERE a."UserID" = %s) AS papers
            FROM "Users" u
            LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
            WHERE u."UserID" = %s
        ''', [user_id, user_id])
        row = cur.fetchone()

    if not row:
        return {
            'eligible': False, 'reason': 'user_not_found',
            'last_synced_at': None, 'papers_count': 0,
            'cooldown_until': None,
        }

    last_synced, papers = row[0], row[1] or 0

    # Never synced and no papers → first-time sync, always eligible.
    if last_synced is None and papers == 0:
        return {
            'eligible': True, 'reason': 'first_time',
            'last_synced_at': None, 'papers_count': 0,
            'cooldown_until': None,
        }

    # Papers but no LastSyncedAt → they were imported some other way.
    # Treat as needing a sync, but flag the reason for the caller.
    if last_synced is None:
        return {
            'eligible': True, 'reason': 'unsynced_with_papers',
            'last_synced_at': None, 'papers_count': papers,
            'cooldown_until': None,
        }

    from datetime import timedelta
    from django.utils import timezone
    cooldown_until = last_synced + timedelta(days=SYNC_COOLDOWN_DAYS)
    in_cooldown = timezone.now() < cooldown_until

    return {
        'eligible': not in_cooldown,
        'reason': 'in_cooldown' if in_cooldown else 'cooldown_elapsed',
        'last_synced_at': last_synced.isoformat(),
        'papers_count': papers,
        'cooldown_until': cooldown_until.isoformat(),
    }


def _maybe_verify_after_scrape(run_token):
    """Phase 3.6, Slice 3: looks up the ImportRun THIS invocation of
    scholar.py/orcid.py created, by its own --run-token -- never "the most
    recent ImportRun for this user", which a concurrent sync for the same
    researcher could race -- and runs affiliation_verifier.py --import-run
    against it, ONLY if that run actually created or updated at least one
    paper. Returns a dict recorded verbatim into SyncJob.Metadata
    ['verification']; never raises (a verification problem must never be
    mistaken for a failure of the scrape itself, which has already
    completed by the time this runs).

    Not called for source='manual' -- manual.py verifies itself in-process
    (see scrapers/manual.py's own _maybe_verify_created_or_updated_papers()),
    since it has no run-token lookup to perform (it already holds its own
    import_run_id as a local variable)."""
    if not run_token:
        return {'ran': False, 'reason': 'no_run_token'}

    connection.close()
    try:
        with connection.cursor() as cur:
            cur.execute(
                'SELECT "ImportRunID" FROM "ImportRun" '
                '''WHERE "ConfigurationSnapshot"->>'run_token' = %s''',
                [run_token],
            )
            row = cur.fetchone()
        if not row:
            return {'ran': False, 'reason': 'import_run_not_found_for_run_token'}
        import_run_id = row[0]

        with connection.cursor() as cur:
            cur.execute(
                'SELECT COUNT(*) FROM "PaperImportRecord" '
                '''WHERE "ImportRunID" = %s AND "OperationType" IN ('CREATED', 'UPDATED')''',
                [import_run_id],
            )
            touched_count = cur.fetchone()[0]
        if touched_count == 0:
            return {'ran': False, 'reason': 'no_created_or_updated_papers', 'import_run_id': import_run_id}
    except Exception as e:
        return {'ran': False, 'reason': f'lookup_failed: {e}'[:300]}

    connection.close()
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    verifier_script = str(BACKEND_DIR / 'affiliation_verifier.py')
    try:
        result = subprocess.run(
            ['python', verifier_script, '--apply', '--import-run', str(import_run_id)],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            env=env, timeout=VERIFY_TIMEOUT, cwd=str(PROJECT_ROOT),
        )
        return {'ran': True, 'import_run_id': import_run_id, 'returncode': result.returncode}
    except subprocess.TimeoutExpired:
        return {'ran': True, 'import_run_id': import_run_id, 'returncode': None, 'error': 'timeout'}
    except Exception as e:
        return {'ran': True, 'import_run_id': import_run_id, 'returncode': None, 'error': str(e)[:300]}
    finally:
        connection.close()


# scholar_new_papers.py: some Scholar profiles were not read. What was fetched is
# saved, so the next steps still run, but the job is not reported as completed.
EXIT_INCOMPLETE = 3


def _failure_message(result):
    """What the Sync page shows for a failed step: the script's own last
    "ERROR: ..." line, else the end of stderr."""
    stderr = (result.stderr or '').strip()
    told = [line[7:].strip() for line in stderr.splitlines() if line.startswith('ERROR: ')]
    return (told[-1] if told else stderr[-500:]) or f'The script stopped with exit code {result.returncode}.'


def _run_scraper(job_id, source, args, run_token=None):
    with connection.cursor() as cur:
        cur.execute(
            'UPDATE "SyncJob" SET "Status" = %s, "StartedAt" = NOW() WHERE "JobID" = %s',
            ['running', job_id],
        )

    script_map = {
        'scholar': str(SCRAPER_DIR / 'scholar.py'),
        'orcid':   str(SCRAPER_DIR / 'orcid.py'),
        'manual':  str(SCRAPER_DIR / 'manual.py'),
    }
    script = script_map.get(source)
    if not script:
        with connection.cursor() as cur:
            cur.execute(
                'UPDATE "SyncJob" SET "Status" = %s, "FinishedAt" = NOW(), '
                '"ErrorMessage" = %s WHERE "JobID" = %s',
                ['failed', f'Unknown source: {source}', job_id],
            )
        return

    cmd = ['python', script] + args
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'

    # Phase 3.6, Slice 3 fix: run the verifier step only if the scrape
    # itself succeeded AND the source is one that needs this wrapper to
    # trigger it at all (manual.py handles this itself). `will_verify`
    # decides whether a SECOND, separate update happens below, after the
    # scrape's own Status/FinishedAt/ErrorMessage/stdout_tail are already
    # written -- a SyncJob must never sit at 'running' for the whole
    # duration of a step (affiliation_verifier.py, up to 30 min) the job
    # list doesn't need to block on.
    will_verify = False

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding='utf-8', errors='replace',
            env=env, timeout=SCRAPER_TIMEOUT, cwd=str(PROJECT_ROOT),
        )
        ok = result.returncode == 0

        if not ok:
            verification = {'ran': False, 'reason': 'scrape_did_not_succeed'}
        elif source not in ('scholar', 'orcid'):
            verification = {'ran': False, 'reason': 'not_applicable_for_source'}
        else:
            will_verify = True
            verification = {'status': 'queued'}

        # Same idle-connection reasoning as everywhere else in this file --
        # closed right before the write that actually matters.
        connection.close()
        with connection.cursor() as cur:
            cur.execute('''
                UPDATE "SyncJob"
                SET "Status" = %s,
                    "FinishedAt" = NOW(),
                    "ErrorMessage" = %s,
                    "Metadata" = COALESCE("Metadata", '{}'::jsonb) || jsonb_build_object(
                        'stdout_tail', %s,
                        'verification', %s::jsonb
                    )
                WHERE "JobID" = %s
            ''', [
                'completed' if ok else 'failed',
                None if ok else _failure_message(result),
                (result.stdout or '')[-2000:],
                __import__('json').dumps(verification),
                job_id,
            ])
    except subprocess.TimeoutExpired:
        with connection.cursor() as cur:
            cur.execute(
                'UPDATE "SyncJob" SET "Status" = %s, "FinishedAt" = NOW(), '
                '"ErrorMessage" = %s WHERE "JobID" = %s',
                ['failed', 'Timeout (10min)', job_id],
            )
        return
    except Exception as e:
        with connection.cursor() as cur:
            cur.execute(
                'UPDATE "SyncJob" SET "Status" = %s, "FinishedAt" = NOW(), '
                '"ErrorMessage" = %s WHERE "JobID" = %s',
                ['failed', str(e), job_id],
            )
        return

    if not will_verify:
        return

    # Phase 3.6, Slice 3 fix: the scrape's own Status/FinishedAt are
    # ALREADY committed above -- everything from here on touches ONLY
    # Metadata.verification, via a plain merge (COALESCE(...) || ...)
    # that can never clobber Status/FinishedAt/ErrorMessage. A problem
    # anywhere in this block (including inside _maybe_verify_after_scrape,
    # though it already never raises) must never flip an already-correct
    # 'completed' SyncJob to 'failed' -- so it is caught here, separately
    # from the scrape's own except blocks above, and simply logged.
    try:
        final_verification = _maybe_verify_after_scrape(run_token)
    except Exception as e:
        final_verification = {'ran': False, 'reason': f'unexpected_error: {e}'[:300]}

    try:
        connection.close()
        with connection.cursor() as cur:
            cur.execute('''
                UPDATE "SyncJob"
                SET "Metadata" = COALESCE("Metadata", '{}'::jsonb) || jsonb_build_object(
                    'verification', %s::jsonb
                )
                WHERE "JobID" = %s
            ''', [__import__('json').dumps(final_verification), job_id])
    except Exception:
        pass


@api_view(['POST'])
def trigger_sync(request):
    if not request.user.has_litrix_perm('trigger_sync'):
        return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

    target_user_id = request.data.get('user_id')
    source = request.data.get('source', 'scholar')
    # Explicit cooldown bypass — any truthy value works (true, 1, "true").
    force = bool(request.data.get('force', False))

    if not target_user_id:
        return Response({'error': 'user_id required'}, status=400)

    with connection.cursor() as cur:
        cur.execute('''
            SELECT "Scholar_ID", "Orcid_ID", "FullName_Ar"
            FROM "Users" WHERE "UserID" = %s
        ''', [target_user_id])
        row = cur.fetchone()
        if not row:
            return Response({'error': 'User not found'}, status=404)
        scholar_id, orcid_id, name_ar = row

    if source == 'scholar' and not scholar_id:
        return Response({'error': 'User has no Scholar_ID'}, status=400)
    if source == 'orcid' and not orcid_id:
        return Response({'error': 'User has no ORCID'}, status=400)

    # Cooldown gate — protects the SerpAPI quota. Returns enough metadata
    # for the frontend to render a meaningful "Force re-sync" prompt.
    eligibility = check_sync_eligibility(int(target_user_id))
    if not eligibility['eligible'] and not force:
        return Response(
            {
                'error': 'in_cooldown',
                'message': (
                    f'Researcher was last synced recently and has '
                    f'{eligibility["papers_count"]} papers stored. '
                    f'Send force=true to override.'
                ),
                **eligibility,
            },
            status=status.HTTP_409_CONFLICT,
        )

    # Phase 3.6, Slice 3: generated here (not read back from the scraper's
    # own output) so _run_scraper() can look up exactly the ImportRun THIS
    # invocation creates afterwards, without relying on "the most recent
    # ImportRun for this user" -- a concurrent sync for the same researcher
    # would race that lookup. Passed to every source uniformly; manual.py
    # accepts and ignores it (see its own --run-token no-op comment).
    run_token = str(uuid.uuid4())

    if source == 'scholar':
        args = [scholar_id, str(target_user_id)]
    elif source == 'orcid':
        args = ['--orcid', orcid_id, '--user', str(target_user_id)]
    else:
        args = ['--uid', str(target_user_id)]
    args += ['--run-token', run_token]

    # Pass --force through: the scraper enforces the same cooldown itself,
    # so without it the script refuses to call SerpAPI even if the API
    # layer let the request through (CLI, test scripts).
    if force:
        args.append('--force')

    with connection.cursor() as cur:
        # %s::jsonb cast needed — Postgres won't implicitly cast TEXT → JSONB.
        # See _kickoff_initial_sync in views.py for the full reasoning.
        cur.execute('''
            INSERT INTO "SyncJob" (
                "TenantID", "UserID", "TriggeredBy", "Source", "Status", "Metadata"
            )
            VALUES (%s, %s, %s, %s, 'queued', %s::jsonb)
            RETURNING "JobID"
        ''', [
            request.user.tenant_id, target_user_id, request.user.user_id, source,
            # Audit trail: was this forced, and what was the prior state?
            __import__('json').dumps({
                'force': force,
                'prior_papers_count': eligibility['papers_count'],
                'prior_last_synced_at': eligibility['last_synced_at'],
            }),
        ])
        job_id = cur.fetchone()[0]

    threading.Thread(
        target=_run_scraper, args=(job_id, source, args, run_token), daemon=True,
    ).start()

    return Response({
        'job_id': job_id,
        'message': 'Sync started',
        'force': force,
        'prior_papers_count': eligibility['papers_count'],
    }, status=201)


def _run_project_script(job_id, steps, incomplete_ok=None, may_fail=()):
    """Background runner for repo-level maintenance jobs built from sequential
    steps. `steps` is a list of (label, script_path, args, timeout) tuples;
    they run in order and a failure aborts the chain, with two exceptions: the job
    fails, but the next steps run. EXIT_INCOMPLETE from a step in `incomplete_ok`
    ({label: what to add to its message}), and any failure of a step in `may_fail`.
    Lifecycle mirrors _run_scraper (queued → running → completed/failed), with each step's
    stdout tail captured into Metadata."""
    with connection.cursor() as cur:
        cur.execute(
            'UPDATE "SyncJob" SET "Status" = %s, "StartedAt" = NOW() WHERE "JobID" = %s',
            ['running', job_id],
        )
    # This thread's Django connection would otherwise sit open-but-idle for
    # the entire subprocess chain below (each step can legitimately run for
    # many minutes) - Neon (and most managed Postgres) drops idle
    # connections after a while, which surfaced as a real
    # "SSL connection has been closed unexpectedly" crash on the FINAL
    # status write after a long chain (2026-08-10). Closing here is safe -
    # Django transparently opens a fresh connection the next time this
    # thread's `connection` is used (the final UPDATE below), regardless of
    # how long the steps took.
    connection.close()

    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'

    incomplete_ok = incomplete_ok or {}
    tails = []
    status_final, error_msg = 'completed', None
    for label, script_path, args, timeout in steps:
        cmd = ['python', str(script_path)] + args
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding='utf-8', errors='replace',
                env=env, timeout=timeout, cwd=str(PROJECT_ROOT),
            )
            tails.append(f'=== {label} ===\n' + (result.stdout or '')[-1500:])
            if result.returncode != 0:
                status_final = 'failed'
                incomplete = label in incomplete_ok and result.returncode == EXIT_INCOMPLETE
                message = f'[{label}] ' + _failure_message(result)
                if incomplete:
                    message += f' {incomplete_ok[label]}'
                error_msg = f'{error_msg} {message}' if error_msg else message
                if incomplete or label in may_fail:
                    continue
                break
        except subprocess.TimeoutExpired:
            status_final = 'failed'
            error_msg = f"{error_msg or ''} [{label}] Timeout ({timeout // 60}min)".strip()
            if label not in may_fail:
                break
        except Exception as e:
            status_final = 'failed'
            error_msg = f"{error_msg or ''} [{label}] {e}".strip()
            if label not in may_fail:
                break

    # Same reasoning as above - the connection may have gone idle-stale
    # again over however long the loop just took; force a fresh one before
    # the write that actually matters (recording the outcome).
    connection.close()
    with connection.cursor() as cur:
        cur.execute('''
            UPDATE "SyncJob"
            SET "Status" = %s,
                "FinishedAt" = NOW(),
                "ErrorMessage" = %s,
                "Metadata" = jsonb_set(
                    COALESCE("Metadata", '{}'::jsonb),
                    '{stdout_tail}',
                    to_jsonb(%s::text)
                )
            WHERE "JobID" = %s
        ''', [status_final, error_msg, '\n\n'.join(tails)[-3000:], job_id])


def _run_citation_refresh(job_id, args):
    """citations/refresh_hybrid.py — refreshes citation numbers only on
    existing papers; never inserts papers or touches Authors links."""
    _run_project_script(job_id, [
        ('citation-refresh',
         BACKEND_DIR / 'citations' / 'refresh_hybrid.py', args, CITATION_REFRESH_TIMEOUT),
    ])


def _run_new_papers_scrape(job_id, args, user_id=None):
    """Scrape new papers, then verify their affiliation — scraping must
    always be followed by the affiliation check (user requirement).

    Step 1 (scholar_new_papers.py) fetches each researcher's Scholar profile
    newest-first and stops at the first paper more than a year older than their
    latest stored PubYear; existing papers and LastSyncedAt are left alone. Step 2 runs the
    multi-tier Al-Baha check (OpenAlex → Crossref → PDF → publisher HTML) over
    the still-unverified Scholar papers, including whatever step 1 inserted.
    Confirmed non-Al-Baha papers get AffiliationVerified=FALSE and drop out of
    the dashboards; unresolvable ones stay NULL for manual review.

    Step 3 (openalex_new_papers.py --include-scholar-members) reads the OpenAlex
    works of every active member with a confirmed Researcher.OpenAlex_AuthorID, with
    or without a Scholar_ID: free, so it still finds papers when the SerpAPI searches
    have run out. It changes no citation counts, and no LastSyncedAt of a member with
    a Scholar_ID.

    Step 4 (openalex_new_papers.py --institution) reads the works of the university
    itself, for papers that OpenAlex put on another author profile than the member's.
    Skipped for a run of one researcher. When it fails, the job says so and step 5
    still runs.

    Step 5 mirrors step 2 exactly, for the OpenAlex-sourced papers steps 3 and 4
    just inserted: a paper existing under a researcher's name is NOT the same
    claim as "this paper is actually Al-Baha's" (the whole reason step 2
    exists for Scholar) - that risk applies identically to OpenAlex-sourced
    papers, so it gets the same multi-tier check, just filtered to
    --source OpenAlex instead of Scholar. affiliation_verifier.py already
    accepts 'OpenAlex' as a --source value (no changes needed there).

    A failed step still aborts the rest, except step 1 when it could not read every
    Scholar profile (EXIT_INCOMPLETE) and step 4.
    """
    openalex_args = ['--apply', '--include-scholar-members']
    if user_id:
        openalex_args += ['--user', str(user_id)]
    institution = [] if user_id else [
        ('scrape-new-papers-openalex-institution',
         BACKEND_DIR / 'scrapers' / 'openalex_new_papers.py', ['--apply', '--institution'],
         OPENALEX_INSTITUTION_TIMEOUT),
    ]
    _run_project_script(job_id, [
        ('scrape-new-papers',
         BACKEND_DIR / 'scrapers' / 'scholar_new_papers.py', args, NEW_PAPERS_TIMEOUT),
        ('affiliation-verify',
         BACKEND_DIR / 'affiliation_verifier.py',
         ['--apply', '--source', 'Scholar'], VERIFY_TIMEOUT),
        ('scrape-new-papers-openalex',
         BACKEND_DIR / 'scrapers' / 'openalex_new_papers.py', openalex_args, OPENALEX_NEW_PAPERS_TIMEOUT),
        *institution,
        ('affiliation-verify-openalex',
         BACKEND_DIR / 'affiliation_verifier.py',
         ['--apply', '--source', 'OpenAlex'], VERIFY_TIMEOUT),
    ], incomplete_ok={
        'scrape-new-papers': 'Google Scholar was not read completely. '
                             'The next steps search OpenAlex and do not need it.',
    }, may_fail=('scrape-new-papers-openalex-institution',))


@api_view(['POST'])
def trigger_citation_refresh(request):
    """POST /api/auth/sync/refresh-citations/

    Body (all optional): scope ('missing' default, or 'all' to re-refresh
    every paper), serp_budget (int >= 0, default 0 = OpenAlex only; caps
    paid SerpAPI calls), openalex_search_budget (int >= 0, default 0 = no
    title searches; caps paid OpenAlex title-search calls — DOI lookups stay
    free/uncapped),
    user_id (restrict to one researcher).

    Citation numbers only — the script never inserts papers, edits metadata,
    touches Authors links, or modifies Researcher.CitationsByYear (the
    dashboard's author-level graph stays Scholar-owned).
    """
    if not request.user.has_litrix_perm('trigger_sync'):
        return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

    scope = request.data.get('scope', 'missing')
    if scope not in ('missing', 'all'):
        return Response({'error': "scope must be 'missing' or 'all'"}, status=400)

    try:
        serp_budget = max(0, int(request.data.get('serp_budget', 0)))
    except (TypeError, ValueError):
        return Response({'error': 'serp_budget must be an integer'}, status=400)
    # Server-side ceiling so a UI typo can't burn the whole quota.
    serp_budget = min(serp_budget, 500)

    try:
        openalex_search_budget = max(0, int(request.data.get('openalex_search_budget', 0)))
    except (TypeError, ValueError):
        return Response({'error': 'openalex_search_budget must be an integer'}, status=400)
    # Server-side ceiling: OpenAlex's own $1/day free budget covers ~1,000
    # paid search calls, so stay comfortably under that even on a UI typo.
    openalex_search_budget = min(openalex_search_budget, 900)

    user_id = request.data.get('user_id')

    # One refresh at a time — a concurrent run just duplicates API calls
    # (and SerpAPI spend) for nothing.
    fail_dead_jobs()
    with connection.cursor() as cur:
        cur.execute('''
            SELECT "JobID" FROM "SyncJob"
            WHERE "Source" = 'citations' AND "Status" IN ('queued', 'running')
            LIMIT 1
        ''')
        running = cur.fetchone()
    if running:
        return Response(
            {'error': 'already_running',
             'message': f'Citation refresh job #{running[0]} is still running.'},
            status=status.HTTP_409_CONFLICT,
        )

    args = ['--apply']
    if scope == 'all':
        args.append('--all')
    if serp_budget > 0:
        args += ['--serp-budget', str(serp_budget)]
    else:
        args.append('--no-serp')
    args += ['--openalex-search-budget', str(openalex_search_budget)]
    if user_id:
        args += ['--user', str(int(user_id))]

    with connection.cursor() as cur:
        cur.execute('''
            INSERT INTO "SyncJob" (
                "TenantID", "UserID", "TriggeredBy", "Source", "Status", "Metadata"
            )
            VALUES (%s, %s, %s, 'citations', 'queued', %s::jsonb)
            RETURNING "JobID"
        ''', [
            request.user.tenant_id,
            int(user_id) if user_id else None,
            request.user.user_id,
            __import__('json').dumps({
                'scope': scope,
                'serp_budget': serp_budget,
                'openalex_search_budget': openalex_search_budget,
            }),
        ])
        job_id = cur.fetchone()[0]

    threading.Thread(
        target=_run_citation_refresh, args=(job_id, args), daemon=True,
    ).start()

    return Response({
        'job_id': job_id,
        'message': 'Citation refresh started',
        'scope': scope,
        'serp_budget': serp_budget,
        'openalex_search_budget': openalex_search_budget,
    }, status=201)


@api_view(['POST'])
def trigger_new_papers_scrape(request):
    """POST /api/auth/sync/scrape-new/

    Incremental scrape of new papers only (user requirement): for every
    researcher with a Scholar_ID, fetch their profile newest-first and stop
    at the first paper older than their latest stored one. Only genuinely-new
    papers are inserted; existing ones are never re-downloaded.

    Body (optional): serp_budget (int, default 100 — caps SerpAPI calls; a
    researcher with no new papers costs exactly 1) and user_id (restrict to
    one researcher).
    """
    if not request.user.has_litrix_perm('trigger_sync'):
        return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

    try:
        serp_budget = max(1, int(request.data.get('serp_budget', 100)))
    except (TypeError, ValueError):
        return Response({'error': 'serp_budget must be an integer'}, status=400)
    serp_budget = min(serp_budget, 500)

    user_id = request.data.get('user_id')

    # One incremental scrape at a time — concurrent runs race on the same
    # researchers and double the SerpAPI spend.
    fail_dead_jobs()
    with connection.cursor() as cur:
        cur.execute('''
            SELECT "JobID" FROM "SyncJob"
            WHERE "Source" = 'scrape_new' AND "Status" IN ('queued', 'running')
            LIMIT 1
        ''')
        running = cur.fetchone()
    if running:
        return Response(
            {'error': 'already_running',
             'message': f'New-papers scrape job #{running[0]} is still running.'},
            status=status.HTTP_409_CONFLICT,
        )

    args = ['--apply', '--budget', str(serp_budget)]
    if user_id:
        args += ['--user', str(int(user_id))]

    with connection.cursor() as cur:
        cur.execute('''
            INSERT INTO "SyncJob" (
                "TenantID", "UserID", "TriggeredBy", "Source", "Status", "Metadata"
            )
            VALUES (%s, %s, %s, 'scrape_new', 'queued', %s::jsonb)
            RETURNING "JobID"
        ''', [
            request.user.tenant_id,
            int(user_id) if user_id else None,
            request.user.user_id,
            __import__('json').dumps({'serp_budget': serp_budget}),
        ])
        job_id = cur.fetchone()[0]

    threading.Thread(
        target=_run_new_papers_scrape,
        args=(job_id, args, int(user_id) if user_id else None), daemon=True,
    ).start()

    return Response({
        'job_id': job_id,
        'message': 'New-papers scrape started',
        'serp_budget': serp_budget,
    }, status=201)


@api_view(['GET'])
def list_sync_jobs(request):
    if not request.user.has_litrix_perm('trigger_sync'):
        return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

    fail_dead_jobs()        # the page disables its buttons from this list
    user_filter = request.GET.get('user_id')
    where = ['sj."TenantID" = %s']
    params = [request.user.tenant_id]
    if user_filter:
        where.append('sj."UserID" = %s')
        params.append(int(user_filter))

    with connection.cursor() as cur:
        # Pull several name fields so the frontend can fall back when
        # FullName_Ar is missing (English-only imports). Client display
        # order: Arabic name → English first+last → Email → User #ID.
        cur.execute(f'''
            SELECT sj."JobID", sj."Source", sj."Status",
                   sj."StartedAt", sj."FinishedAt", sj."ErrorMessage",
                   sj."CreatedAt",
                   u."UserID", u."FullName_Ar", u."Email",
                   u."FirstName", u."LastName",
                   COALESCE(NULLIF(u."ScholarDisplayName", ''),
                            NULLIF(TRIM(CONCAT_WS(' ', u."FirstName", u."LastName")), '')) AS "FullName_En",
                   COALESCE(NULLIF(tu."ScholarDisplayName", ''),
                            NULLIF(TRIM(CONCAT_WS(' ', tu."FirstName", tu."LastName")), ''),
                            tu."FullName_Ar") AS triggered_by_name
            FROM "SyncJob" sj
            LEFT JOIN "Users" u ON u."UserID" = sj."UserID"
            LEFT JOIN "Users" tu ON tu."UserID" = sj."TriggeredBy"
            WHERE {" AND ".join(where)}
            ORDER BY sj."CreatedAt" DESC LIMIT 50
        ''', params)
        cols = [c[0] for c in cur.description]
        jobs = [dict(zip(cols, r)) for r in cur.fetchall()]

    return Response({'jobs': jobs})


@api_view(['GET'])
def list_syncable_researchers(request):
    if not request.user.has_litrix_perm('trigger_sync'):
        return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

    # Compute the cooldown fields in SQL so the frontend can disable the
    # Sync button (and offer Force) without an extra round trip each.
    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT u."UserID", u."Litrix_ID", u."FullName_Ar", u."Email",
                   COALESCE(NULLIF(u."ScholarDisplayName", ''),
                            NULLIF(TRIM(CONCAT_WS(' ', u."FirstName", u."LastName")), '')) AS "FullName_En",
                   u."Scholar_ID", u."Orcid_ID",
                   r."LastSyncedAt",
                   COUNT(a."PaperID") AS papers,
                   (
                     r."LastSyncedAt" IS NOT NULL
                     AND r."LastSyncedAt" + (%s || ' days')::interval > NOW()
                   ) AS is_in_cooldown,
                   CASE
                     WHEN r."LastSyncedAt" IS NOT NULL
                     THEN r."LastSyncedAt" + (%s || ' days')::interval
                     ELSE NULL
                   END AS cooldown_until
            FROM "Users" u
            LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
            LEFT JOIN "Authors" a ON a."UserID" = u."UserID"
            WHERE u."TenantID" = %s AND {ACTIVE_USER_SQL}
              AND (u."Scholar_ID" IS NOT NULL OR u."Orcid_ID" IS NOT NULL)
            GROUP BY u."UserID", u."Litrix_ID", u."FullName_Ar", u."Email",
                     u."ScholarDisplayName", u."FirstName", u."LastName",
                     u."Scholar_ID", u."Orcid_ID", r."LastSyncedAt"
            ORDER BY r."LastSyncedAt" ASC NULLS FIRST
        ''', [SYNC_COOLDOWN_DAYS, SYNC_COOLDOWN_DAYS, request.user.tenant_id])
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    return Response({
        'researchers': rows,
        'cooldown_days': SYNC_COOLDOWN_DAYS,
    })
