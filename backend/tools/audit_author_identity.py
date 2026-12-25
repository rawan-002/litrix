"""Read-only audit: is the author behind each official or undecided paper
really the linked faculty member? Runs author_identity_check over every paper
with AffiliationVerified = TRUE or IS NULL (ExcludedReason IS NULL) that is
linked to a member of the tenant.

NO DB WRITES. The session is read-only and the connection is closed before
any network call.

Author data, first source that has affiliation text for every author:
    1. authorships stored on the paper
    2. the newest reports/openalex_albaha_works_*.json cache
    3. free single-work lookups by DOI: OpenAlex, then Crossref
Answers from 3 are cached in reports/author_identity_cache_v2/, so an
interrupted run continues where it stopped. The older cache merged the printed
and the profile ORCID, so it is not read.

Output (reports/author_identity_<date>/):
    members.csv   one row per paper + linked member: PaperID, Title, DOI,
        PubYear, Verdict (official / undecided), UserID, Member, Status,
        PaperStatus, PrintedName, Affiliation, Source, MatchedBy,
        MiddleInitialConflict (weak evidence), PossibleShift, Reason
    summary.json  counts by verdict and status, and the PaperIDs to review

A status other than "confirmed" is a reason to look, not a verdict.

Usage (run from backend/):
    python tools/audit_author_identity.py --tenant-slug <slug>
        [--local] [--offline] [--refresh]
CONTACT_EMAIL (or LITRIX_CONTACT_EMAIL) must be set in the environment for
the OpenAlex lookups. --offline skips every network call and needs no email.
--local is required whenever DATABASE_URL is empty
(litrix_db.require_explicit_local()). A non-local DATABASE_URL is refused
unless LITRIX_ALLOW_PROD=1 is set (litrix_db.guard_host()) -- this script
never sets that itself.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter
from datetime import date

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'citations'), os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from litrix_db import setup_utf8_stdout, require_explicit_local, db  # noqa: E402
from author_affiliation import (  # noqa: E402
    _rows, ensure_albaha_detector, fetch_department_patterns, fetch_linked_authors, fetch_users,
    load_works_cache, resolve_authors,
)
from author_identity_check import NEEDS_REVIEW, STATUSES, check_paper  # noqa: E402
from kpi_report import fetch_tenant_id  # noqa: E402

setup_utf8_stdout()

CACHE_DIR = os.path.join('reports', 'author_identity_cache_v2')
FIELDS = [
    'PaperID', 'Title', 'DOI', 'PubYear', 'Verdict', 'UserID', 'Member', 'Status', 'PaperStatus',
    'PrintedName', 'Affiliation', 'Source', 'MatchedBy', 'MiddleInitialConflict', 'PossibleShift', 'Reason',
]


def fetch_papers(conn, tenant_id):
    """Scoped by the linked member's tenant, like the review queue."""
    return _rows(conn, '''
        SELECT rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."OpenAlexWorkID", rp."AffiliationVerified",
               rp."RawData_Log"->'authorships' AS authorships
        FROM "ResearchPaper" rp
        WHERE rp."ExcludedReason" IS NULL AND rp."AffiliationVerified" IS NOT FALSE
          AND EXISTS (SELECT 1 FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID"
                      WHERE a."PaperID" = rp."PaperID" AND u."TenantID" = %s)
        ORDER BY rp."PaperID"
    ''', [tenant_id])


def paper_rows(paper, check):
    def yes_no(value):
        return '' if value is None else 'yes' if value else 'no'
    return [{
        **{k: paper[k] for k in ('PaperID', 'Title', 'DOI', 'PubYear')},
        'Verdict': 'official' if paper['AffiliationVerified'] else 'undecided',
        'UserID': m['user_id'], 'Member': m['member'], 'Status': m['status'], 'PaperStatus': check['status'],
        'PrintedName': m['printed_name'], 'Affiliation': m['affiliation'], 'Source': m['source'],
        'MatchedBy': m['matched_by'], 'MiddleInitialConflict': yes_no(m['middle_initial_conflict']),
        'PossibleShift': yes_no(check['possible_shift']), 'Reason': m.get('reason'),
    } for m in check['members']]


def summarize(rows):
    papers = {r['PaperID']: r for r in rows}.values()
    out = {'papers': len(papers), 'paper_member_rows': len(rows)}
    for verdict in ('official', 'undecided'):
        of_verdict = [r for r in papers if r['Verdict'] == verdict]
        counts = Counter(r['PaperStatus'] for r in of_verdict)
        out[verdict] = {'papers': len(of_verdict), **{s: counts[s] for s in STATUSES},
                        'to_review': [r['PaperID'] for r in of_verdict if r['PaperStatus'] in NEEDS_REVIEW]}
    return out


def write_outputs(rows, summary, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, 'members.csv')
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with open(os.path.join(output_dir, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2)
    print(f'{len(rows)} rows -> {path}')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to audit.')
    parser.add_argument('--local', action='store_true',
                        help='Confirm running against local Postgres (DATABASE_URL empty).')
    parser.add_argument('--offline', action='store_true',
                        help='No network calls: use only stored author data and caches.')
    parser.add_argument('--refresh', action='store_true', help="Ignore this script's own author cache.")
    args = parser.parse_args()

    require_explicit_local(args.local)

    client = None
    if not args.offline:
        contact = os.environ.get('CONTACT_EMAIL') or os.environ.get('LITRIX_CONTACT_EMAIL')
        if not contact:
            raise SystemExit('Set CONTACT_EMAIL (OpenAlex asks for a contact address), or pass --offline.')
        from openalex_client import OpenAlexClient
        client = OpenAlexClient(contact_email=contact, api_key=os.environ.get('OPENALEX_API_KEY'))

    conn = db()
    conn.set_session(readonly=True)
    try:
        tenant_id = fetch_tenant_id(conn, args.tenant_slug)
        papers = fetch_papers(conn, tenant_id)
        users = {u['UserID']: u for u in fetch_users(conn, tenant_id)}
        linked = fetch_linked_authors(conn, tenant_id, [p['PaperID'] for p in papers])
        patterns = {tenant_id: fetch_department_patterns(conn, tenant_id)}
    finally:
        conn.close()
    print(f'DB connection closed. {len(papers)} official or undecided papers with a linked member.')

    ensure_albaha_detector()
    works_cache = load_works_cache()
    rows = []
    for i, p in enumerate(papers, 1):
        entries = resolve_authors(p, works_cache, client, CACHE_DIR, args.refresh)
        members = [users[uid] for uid in sorted(linked[p['PaperID']])]
        rows += paper_rows(p, check_paper(entries, members, patterns))
        if i % 50 == 0:
            print(f'  [{i}/{len(papers)}] papers checked', flush=True)

    summary = summarize(rows)
    write_outputs(rows, summary, os.path.join('reports', f'author_identity_{date.today().isoformat()}'))
    for verdict in ('official', 'undecided'):
        s = summary[verdict]
        print(f"{verdict}: {s['papers']} papers. " + ', '.join(f'{k} {s[k]}' for k in STATUSES))
    print('Anything but "confirmed" is a reason to look at the paper, not a verdict.')


if __name__ == '__main__':
    main()
