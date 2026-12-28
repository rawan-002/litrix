"""Add publication dates, Web of Science records and printed addresses from Web of
Science "Full Record" exports (2026-12-23).

Writes only:
  ResearchPaper."PubDate" / "PubDatePrecision" / "PubDateSource"
  PaperWosRecord (record number, indexes, document type, linked members' printed
  names and addresses)
It never writes "PubYear", "Indexing", "AffiliationVerified", "Authors" or a
department.

Members (match_members): Users."WosResearcherID" first, then an ORCID printed in the
export, then the name. A name alone only confirms a member who is already linked to
the paper. Identifiers are compared with every member of the tenant, and these go to
the member CSV instead of being used:
  link_candidate            an identifier finds a member who is not linked to the paper
  identifier_conflict       identifiers point to two members, or to two authors
  identifier_name_mismatch  the author with the member's identifier has another name
  different_researcher_id   same name, but another ResearcherID. This does not mean
                            another person: one person can have two ResearcherIDs.
Stored addresses are never removed or changed. When this run finds something else for
that member, the stored value stays and the difference is reported (addresses_kept).

Matching papers (wos_export.match_records): normalized DOI, then the WoS record number
stored before, then normalized title with the year within 1. Anything ambiguous is reported, never guessed.

Dates (publication_date.py):
  - WoS "Publication Date" + "Publication Year" first. Crossref adds detail when
    WoS has no day, and is the source for papers that are not in WoS.
  - A date is written only when its year equals "PubYear". Papers without a
    "PubYear", and papers whose year differs, go to the review CSV unchanged.
  - Crossref is asked only about papers that are official or undecided.
  - A re-run replaces the dates this tool wrote. If Crossref did not answer this
    time, only with a more precise date. A paper whose stored WoS record is not in
    the files keeps its date. A date with any other source, such as 'manual', is
    never touched.

Excluded papers get nothing.

Safety: dry run by default in a read-only session; --apply writes in ONE
transaction. Every Crossref lookup is finished and cached (reports/crossref_dates/)
before the write transaction opens. Safe to run twice.

Output:
  reports/wos_enrichment_{dryrun,apply}_<UTC>.csv   one row per match or change
  reports/wos_date_review_<UTC>.csv                 papers that need a decision
  reports/wos_member_review_<UTC>.csv               members that need a decision

Needs migrations/20261225_wos_researcher_id.sql.

Usage (run from backend/):
    python tools/enrich_from_wos.py --tenant-slug <slug> --input <xls> [<xls> ...]
        [--apply] [--refresh] [--local]
--refresh asks Crossref again instead of using the cache. --local is required
whenever DATABASE_URL is empty. A non-local DATABASE_URL is refused unless
LITRIX_ALLOW_PROD=1 is set (litrix_db.guard_host()); this script never sets that.
LITRIX_CONTACT_EMAIL, when set, is sent to Crossref for its polite pool.
"""
import argparse
import csv
import os
import sys
from collections import Counter
from datetime import datetime, timezone

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND_DIR, 'tools'), BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from crossref_dates import CROSSREF_FIELDS, CrossrefDates  # noqa: E402,F401
from kpi_report import fetch_tenant_id  # noqa: E402
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402
from wos_export import WosExportError, badge_names, newest_records, read_export  # noqa: E402
from wos_service.stored_papers import (  # noqa: E402,F401
    date_text, load_state, lookup_doi, match_members, merge_addresses, plan, write,
)

setup_utf8_stdout()

REPORT_FIELDS = ['Action', 'PaperID', 'Title', 'PubYear', 'DOI', 'WosID', 'MatchedBy', 'Indexes', 'OldDate',
                 'NewDate', 'Precision', 'DateSource', 'WosPublicationDate', 'EarlyAccess', 'MembersWithAddress',
                 'Reason']
REVIEW_FIELDS = ['PaperID', 'Title', 'DOI', 'PubYear', 'Reason', 'WosYear', 'WosPublicationDate', 'WosEarlyAccess',
                 'CrossrefPrint', 'CrossrefOnline', 'DocumentType', 'WosID']
MEMBER_FIELDS = ['Issue', 'PaperID', 'Title', 'WosID', 'UserID', 'Member', 'PrintedName', 'MatchedBy', 'Detail']


# ---------------------------------------------------------------------------
# Input files
# ---------------------------------------------------------------------------

def read_inputs(paths):
    """(records, problems). The same record in two files counts once: the newest
    export wins."""
    everything, problems = [], []
    for path in paths:
        try:
            records, bad = read_export(path)
        except (WosExportError, OSError) as err:
            raise SystemExit(f'{path}: {err}')
        problems += [f'{os.path.basename(path)}: {p}' for p in bad]
        everything += records
    return newest_records(everything), problems


# ---------------------------------------------------------------------------
# Crossref (no database access)
# ---------------------------------------------------------------------------

def dois_to_look_up(papers, by_paper):
    """DOIs of official or undecided papers whose date Crossref could add,
    improve, or explain in the review CSV."""
    wanted = set()
    for p in papers:
        if p['ExcludedReason'] or p['AffiliationVerified'] is False:
            continue
        record = by_paper.get(p['PaperID'])
        if record and record.year == p['PubYear'] and record.published.precision == 'day':
            continue
        doi = lookup_doi(p, record)
        if doi:
            wanted.add(doi)
    return sorted(wanted)


def print_summary(records, result):
    actions = Counter(r['Action'].split(';')[0] for r in result['report'])
    print(f'WoS records read: {len(records)}')
    print(f'  matched: {result["matched"]}   unmatched: {actions["unmatched"]}   ambiguous: {actions["ambiguous"]}   '
          f'DOI conflict: {actions["doi_conflict"]}   excluded paper: {actions["excluded"]}')
    print(f'Records: {actions["record_add"]} new, {actions["record_update"]} changed, '
          f'{actions["record_unchanged"]} unchanged, {actions["record_conflict"]} conflicts')
    print(f'Dates to write: {len(result["dates"])}')
    for (source, precision), n in sorted(Counter((s, d.precision) for _, (d, s) in result['dates']).items()):
        print(f'  {source:<16} {precision:<6} {n}')
    print('Papers per index (all matched papers):')
    per_index = Counter(name for r in result['report'] if r['PaperID'] and r['Action'].startswith('record_')
                        and not r['Action'].startswith('record_conflict')
                        for name in badge_names(r['Indexes'].split(', ')))
    for name, n in per_index.most_common():
        print(f'  {name:<5} {n}')
    conflicts = sum('differs from PubYear' in r['Reason'] for r in result['review'])
    print(f'Review CSV: {len(result["review"])} papers ({conflicts} year conflicts, '
          f'{len(result["review"]) - conflicts} without PubYear)')
    issues = Counter(i['Issue'] for i in result['member_review'])
    print(f'Member CSV: {len(result["member_review"])} rows' + ''.join(f'\n  {k:<25} {n}' for k, n in issues.most_common()))


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator='\n', restval='')
        writer.writeheader()
        writer.writerows(rows)
    return path


def connect(tenant_slug, readonly):
    conn = db()
    try:
        conn.set_session(readonly=readonly)
        return conn, fetch_tenant_id(conn, tenant_slug)
    except BaseException:
        conn.close()
        raise


def main(argv=None, crossref=None, output_dir='reports'):
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant-slug', required=True, help='Active Tenant.Slug to enrich.')
    parser.add_argument('--input', required=True, nargs='+', help='WoS Full Record exports (.xls).')
    parser.add_argument('--apply', action='store_true', help='Write. Default: dry run.')
    parser.add_argument('--refresh', action='store_true', help='Ask Crossref again instead of using the cache.')
    parser.add_argument('--local', action='store_true',
                        help='Confirm running against local Postgres (DATABASE_URL empty).')
    args = parser.parse_args(argv)

    require_explicit_local(args.local)
    records, problems = read_inputs(args.input)
    for p in problems:
        print(f'Skipped {p}')
    print(f'Mode: {"APPLY" if args.apply else "DRY RUN"}')

    conn, tenant_id = connect(args.tenant_slug, readonly=True)
    try:
        state = load_state(conn, tenant_id, records)
    finally:
        conn.close()                    # nothing stays open during the lookups
    by_paper = {m.paper_ids[0]: m.record for m in state['matches'] if m.status == 'matched'}
    crossref = crossref or CrossrefDates(refresh=args.refresh)
    crossref.load(dois_to_look_up(state['papers'], by_paper))

    if args.apply:
        conn, tenant_id = connect(args.tenant_slug, readonly=False)
        try:
            # Read again under a lock: the lookups took time.
            result = plan(**load_state(conn, tenant_id, records, lock=True), crossref=crossref)
            with conn.cursor() as cur:
                write(cur, tenant_id, result)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        print('Committed.')
    else:
        result = plan(**state, crossref=crossref)

    print_summary(records, result)
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%S%fZ')
    mode = 'apply' if args.apply else 'dryrun'
    report = write_csv(os.path.join(output_dir, f'wos_enrichment_{mode}_{stamp}.csv'), REPORT_FIELDS, result['report'])
    review = write_csv(os.path.join(output_dir, f'wos_date_review_{stamp}.csv'), REVIEW_FIELDS, result['review'])
    members = write_csv(os.path.join(output_dir, f'wos_member_review_{stamp}.csv'), MEMBER_FIELDS, result['member_review'])
    print(f'Report: {report}\nReview: {review}\nMembers: {members}')
    return result


if __name__ == '__main__':
    main()
