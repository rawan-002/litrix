"""
Phase 3.6, Slice 2 -- fire-and-forget affiliation verification for the two
write paths that create/touch a ResearchPaper row OUTSIDE the "Scrape New
Papers" chain (the only place affiliation_verifier.py used to run): Manual
Entry (manual_paper_views.create_paper) and a DOI-submission approval
(paper_submission_views.approve_submission). Without this, those papers
sit with AffiliationVerified IS NULL -- hidden from the official KPIs --
until someone happens to run a tenant-wide verifier sweep.

Callers MUST register trigger_verify_for_paper() via
transaction.on_commit() from INSIDE the same atomic block as the write
that created/touched the paper -- never call it directly inside the
transaction itself, or the background subprocess could see the paper
before the INSERT/UPDATE that produced it has actually committed (same
rule paper_submission_notifications.py's own module docstring states for
its callers).

Deliberately NOT a SyncJob row: this is a single-paper, bounded-latency
call (one paper through the OpenAlex -> Crossref -> PDF -> publisher-HTML
tiers), not a user-visible, trackable job the Sync Control UI lists.
Fire-and-forget by design -- if the subprocess fails, times out, or the
thread never gets scheduled before process exit, the paper simply stays
AffiliationVerified IS NULL, exactly where it already was before this
trigger existed, and surfaces in the existing /admin/affiliation-review
queue (Phase 3.5) like any other unresolved paper. Never a data-loss risk,
only a missed optimization -- so every failure here is logged, never
raised back into the caller's request/response cycle.

Daemon-thread-wrapping-subprocess.run + connection.close() bracketing
mirrors accounts/sync_views.py's own proven pattern (_run_scraper /
_run_project_script) exactly, including the reasoning for closing the
connection both before AND after the subprocess call: Neon (and most
managed Postgres) drops idle connections, which surfaced as a real
production incident (2026-08-10) on a long-running chain's final status
write. This trigger's own window is much shorter, but the thread's
connection can already be idle-stale by the time it starts running (it
was opened by the request that is about to finish and move on), so the
same bracketing applies.
"""
import logging
import os
import subprocess
import threading
from pathlib import Path

from django.db import connection

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BACKEND_DIR.parent
VERIFIER_SCRIPT = BACKEND_DIR / 'affiliation_verifier.py'

# A single paper's verification (OpenAlex -> Crossref -> PDF -> publisher
# HTML tiers) should never take anywhere near this long; it's a safety
# ceiling against a hung call, not an expected duration.
VERIFY_TIMEOUT_SECONDS = 180

# The exact substrings affiliation_verifier.py's own per-paper log lines
# contain (cmd_verify()'s "VERIFIED Al-Baha via ...", "NOT Al-Baha via ...",
# "PENDING (...)" lines) -- used only to pull a one-line verdict out of a
# completed run's captured output for our own log line, never parsed for
# control flow.
_VERDICT_MARKERS = ('VERIFIED Al-Baha', 'NOT Al-Baha', 'PENDING (')


def _extract_verdict_line(stdout: str, stderr: str) -> str | None:
    """Best-effort: the verdict line is logged via `log.info`/`log.warning`
    (logging.basicConfig()'s default StreamHandler -> stderr), not printed
    to stdout -- stdout is checked first anyway in case that ever changes,
    then stderr. Returns None (never raises) if no such line is found,
    e.g. the run found nothing to do, or stdout/stderr weren't captured as
    text."""
    for text in (stdout, stderr):
        for line in (text or '').splitlines():
            if any(marker in line for marker in _VERDICT_MARKERS):
                return line.strip()
    return None


def _tail_lines(text: str, n: int) -> str:
    return '\n'.join((text or '').splitlines()[-n:])


def _run_verify_for_paper(paper_id: int) -> None:
    connection.close()
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        result = subprocess.run(
            ['python', str(VERIFIER_SCRIPT), '--apply', '--paper-id', str(paper_id)],
            capture_output=True, text=True,
            encoding='utf-8', errors='replace',
            env=env, timeout=VERIFY_TIMEOUT_SECONDS, cwd=str(PROJECT_ROOT),
        )
        # Fire-and-forget by design -- see module docstring. No outcome is
        # persisted here; a failed/timed-out run just leaves the paper
        # NULL, same as before this trigger existed. Only stdout/stderr
        # TEXT is ever logged below -- never `env` (API keys live there)
        # and never the raw command beyond the PaperID already known to
        # the caller.
        if result.returncode != 0:
            logger.warning(
                "affiliation_auto_verify: PaperID %s verifier exited %s\n"
                "--- stderr (tail) ---\n%s\n--- stdout (tail) ---\n%s",
                paper_id, result.returncode,
                _tail_lines(result.stderr, 20), _tail_lines(result.stdout, 20),
            )
        else:
            verdict = _extract_verdict_line(result.stdout, result.stderr)
            logger.info(
                "affiliation_auto_verify: PaperID %s %s",
                paper_id, verdict or "completed",
            )
    except subprocess.TimeoutExpired:
        logger.warning(
            "affiliation_auto_verify: PaperID %s timed out after %ss",
            paper_id, VERIFY_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.exception(
            "affiliation_auto_verify: PaperID %s verification subprocess failed",
            paper_id,
        )
    finally:
        connection.close()


def trigger_verify_for_paper(paper_id: int) -> None:
    """Fire-and-forget: starts a daemon thread that runs
    `affiliation_verifier.py --apply --paper-id <paper_id>` in-process.

    Call ONLY from inside transaction.on_commit() -- see module docstring.
    Never raises: a failure to even start the thread is logged and
    swallowed, same posture as paper_submission_notifications.py's own
    on_commit callbacks (an exception escaping an on_commit callback must
    never propagate back into Django's commit machinery)."""
    try:
        threading.Thread(
            target=_run_verify_for_paper, args=(paper_id,), daemon=True,
        ).start()
    except Exception:
        logger.exception(
            "affiliation_auto_verify: failed to start verification thread for PaperID %s",
            paper_id,
        )
