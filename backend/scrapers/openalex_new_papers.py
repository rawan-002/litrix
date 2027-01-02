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

--include-scholar-members (2026-12-26) lifts that rule for one run, for when
the paid SerpAPI searches have run out: every active researcher
("IsActive" = TRUE) with an OpenAlex_AuthorID, with or without a Scholar_ID.
The papers and links still go through sync_work(), which looks for the work
among ALL stored papers (DOI, OpenAlex ID, normalized title), excluded ones and
ones unlinked by hand too, before it counts as new. Such a run changes neither
the citation counts of stored papers (the citation refresh does that) nor
LastSyncedAt of a member with a Scholar_ID (their Scholar sync did not run, and
it would start the 7-day wait).

--institution reads the works of Al-Baha University since 1 January of last
year instead of the works of each member, for papers that OpenAlex put on
another author profile than the member's. A stored work is left untouched,
whatever its state. Of the others, an active member of the Al-Baha tenant is a
candidate only through an author whose own printed address is Al-Baha, and our
college by college_match() (when that is unclear: only for a Computer Science
topic), and whose name, ORCID or OpenAlex ID fits. A candidate is not a link:
the work goes through sync_work() like any other, so a name alone ends in
Author Reconciliation. When two members fit the same author, both go there. It
changes no citation counts and no LastSyncedAt. Exit code 3 when the list of
the university's works could not be read completely.

A new work whose title is very similar to a stored paper of the same member is
HELD: not stored, only listed (RunPapers.hold()). So is every new work with a
repository DOI (Zenodo): anybody can deposit anything there, also as an
"article". With or without the flag.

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
    python scrapers/openalex_new_papers.py --dry-run --include-scholar-members
    python scrapers/openalex_new_papers.py --dry-run --institution
"""
import re
import sys
import time
import json
import argparse
from collections import namedtuple
from difflib import SequenceMatcher
from functools import partial
from pathlib import Path
from datetime import date, datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
from orcid import (  # noqa: E402
    _authorships, db, find_existing_paper, openalex_get, normalize_title,
    StoredPaper, link_author, print_link_report, is_preprint_record, source_record_id_for_work, sync_work,
    work_doi,
)
# orcid's own import above already put backend/ on sys.path (its
# sys.path.insert runs as a module-level side effect), so this resolves
# the same way scholar.py's own `from analytics import import_provenance`
# does -- Phase 3.2, Slice 5.
from analytics import import_provenance  # noqa: E402
import author_linking  # noqa: E402
# On the path like analytics above (orcid adds citations/ too).
from openalex_works import (  # noqa: E402
    FETCH_FAILED, PAGINATION_COMPLETE, PAGINATION_INCOMPLETE, author_works_filter, fetch_works,
)
from author_affiliation import OPENALEX_LIST_AUTHOR_CAP  # noqa: E402
from non_paper_filter import print_skipped, skipped_line  # noqa: E402
from preprint_filter import is_review_only_preprint_doi, should_auto_exclude_preprint  # noqa: E402

ALBAHA_INSTITUTION_ID = 'I52207611'   # Al-Baha University in OpenAlex
ALBAHA_TENANT_SLUG = 'albaha-ccit'
COMPUTER_SCIENCE = 'fields/17'        # primary_topic.field of OpenAlex
EXIT_INCOMPLETE = 3                   # as in scholar_new_papers.py

INTER_RESEARCHER_SLEEP = 0.6  # be gentle with OpenAlex's free/polite pool

# Phase 3.2, Slice 5 fix: a module-level constant (rather than inlining the
# Path computation inside main()) so tests can monkeypatch
# openalex_new_papers.REPORTS_DIR to a temp directory instead of writing
# real run-report JSON into the repo's own backend/reports/.
REPORTS_DIR = Path(__file__).resolve().parent.parent / 'reports'

# -----------------------------------------------------------------------------
# Pagination-status-aware works fetch
# -----------------------------------------------------------------------------
# orcid.openalex_works_by_author_id() returns a bare list, so its callers cannot
# tell a complete list from one that was cut or failed half way. This script
# needs to: a cut list looks exactly like "this researcher has no more papers".


def openalex_works_with_status(author_id):
    """(works, status) of one author. Only PAGINATION_COMPLETE means that
    `works` is the author's full, current list; with PAGINATION_INCOMPLETE and
    FETCH_FAILED it must not be trusted, even when it is not empty. See
    citations/openalex_works.py."""
    return fetch_works(openalex_get, author_works_filter(author_id))


def _eligible_researchers(cur, only_user=None, include_scholar_members=False):
    where = 'r."OpenAlex_AuthorID" IS NOT NULL AND r."OpenAlex_AuthorID" != \'\' '
    if include_scholar_members:
        where += 'AND u."IsActive" = TRUE'
    else:
        where += 'AND (u."Scholar_ID" IS NULL OR u."Scholar_ID" = \'\')'
    params = []
    if only_user:
        where += ' AND u."UserID" = %s'
        params.append(only_user)
    cur.execute(f'''
        SELECT u."UserID", u."FullName_Ar", r."OpenAlex_AuthorID", u."TenantID",
               COALESCE(u."Scholar_ID", '') <> '' AS has_scholar_id
        FROM "Users" u JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE u."UserType" = 'Researcher' AND {where}
        ORDER BY u."UserID"
    ''', params)
    return cur.fetchall()


def _new_record(user_id, name, identifier, apply_mode):
    """The run-report dict of one member, before anything happened."""
    record = {
        'researcher_id': user_id, 'name': name, 'member': name, 'identifier_used': identifier,
        'source': 'openalex', 'started_at': datetime.now(timezone.utc).isoformat(), 'finished_at': None,
        'papers_found': 0, 'papers_new': 0, 'papers_updated': 0,
        'papers_failed': 0, 'status': None, 'error': None,
        'pagination_status': None,
        # Works that were not linked, and why (author_linking.report_line()).
        'papers_to_review': 0, 'papers_report_only': 0, 'papers_blocked': 0, 'link_report': [],
        # Works that are not papers (non_paper_filter.skipped_line()).
        'papers_skipped': 0, 'skipped_works': [],
        # New works that a person must look at first (HELD_REASONS): not stored.
        'papers_held': 0, 'held_works': [],
        'doi_fills': [],  # stored papers without a DOI that get one
    }
    if not apply_mode:
        record['new_works'] = []  # every work that is not stored yet, with its decision
    return record


def _sync_works(cur, record, works, user_id, name, apply_mode, criteria, *, openalex_id=None, tenant_id=None,
                import_run_id=None, seen_source_record_ids, papers=None, update_citations=True, candidates=None):
    """Put works through sync_work() for one member and count the results in
    `record`. candidates: {OpenAlex work ID: Candidate}, only with --institution."""
    candidates = candidates or {}
    member = author_linking.load_member(cur.connection, user_id, openalex_id=openalex_id)
    record['member'] = member.get('display') or name  # in English

    if papers:
        sync = partial(sync_work, hold=partial(papers.hold, cur, user_id), preview=papers)
    else:
        sync = sync_work

    def count(result, w):
        skipped, held = result['action'] == 'skipped', result['action'] == 'held'
        # A paper this dry run would have stored for another member is
        # still a new work for this one.
        shared = is_planned(result['paper_id']) and result['action'] != author_linking.ALREADY and not skipped
        if not apply_mode and (result['was_new'] or shared or skipped and not result['paper_id']):
            line = skipped_line(w, result.get('reason'))
            new = {
                'title': line['title'], 'doi': line['doi'], 'year': w.get('publication_year'),
                'type': line['type'], 'decision': result['action'],
                'reason': line['reason'] or (result['report'] or {}).get('reason')}
            candidate = candidates.get(w.get('id'))
            if candidate:
                new.update(printed_name=candidate.author['name'],
                           printed_address=' | '.join(candidate.author['affiliations']))
            record['new_works'].append(new)
        if is_planned(result['paper_id']):  # not a PaperID
            for part in (result, result['report'], result.get('doi_fill')):
                if part:
                    part['paper_id'] = None
        if skipped:
            record['papers_skipped'] += 1
            record['skipped_works'].append(skipped_line(w, result['reason'], result['paper_id']))
            return
        if held:
            record['papers_held'] += 1
            record['held_works'].append({
                'title': (w.get('title') or '').strip(), 'doi': work_doi(w), 'year': w.get('publication_year'),
                'type': w.get('type'), 'reason': result['reason'], 'similar': result['similar']})
            return
        if result.get('doi_fill'):
            record['doi_fills'].append(result['doi_fill'])
        stored = result['was_new'] and result['action'] != author_linking.REPORT
        if stored or not result['was_new']:
            record['papers_new' if stored else 'papers_updated'] += 1
        if result['report']:
            record['link_report'].append(result['report'])
            record[{author_linking.REVIEW: 'papers_to_review', author_linking.REPORT: 'papers_report_only',
                    author_linking.BLOCKED: 'papers_blocked'}[result['action']]] += 1

    mine = set()
    for w in works:
        title = (w.get('title') or '').strip()
        norm = normalize_title(title) if title else ''
        source_record_id = source_record_id_for_work(w, norm)
        if source_record_id in mine:
            print(f'    duplicate in run, skipped (no record): {source_record_id}')
            continue
        mine.add(source_record_id)
        by_candidate = _by_candidate(cur, papers, candidates.get(w.get('id')))
        if not apply_mode:
            # The same decision as --apply, so the preview is honest. Reads only.
            result = sync(cur, w, member, criteria, apply=False, **by_candidate)
            if papers:
                papers.note(cur, user_id, result)
            count(result, w)
            continue
        if source_record_id in seen_source_record_ids:  # another member's paper too
            source_record_id += f'|user:{user_id}'
        seen_source_record_ids.add(source_record_id)

        try:
            cur.execute('SAVEPOINT sp_researcher_paper')
            result = sync(
                cur, w, member, criteria, tenant_id=tenant_id,
                import_run_id=import_run_id, source_record_id=source_record_id, link=link_author,
                update_citations=update_citations, **by_candidate,
            )
            if papers:
                papers.note(cur, user_id, result)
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


def process_researcher(cur, user_id, name, openalex_id, apply_mode,
                        tenant_id=None, import_run_id=None, seen_source_record_ids=None,
                        papers=None, update_citations=True, update_last_synced=True):
    """Returns a run-report dict for this one researcher. Never raises -
    any failure is captured into the dict's error/status fields instead.

    Phase 3.2, Slice 5: tenant_id/import_run_id wire this into ImportRun/
    PaperImportRecord/PaperFieldProvenance, same batch pattern as
    scholar_new_papers.py (Slice 3). seen_source_record_ids has every
    SourceRecordID this RUN used, for all researchers. A work repeated for the
    same researcher is skipped; the same work of another researcher is judged
    for them too, under a SourceRecordID of its own, because a run may have
    each ID only once (uq_paperimportrecord_run_source; see scholar.py for the
    deadlock a second one causes).

    papers: the RUN's RunPapers."""
    if seen_source_record_ids is None:
        seen_source_record_ids = set()
    record = _new_record(user_id, name, openalex_id, apply_mode)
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
        # author with more works on one day than OpenAlex returns (neither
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

        _sync_works(cur, record, works, user_id, name, apply_mode, 'openalex_author_id', openalex_id=openalex_id,
                    tenant_id=tenant_id, import_run_id=import_run_id, seen_source_record_ids=seen_source_record_ids,
                    papers=papers, update_citations=update_citations)

        if apply_mode and update_last_synced:
            cur.execute('UPDATE "Researcher" SET "LastSyncedAt" = NOW() WHERE "UserID" = %s', [user_id])
        record['status'] = 'applied' if apply_mode else 'dry_run'
    except Exception as e:
        record['status'] = 'error'
        record['error'] = f'{type(e).__name__}: {e}'

    record['finished_at'] = datetime.now(timezone.utc).isoformat()
    return record


# -----------------------------------------------------------------------------
# --institution: the works of the university, for papers on another profile
# -----------------------------------------------------------------------------

# author: the author_evidence record the member was found by. shared: another
# member fits that author too. spelling: the name fits only with t for d.
# members: every candidate for the work.
Candidate = namedtuple('Candidate', 'author shared spelling members')

_BY_NAME_ONLY = ('name_only', 'nobody_with_this_name')


def institution_members(conn):
    """(the active researchers of the Al-Baha tenant as fetch_users() rows, its
    department patterns, its TenantID)."""
    from author_affiliation import ensure_albaha_detector, fetch_department_patterns, fetch_users
    ensure_albaha_detector()
    with conn.cursor() as cur:
        cur.execute('SELECT "TenantID" FROM "Tenant" WHERE "Slug" = %s AND "Status" = \'active\'', [ALBAHA_TENANT_SLUG])
        row = cur.fetchone()
        if not row:
            return [], [], None
        cur.execute('SELECT "UserID" FROM "Users" WHERE "TenantID" = %s AND "UserType" = \'Researcher\' '
                    'AND "IsActive" = TRUE', row)
        ids = [r[0] for r in cur.fetchall()]
    return fetch_users(conn, tenant_id=row[0], user_ids=ids), fetch_department_patterns(conn, row[0]), row[0]


def _fits(author, member):
    """How a member fits an author: 0 by an identifier, 1 by the name, 2 by a
    name that differs only in t and d (Rahmad / Rahmat), None not at all. Only
    a reason to look: author_linking.decide() judges the evidence."""
    from author_affiliation import _name_key, main_orcid, near_miss
    from department_attribution import matcher
    orcid = main_orcid(member)
    openalex_id = matcher._normalize_openalex_author_id(member['OpenAlex_AuthorID'])
    if orcid and (orcid in author['printed_orcids'] or orcid == author['profile_orcid']) \
            or openalex_id and openalex_id == author['openalex_id']:
        return 0
    printed = _name_key(author['name'])
    if any(near_miss(printed, key) for key in member['name_keys']):
        return 1

    def t_for_d(key):
        return [token.replace('d', 't') for token in key]
    return 2 if any(near_miss(t_for_d(printed), t_for_d(key)) for key in member['name_keys']) else None


def _is_our_address(author, patterns, work):
    """Does the author's own printed address say Al-Baha and our college? An
    address that names no college counts only for a Computer Science topic."""
    from author_affiliation import college_match
    from department_attribution import matcher
    albaha = matcher.split_into_albaha_segments(author['affiliations'])
    if not albaha:
        return False
    answer = college_match(albaha, patterns)
    field = ((work.get('primary_topic') or {}).get('field') or {}).get('id') or ''
    return answer == 'yes' or answer == 'unclear' and field.endswith(COMPUTER_SCIENCE)


def find_candidates(work, members, patterns):
    """{UserID: Candidate} of one work of the university."""
    from author_evidence import openalex_authors
    best, fitting = {}, {}
    for author in openalex_authors(work.get('authorships')):
        if not _is_our_address(author, patterns, work):
            continue
        for member in members:
            rank = _fits(author, member)
            if rank is None:
                continue
            user_id = member['UserID']
            fitting.setdefault(author['position'], set()).add(user_id)
            if user_id not in best or rank < best[user_id][0]:
                best[user_id] = (rank, author)
    return {user_id: Candidate(author, any(len(who) > 1 and user_id in who for who in fitting.values()), rank == 2,
                               sorted(best))
            for user_id, (rank, author) in best.items()}


def _careful(candidate, decision):
    """The decision for a candidate. An author that two members fit, or whose
    name is only spelled like the member's, is never linked without a person.
    The reviewer sees the printed name also when the evidence did not find the
    member by name."""
    if decision.action not in (author_linking.LINK, author_linking.REVIEW):
        return decision
    reason = decision.reason
    if candidate.shared and (decision.action == author_linking.LINK or reason in _BY_NAME_ONLY):
        decision = decision._replace(action=author_linking.REVIEW, reason='several_members')
    elif candidate.spelling and (decision.action == author_linking.LINK or reason in _BY_NAME_ONLY):
        decision = decision._replace(action=author_linking.REVIEW, reason='name_spelling')
    return decision._replace(author=decision.author or candidate.author)


def _hold_for_any(cur, papers, candidate, w):
    """RunPapers.hold() for every candidate of the work: otherwise it would be
    stored for the one without the similar paper."""
    held = [h for h in (papers.hold(cur, user_id, w) for user_id in candidate.members) if h]
    return (held[0][0], list({str(s): s for h in held for s in h[1]}.values())) if held else None


def _by_candidate(cur, papers, candidate):
    """The extra sync_work() arguments for a work of --institution."""
    return {'narrow': partial(_careful, candidate),
            'hold': partial(_hold_for_any, cur, papers, candidate)} if candidate else {}


def read_institution(conn, cur, members, patterns):
    """({UserID: [(work, Candidate)]}, a problem text or None). Reads only."""
    since = date(date.today().year - 1, 1, 1)
    works, status = fetch_works(openalex_get, f'institutions.id:{ALBAHA_INSTITUTION_ID}', since=since)
    found, stored, new = {}, 0, 0
    for work in works:
        ships = work.get('authorships') or []
        if len(ships) == OPENALEX_LIST_AUTHOR_CAP:  # the list is cut there
            if find_existing_paper(cur, work):
                stored += 1
                continue
            work['authorships'] = _authorships(work)
        candidates = find_candidates(work, members, patterns)
        if not candidates:
            continue
        if find_existing_paper(cur, work):
            stored += 1
            continue
        new += 1
        for user_id, candidate in candidates.items():
            found.setdefault(user_id, []).append((work, candidate))
    print(f'Works of the university since {since}: {len(works)} ({status}) | already stored, left as they are: {stored} '
          f'| new with a fitting member: {new}\n')
    return found, None if status == PAGINATION_COMPLETE else (
        f'OpenAlex did not return all works of the university ({status}): {len(works)} were read.')


def process_candidates(cur, member, found, apply_mode, tenant_id, import_run_id, seen_source_record_ids, papers):
    """process_researcher() for the works of the university that one member fits."""
    record = _new_record(member['UserID'], member['display'], ALBAHA_INSTITUTION_ID, apply_mode)
    record['papers_found'] = len(found)
    try:
        _sync_works(cur, record, [w for w, _ in found], member['UserID'], member['display'], apply_mode,
                    'openalex_institution', tenant_id=tenant_id, import_run_id=import_run_id,
                    seen_source_record_ids=seen_source_record_ids, papers=papers, update_citations=False,
                    candidates={w.get('id'): candidate for w, candidate in found})
        record['status'] = 'applied' if apply_mode else 'dry_run'
    except Exception as e:
        record['status'] = 'error'
        record['error'] = f'{type(e).__name__}: {e}'
    record['finished_at'] = datetime.now(timezone.utc).isoformat()
    return record


HELD_REASONS = {
    'similar_title': 'very similar to a stored paper, check for a duplicate',
    'repository': 'repository record (Zenodo), check that it is a paper',
}
SIMILAR_TITLE = 0.90   # SequenceMatcher ratio of two titles, words only
MIN_TITLE_START = 25   # a shorter title is not compared as the start of a longer one


def _title_words(title):
    return ' '.join(re.findall(r'[^\W_]+', re.sub(r'<[^>]+>', '', title or '').casefold()))


def title_similarity(a, b):
    """0..1 for two _title_words() titles, 0 when they are not very similar.
    A title that starts with the whole other one counts too: Google Scholar
    cuts long titles, and one source may leave out the subtitle."""
    if not a or not b:
        return 0
    short, long = sorted((a, b), key=len)
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    near = matcher.real_quick_ratio() >= SIMILAR_TITLE and matcher.quick_ratio() >= SIMILAR_TITLE
    ratio = matcher.ratio() if near else 0
    if ratio >= SIMILAR_TITLE:
        return round(ratio, 3)
    if len(short) >= MIN_TITLE_START and long.startswith(short):
        return round(matcher.ratio(), 3)
    return 0


def is_planned(paper_id):
    """A dry run's stand-in for the PaperID of a paper it would have stored."""
    return isinstance(paper_id, str)


class RunPapers:
    """What one run needs to remember, for all its members.

    find_similar_titles() and note(): each member's papers, with the ones that
    this run added. --apply and the dry run use them the same way.
    The rest is only for the dry run (sync_work(preview=...)): the papers
    --apply would have stored or changed by now, so that the next member or
    work is judged as it would be there."""

    def __init__(self):
        self._members, self._papers = None, {}
        self.rows, self.states, self._index = {}, {}, {}

    # -- very similar titles --------------------------------------------------

    def _papers_of(self, cur, user_id):
        """{PaperID: (title words, title, DOI, ExcludedReason)} of the papers
        linked to a member, unlinked from them by hand, or suggested to them on
        the review page, excluded or not."""
        if user_id not in self._papers:
            cur.execute('''
                SELECT rp."PaperID", rp."Title", rp."DOI", rp."ExcludedReason" FROM "ResearchPaper" rp
                WHERE rp."PaperID" IN (
                    SELECT a."PaperID" FROM "Authors" a
                    WHERE a."UserID" = %(user)s
                       OR (a."UserID" IS NULL AND a."MappingCriteria" ~ ('^unlinked_.*_was_user_' || %(user)s || '$'))
                    UNION SELECT q."PaperID" FROM "AuthorReviewQueue" q WHERE q."SuggestedUserID" = %(user)s)
                ORDER BY rp."PaperID"
            ''', {'user': user_id})
            self._papers[user_id] = {i: (_title_words(title), title, doi, why) for i, title, doi, why in cur.fetchall()}
        return self._papers[user_id]

    def _members_on(self, cur, w):
        """Members whose OpenAlex author ID is on the work."""
        if self._members is None:
            cur.execute('SELECT "OpenAlex_AuthorID", "UserID" FROM "Researcher" WHERE "OpenAlex_AuthorID" <> \'\'')
            self._members = {}
            for author_id, user_id in cur.fetchall():
                self._members.setdefault(author_id.strip().rsplit('/', 1)[-1], []).append(user_id)
        ids = {((s.get('author') or {}).get('id') or '').rsplit('/', 1)[-1] for s in w.get('authorships') or []}
        return [u for i in sorted(ids) for u in self._members.get(i, ())]

    def find_similar_titles(self, cur, user_id, w):
        """The stored papers this new work may be a duplicate of, for a person
        to check. Reads only. Compared with the papers of the member and of the
        other members on the work: otherwise it would be stored whenever the
        one without the similar paper comes first."""
        words, found = _title_words(w.get('title')), {}
        for member_id in [user_id, *self._members_on(cur, w)]:
            for paper_id, (other, title, doi, excluded) in self._papers_of(cur, member_id).items():
                similarity = title_similarity(words, other)
                if similarity:
                    found[paper_id] = {'paper_id': None if is_planned(paper_id) else paper_id, 'title': title,
                                       'doi': doi, 'excluded_reason': excluded, 'similarity': similarity}
        return list(found.values())

    def hold(self, cur, user_id, w):
        """(a key of HELD_REASONS, similar papers) when a new work must not be
        stored without a person, else None."""
        similar = self.find_similar_titles(cur, user_id, w)
        if is_review_only_preprint_doi(work_doi(w)):
            return 'repository', similar
        return ('similar_title', similar) if similar else None

    def note(self, cur, user_id, result):
        """Remember a paper that was just linked or suggested to the member."""
        paper_id = result['paper_id']
        if not paper_id or result['action'] not in (author_linking.LINK, author_linking.REVIEW):
            return
        if is_planned(paper_id):
            title, doi, excluded = self.rows[paper_id].title, self.rows[paper_id].doi, self.states[paper_id].excluded_reason
        else:
            cur.execute('SELECT "Title", "DOI", "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID" = %s', [paper_id])
            title, doi, excluded = cur.fetchone()
        self._papers_of(cur, user_id)[paper_id] = (_title_words(title), title, doi, excluded)

    # -- dry run: what --apply would have stored by now -------------------------

    @staticmethod
    def _keys(kind, value):
        if not value:
            return []
        if kind == 'title':
            return [(kind, normalize_title(value)), ('lower_title', value.lower())]
        return [(kind, value.lower() if kind == 'doi' else value)]

    def current(self, row):
        return self.rows.get(row.paper_id, row)

    def match(self, kind, value):
        return next((self.rows[self._index[k]] for k in self._keys(kind, value) if k in self._index), None)

    def store(self, cur, w, existing, doi_fill, decision, member, book_excluded=None):
        """Remember what upsert_work() and apply_decision() would write.
        Returns the PaperID, or a stand-in for a new paper."""
        work_id = (w.get('id') or '').replace('https://openalex.org/', '') or None
        if existing:
            row = existing._replace(doi=existing.doi or doi_fill,
                                    work_id=existing.work_id or (None if is_preprint_record(w) else work_id))
        else:
            row = StoredPaper(f'new-{len(self.rows) + 1}', work_doi(w), None, None, work_id, w['title'].strip(),
                              w.get('publication_year'))
            venue = ((w.get('primary_location') or {}).get('source') or {}).get('display_name')
            excluded = 'preprint' if should_auto_exclude_preprint(row.doi, venue) else book_excluded
            self.states[row.paper_id] = author_linking.PaperState(
                row.paper_id, member['TenantID'], excluded, set(), set(), False, set(),
                decision.reason if decision.reason in author_linking.PAPER_REASONS else None,
                {member['UserID']} if decision.reason == author_linking.MIDDLE_INITIAL else frozenset())
        self.rows[row.paper_id] = row
        for kind, value in (('doi', row.doi), ('work_id', row.work_id), ('title', row.title)):
            for key in self._keys(kind, value):
                self._index.setdefault(key, row.paper_id)
        if decision.action == author_linking.LINK:
            if row.paper_id not in self.states:
                self.states[row.paper_id] = author_linking.paper_state(cur, row.paper_id)
            self.states[row.paper_id].linked.add(member['UserID'])
        return row.paper_id


def print_end_lists(new_works, held, doi_fills, dry_run):
    """The end of the output: all members in one list."""
    if dry_run:
        print(f"\n=== All new works, one line per member: {len(new_works)} ===")
        print('UserID | member | title | DOI | year | type | decision | reason')
        for n in new_works:
            print(f"{n['user_id']} | {n['member']} | {n['title'] or '-'} | {n['doi'] or '-'} | {n['year'] or '-'} | "
                  f"{n['type'] or '-'} | {n['decision']} | {n['reason'] or 'strong evidence'}{_printed(n)}")
    print(f"\n=== Held, not stored, for a person to check: {len(held)} ===")
    for h in held:
        print(f"{h['user_id']} | {h['member']} | {h['title']} | DOI {h['doi'] or '-'} | {h['year'] or '-'} | "
              f"type {h['type'] or '-'} | {h['reason']}: {HELD_REASONS[h['reason']]}")
        for s in h['similar']:
            print(f"    {_paper(s)} ({s['similarity']:.0%}) | {s['title']} | DOI {s['doi'] or '-'}"
                  + (f" | excluded: {s['excluded_reason']}" if s['excluded_reason'] else ''))
    if dry_run:
        print(f"\n=== Stored papers without a DOI that would get one: {len(doi_fills)} ===")
        for d in doi_fills:
            print(f"{_paper(d)} | {d['stored_title']} | {d['stored_year'] or '-'} -> DOI {d['new_doi']} | "
                  f"OpenAlex type {d['type'] or '-'} | {d['year'] or '-'}")


def _paper(line):
    return f"PaperID {line['paper_id']}" if line['paper_id'] else 'New in this run'


def _printed(line):
    """Who the paper names, for a work of --institution."""
    return f" | printed: {line['printed_name']} | {line['printed_address']}" if 'printed_name' in line else ''


def print_new_works(lines):
    """Dry run: every work that is not stored yet and what --apply would do."""
    if lines:
        print(f"\nNew works: {len(lines)}")
    for n in lines or []:
        print(f"  [{n['decision']}] {(n['title'] or '-')[:90]!r} | DOI {n['doi'] or '-'} | "
              f"{n['year'] or '-'} | type {n['type'] or '-'} | {n['reason'] or 'strong evidence'}{_printed(n)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true',
                      help='Fetch + report what WOULD happen. Writes nothing.')
    mode.add_argument('--apply', action='store_true',
                      help='Insert new papers + author links, update LastSyncedAt.')
    ap.add_argument('--user', type=int, default=None, help='One researcher only (UserID).')
    ap.add_argument('--include-scholar-members', action='store_true',
                    help='Every active researcher with an OpenAlex author ID, also those with a Scholar_ID.')
    ap.add_argument('--institution', action='store_true',
                    help='The works of Al-Baha University since 1 January of last year, for all its members.')
    args = ap.parse_args()
    if args.institution and args.user:
        ap.error('--institution is for all members: it does not go with --user')

    conn = db()
    cur = conn.cursor()
    if args.institution:
        members, patterns, institution_tenant_id = institution_members(conn)
        if institution_tenant_id is None:
            cur.close()
            conn.close()
            print(f"ERROR: No active tenant has the slug '{ALBAHA_TENANT_SLUG}', so nothing was read.", file=sys.stderr)
            sys.exit(1)
        researchers = []  # the loop below is for the works of each member
    else:
        researchers = _eligible_researchers(cur, args.user, args.include_scholar_members)
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN'} | " + (
          f"Works of Al-Baha University, active researchers: {len(members)}\n" if args.institution else
          f"{'Active researchers with an OpenAlex ID' if args.include_scholar_members else 'OpenAlex-only eligible researchers'}"
          f": {len(researchers)}\n"))

    # Phase 3.2, Slice 5: --user mode targets exactly ONE researcher -- a
    # NULL tenant for THAT researcher means this run could never do
    # anything, so it fails immediately (same as orcid.py's single-subject
    # rule). Batch mode (no --user) instead SKIPS just that one researcher
    # in the loop below and keeps going with the others. Deliberately
    # OUTSIDE the try/except BaseException below, so the crash handler
    # there never re-closes this same run. --dry-run never reaches here
    # (no writes, no ImportRun, per the explicit "dry-run writes nothing"
    # decision).
    run_tenant_id = institution_tenant_id if args.institution else None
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

    run_log, new_works, held, doi_fills = [], [], [], []  # the last three: all members
    papers = RunPapers()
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
                "mode": "institution" if args.institution else "batch",
                "user": args.user,
                "include_scholar_members": args.include_scholar_members,
            }
            import_run_id = import_provenance.create_and_commit_import_run_psycopg2(
                db, tenant_id=run_tenant_id, initiated_by_user_id=None,
                import_type='OPENALEX', config_snapshot=config_snapshot)

        def finish(record, where):
            """Save and print what happened for one member."""
            if args.apply:
                conn.commit()  # per-researcher commit -> safe to interrupt/resume
            run_log.append(record)
            who = {'user_id': record['researcher_id'], 'member': record['member']}
            new_works.extend({**who, **n} for n in record.get('new_works', []))
            held.extend({**who, **h} for h in record['held_works'])
            doi_fills.extend(record['doi_fills'])

            print(f"[{record['status']}] {record['name']} (UID {record['researcher_id']}, {where}): "
                  f"found={record['papers_found']} new={record['papers_new']} "
                  f"updated={record['papers_updated']} failed={record['papers_failed']} "
                  f"to_review={record['papers_to_review']} report_only={record['papers_report_only']} "
                  f"blocked={record['papers_blocked']} skipped={record['papers_skipped']} "
                  f"held={record['papers_held']}"
                  + (f" -- {record['error']}" if record['error'] else ''))
            print_new_works(record.get('new_works'))
            print_link_report(record['link_report'])
            print_skipped(record['skipped_works'])

        if args.institution:
            found, problem = read_institution(conn, cur, members, patterns)
            if problem:
                errors.append(problem)
            for member in members:
                if member['UserID'] in found:
                    finish(process_candidates(cur, member, found[member['UserID']], args.apply, institution_tenant_id,
                                              import_run_id, seen_source_record_ids, papers), 'university works')

        for i, (user_id, name, openalex_id, tenant_id, has_scholar_id) in enumerate(researchers):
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
                seen_source_record_ids=seen_source_record_ids, papers=papers,
                update_citations=not args.include_scholar_members,
                update_last_synced=not (args.include_scholar_members and has_scholar_id),
            )
            finish(record, openalex_id)

        today = date.today().isoformat()
        out_path = REPORTS_DIR / (
            f"openalex_{'institution' if args.institution else 'new'}_papers_{today}{'_apply' if args.apply else '_dryrun'}.json"
        )
        out_path.parent.mkdir(exist_ok=True)
        with open(out_path, 'w', encoding='utf-8') as f:
            report = {'mode': 'apply' if args.apply else 'dry_run', 'runs': run_log, 'held_works': held}
            if not args.apply:
                report.update(new_works=new_works, doi_fills=doi_fills)
            json.dump(report, f, ensure_ascii=False, indent=2)

        print_end_lists(new_works, held, doi_fills, dry_run=not args.apply)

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
              f"{sum(r['papers_skipped'] for r in run_log)} skipped (not papers), "
              f"{sum(r['papers_held'] for r in run_log)} held (for a person to check)")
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

    if args.institution:
        errors += [f"UserID {r['researcher_id']}: {r['error']}" for r in run_log if r['status'] == 'error']
        if errors:
            # The website shows this line (accounts/sync_views.py).
            print(f"ERROR: {' '.join(errors)} What was found is saved. The next run reads the list again.",
                  file=sys.stderr)
            sys.exit(EXIT_INCOMPLETE)


if __name__ == '__main__':
    main()
