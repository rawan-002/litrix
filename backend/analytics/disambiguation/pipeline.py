"""
Litrix — Co-author linkage
==========================
The scrapers link the researcher whose profile was read. This module looks at
the OTHER authors of a stored paper (`RawData_Log->'authorships'`, OpenAlex
format) and finds the members of the paper's own tenant among them.

Every member is judged by author_linking.py, the same rule as the scrapers:

    strong evidence                        → linked in "Authors"
    anything weaker, Al-Baha address or
    no printed address                     → "AuthorReviewQueue"
    printed address elsewhere              → a namesake: not linked, not queued
    unlinked by hand, or already decided
    on the review page                     → left alone

A shared name is never enough for a link. Members without a matching
identifier are considered by name only when they are active researchers.
Authors who are no member go to "ExternalAuthors", so the name isn't lost.

All writes go through the caller's connection, so they are part of its
transaction. Safe to run again: nothing is duplicated.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import author_linking


# -----------------------------------------------------------------------------
# Authorship extraction from RawData_Log
# -----------------------------------------------------------------------------

def extract_authorships(raw_data_log: Any) -> List[Dict[str, Any]]:
    """
    Pull the authorships array from the JSONB we store on every scrape.

    The OpenAlex-shaped authorships look like:
        [
            {
              "author": {"display_name": "M. Al-Otaibi",
                         "orcid": "https://orcid.org/0000-...",
                         "id":    "https://openalex.org/A1234"},
              "institutions": [{"display_name": "Al-Baha University"}],
              "raw_affiliation_strings": ["Al-Baha University, ..."]
            },
            ...
        ]
    """
    if not raw_data_log:
        return []
    if isinstance(raw_data_log, str):
        try:
            raw_data_log = json.loads(raw_data_log)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw_data_log, dict):
        return []
    arr = raw_data_log.get('authorships')
    if isinstance(arr, str):
        try:
            arr = json.loads(arr)
        except (ValueError, TypeError):
            return []
    return arr if isinstance(arr, list) else []


# Reasons that mean the member's own ORCID is printed on the paper.
_MEMBER_ORCID_PRINTED = ('printed_orcid', 'printed_orcid_other_name', 'printed_orcid_conflict')


def load_members(conn, tenant_id: int) -> List[Dict[str, Any]]:
    """The tenant's members, ready for author_linking.judge()."""
    from author_affiliation import ensure_albaha_detector, fetch_department_patterns, fetch_users
    ensure_albaha_detector()
    patterns = fetch_department_patterns(conn, tenant_id)
    members = fetch_users(conn, tenant_id)
    with conn.cursor() as cur:
        cur.execute('SELECT "UserID" FROM "Users" WHERE "TenantID" = %s AND "UserType" = %s AND "AccountStatus" = %s',
                    [tenant_id, 'Researcher', 'Active'])
        by_name = {r[0] for r in cur.fetchall()}
    return [{**m, 'patterns': patterns, 'by_name': m['UserID'] in by_name} for m in members]


# -----------------------------------------------------------------------------
# Main entry point
# -----------------------------------------------------------------------------

def link_coauthors_for_paper(cur, paper_id: int, trigger_user_id: int, members_by_tenant=None) -> Dict[str, int]:
    """
    Process the co-authors stored in RawData_Log->'authorships' for `paper_id`.
    Members already linked, `trigger_user_id` included, are left as they are.
    members_by_tenant: a dict the caller keeps between papers, so members are
    loaded once.

    Returns a stats dict for logging.
    """
    stats = {'linked': 0, 'queued': 0, 'external': 0, 'skipped': 0, 'not_linked': 0}
    cur.execute(
        'SELECT "RawData_Log", "DOI", "TenantID" FROM "ResearchPaper" WHERE "PaperID" = %s',
        (paper_id,),
    )
    row = cur.fetchone()
    if not row:
        return stats
    raw_log, doi, tenant_id = row
    ships = extract_authorships(raw_log)
    if not ships:
        return stats

    cache = {} if members_by_tenant is None else members_by_tenant
    if tenant_id not in cache:
        cache[tenant_id] = load_members(cur.connection, tenant_id)
    state = author_linking.paper_state(cur, paper_id)

    ours = set()   # positions of authors who are, or may be, a member
    for member in cache[tenant_id]:
        user_id = member['UserID']
        found, lookup_failed = author_linking.judge(ships, doi, member, 'stored', only_strong=True)
        author = found['author']
        if user_id in state.linked or user_id == trigger_user_id:
            if author:
                ours.add(author['position'])
                stats['skipped'] += 1
            continue
        identified = found['hints'] or found['reason'] in _MEMBER_ORCID_PRINTED
        if not author or not (identified or member['by_name']):
            continue
        decision = author_linking.decide(state, member, found, lookup_failed)
        if decision.action in (author_linking.REPORT, author_linking.BLOCKED):
            stats['not_linked'] += 1
            continue
        ours.add(author['position'])
        if decision.action == author_linking.LINK:
            criteria = 'orcid_match' if found['reason'] == 'printed_orcid' or 'profile_orcid' in found['hints'] \
                else 'openalex_match'
            author_linking.apply_decision(cur, paper_id, user_id, decision, criteria)
            stats['linked'] += 1
        else:
            stats['queued'] += author_linking.enqueue(cur, paper_id, user_id, decision.reason, decision.author)

    for position, ship in enumerate(ships, 1):
        name = ((ship.get('author') or {}).get('display_name') or '').strip()
        if name and position not in ours:
            _insert_external_author(cur, paper_id, name, _affiliation_text(ship))
            stats['external'] += 1
    return stats


def _affiliation_text(ship: Dict[str, Any]):
    """Institutions and printed strings, for display in "ExternalAuthors" only."""
    texts = [(i or {}).get('display_name') for i in ship.get('institutions') or []]
    raw = ship.get('raw_affiliation_strings') or []
    texts += [raw] if isinstance(raw, str) else raw
    texts.append(ship.get('raw_affiliation_string'))
    return '; '.join(dict.fromkeys(t for t in texts if t)) or None


def _insert_external_author(cur, paper_id: int, name: str, affiliation) -> None:
    cur.execute('''
        INSERT INTO "ExternalAuthors" ("PaperID", "FullName", "Affiliation")
        SELECT %s, %s, %s
        WHERE NOT EXISTS (SELECT 1 FROM "ExternalAuthors" WHERE "PaperID" = %s AND "FullName" = %s)
        ON CONFLICT DO NOTHING
    ''', (paper_id, name[:255], (affiliation or '')[:255] or None, paper_id, name[:255]))
