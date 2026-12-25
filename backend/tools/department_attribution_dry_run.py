"""Department Attribution -- Slice 2: read-only dry-run report.

Applies the full Rule 1 / Rule 2a / Rule 2b decision (see
backend/analytics/migrations/20261204_department_attribution.sql's header
comment) to every qualifying Authors row and compares today's
Works_In-based per-department paper counts against the new
attribution-based counts. Makes NO database writes -- there is no
--apply flag, and --override-established-year applies only in memory.

Per-author Rule 1 input, in priority order:
  1. Authors.AffiliationRaw, if already backfilled -- used directly.
  2. Else, ResearchPaper.RawData_Log->'authorships', if present --
     department_attribution.matcher.find_our_authorship() is run live,
     in-memory, to pick which authorship is this researcher's and
     classify HOW (orcid/openalex_id/name) -- this is how "every
     name-based match" ends up in the manual-review sample without this
     script ever reading backfill_authors_affiliation.py's own JSONL log.
  3. Else: no Rule-1 input at all; falls straight to Rule 2.

Rule 2a (predecessor_by_year) / 2b (current_department) then uses each
author's CURRENT Works_In.IsCurrentPosition=TRUE department (tie-broken
by most-recent StartDate, then DepartmentID) plus Department.
EstablishedYear/PredecessorDepartmentID, with --override-established-year
DEPT_ID:YEAR (repeatable) applied on top of the real DB values in memory
only.

Tenant scoping is via Users.TenantID -- NEVER ResearchPaper.TenantID
(docs/phase3_known_issues.md (b)).

Before/after counts are reported TWICE: a PRIMARY table restricted to
ResearchPaper.AffiliationVerified = TRUE (what the official department
statistics actually count today) and a SECONDARY table for all papers.

DATABASE_URL-only -- no litrix_db.db(), no load_dotenv(), no Django
fallback, no OpenAlexClient at all (this script never makes a network
call).

--rules year-only (added 2026-12-05, scope change): an independent code
path implementing ONLY the pure year rule -- member's current department,
redirected to PredecessorDepartmentID when PubYear < EstablishedYear --
with zero calls to matcher.py (see resolve_one_year_only()/
fetch_year_only_rows()). --rules full (default) is the original Rule
1/2a/2b logic above, completely unchanged.

Run: cd backend && python tools/department_attribution_dry_run.py [--rules full|year-only] [--tenant-id N] [--override-established-year DEPT_ID:YEAR ...] [--sample-size N] [--out-dir DIR]
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2

if not os.environ.get('DATABASE_URL'):
    print('ERROR: DATABASE_URL must be set. This script is DB-URL-only by '
          'design (read-only report; no litrix_db.db(), no Django fallback).')
    sys.exit(1)

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from department_attribution import matcher  # noqa: E402

REPORTS_DIR = BACKEND_DIR / 'reports'


def load_departments(cur, tenant_id):
    cur.execute(
        'SELECT "DepartmentID", "EstablishedYear", "PredecessorDepartmentID" '
        'FROM "Department" WHERE "TenantID" = %s',
        (tenant_id,),
    )
    return {row[0]: {'EstablishedYear': row[1], 'PredecessorDepartmentID': row[2]} for row in cur.fetchall()}


def load_aliases(cur, tenant_id):
    cur.execute('SELECT "DepartmentID", "Pattern" FROM "DepartmentAlias" WHERE "TenantID" = %s', (tenant_id,))
    return [(row[0], row[1]) for row in cur.fetchall()]


def load_current_departments(cur, tenant_id):
    """UserID -> DepartmentID, one deterministic row per user: most recent
    StartDate wins; DepartmentID ASC breaks an exact tie."""
    cur.execute(
        '''
        SELECT DISTINCT ON (wx."UserID") wx."UserID", wx."DepartmentID"
        FROM "Works_In" wx
        JOIN "Users" u ON u."UserID" = wx."UserID"
        WHERE wx."IsCurrentPosition" = TRUE AND u."TenantID" = %s
        ORDER BY wx."UserID", wx."StartDate" DESC NULLS LAST, wx."DepartmentID" ASC
        ''',
        (tenant_id,),
    )
    return {row[0]: row[1] for row in cur.fetchall()}


def fetch_authorship_rows(cur, tenant_id):
    cur.execute(
        '''
        SELECT a."AuthorLinkID", a."PaperID", a."UserID", a."AuthorNameRaw", a."AffiliationRaw",
               rp."PubYear", rp."AffiliationVerified", rp."DOI",
               rp."RawData_Log"->'authorships' AS authorships_jsonb,
               u."FullName_Ar", u."ScholarDisplayName", u."FirstName", u."LastName",
               COALESCE(NULLIF(TRIM(u."Orcid_ID"), ''), r."ORCID_ID") AS orcid,
               r."OpenAlex_AuthorID" AS openalex_author_id
        FROM "Authors" a
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        JOIN "Users" u ON u."UserID" = a."UserID"
        LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
        WHERE a."UserID" IS NOT NULL AND u."TenantID" = %s
        ''',
        (tenant_id,),
    )
    columns = [c.name for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def candidate_names_for(row):
    names = {row.get('AuthorNameRaw'), row.get('FullName_Ar'), row.get('ScholarDisplayName')}
    first, last = row.get('FirstName'), row.get('LastName')
    if first or last:
        names.add(f'{first or ""} {last or ""}'.strip())
    return {n for n in names if n}


def apply_overrides(departments, overrides):
    """Pure -- returns a NEW dict; never mutates the DB-sourced one."""
    result = {}
    for dept_id, info in departments.items():
        new_info = dict(info)
        if dept_id in overrides:
            new_info['EstablishedYear'] = overrides[dept_id]
        result[dept_id] = new_info
    return result


def resolve_one(row, departments, aliases, current_dept):
    all_matched = []
    sub_basis = None

    if row['AffiliationRaw']:
        dept_id, basis, all_matched = matcher.resolve_department_for_authorship(
            [row['AffiliationRaw']], aliases, current_dept)
        # Recompute, purely for sampling/basis-classification -- never to
        # pick AffiliationRaw itself (that always comes from the column).
        if row['authorships_jsonb']:
            match = matcher.find_our_authorship(
                row['authorships_jsonb'], orcid=row['orcid'],
                openalex_author_id=row['openalex_author_id'],
                candidate_names=candidate_names_for(row),
            )
            if match:
                sub_basis = match['basis']
    elif row['authorships_jsonb']:
        match = matcher.find_our_authorship(
            row['authorships_jsonb'], orcid=row['orcid'],
            openalex_author_id=row['openalex_author_id'],
            candidate_names=candidate_names_for(row),
        )
        if match:
            sub_basis = match['basis']
            dept_id, basis, all_matched = matcher.resolve_department_for_authorship(
                match.get('raw_affiliation_strings') or [], aliases, current_dept)
        else:
            dept_id, basis = None, 'unresolved'
    else:
        dept_id, basis = None, 'unresolved'

    if basis == 'unresolved':
        dept_info = departments.get(current_dept) if current_dept is not None else None
        established_year = dept_info['EstablishedYear'] if dept_info else None
        pub_year = row['PubYear']
        if (established_year is not None and pub_year is not None and pub_year < established_year
                and dept_info and dept_info['PredecessorDepartmentID']):
            dept_id, basis = dept_info['PredecessorDepartmentID'], 'predecessor_by_year'
        elif current_dept is not None:
            dept_id, basis = current_dept, 'current_department'
        else:
            dept_id = None

    return {
        'author_link_id': row['AuthorLinkID'],
        'paper_id': row['PaperID'],
        'user_id': row['UserID'],
        'pub_year': row['PubYear'],
        'affiliation_verified': row['AffiliationVerified'],
        'department_id': dept_id,
        'basis': basis,
        'sub_basis': sub_basis,
        'all_matched_department_ids': all_matched,
    }


def fetch_year_only_rows(cur, tenant_id):
    """Minimal per-Authors-row fetch for --rules year-only: no AffiliationRaw,
    no RawData_Log/authorships, no name/ORCID/OpenAlex columns at all -- this
    mode never calls matcher.py."""
    cur.execute(
        '''
        SELECT a."AuthorLinkID", a."PaperID", a."UserID",
               rp."PubYear", rp."AffiliationVerified"
        FROM "Authors" a
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        JOIN "Users" u ON u."UserID" = a."UserID"
        WHERE a."UserID" IS NOT NULL AND u."TenantID" = %s
        ''',
        (tenant_id,),
    )
    columns = [c.name for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def resolve_one_year_only(row, departments, current_dept):
    """The pure year rule, independent of resolve_one()/matcher.py:
    department of a paper-author = member's current department, EXCEPT if
    that department has an EstablishedYear and a PredecessorDepartmentID and
    the paper's PubYear < EstablishedYear -> the predecessor department.
    One hop only (mirrors department_for_paper() in
    20261205b_department_attribution_year_rule.sql). Zero calls to matcher.py.
    """
    dept_info = departments.get(current_dept) if current_dept is not None else None
    pub_year = row['PubYear']
    if (dept_info and dept_info['EstablishedYear'] is not None
            and dept_info['PredecessorDepartmentID'] is not None
            and pub_year is not None and pub_year < dept_info['EstablishedYear']):
        dept_id, basis = dept_info['PredecessorDepartmentID'], 'predecessor_by_year'
    elif current_dept is not None:
        dept_id, basis = current_dept, 'current_department'
    else:
        dept_id, basis = None, 'unresolved'

    return {
        'author_link_id': row['AuthorLinkID'],
        'paper_id': row['PaperID'],
        'user_id': row['UserID'],
        'pub_year': row['PubYear'],
        'affiliation_verified': row['AffiliationVerified'],
        'department_id': dept_id,
        'basis': basis,
        'sub_basis': None,
        'all_matched_department_ids': [],
    }


def compute_before_counts(cur, tenant_id):
    """Today's Works_In-based counting, distinct (DepartmentID, PaperID)
    pairs, split by AffiliationVerified."""
    cur.execute(
        '''
        SELECT w."DepartmentID", rp."AffiliationVerified", COUNT(DISTINCT rp."PaperID")
        FROM "Works_In" w
        JOIN "Users" u ON u."UserID" = w."UserID"
        JOIN "Authors" a ON a."UserID" = w."UserID"
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        WHERE w."IsCurrentPosition" = TRUE AND u."TenantID" = %s
        GROUP BY w."DepartmentID", rp."AffiliationVerified"
        ''',
        (tenant_id,),
    )
    verified_true, all_papers = defaultdict(int), defaultdict(int)
    for dept_id, verified, count in cur.fetchall():
        all_papers[dept_id] += count
        if verified is True:
            verified_true[dept_id] += count
    return dict(verified_true), dict(all_papers)


def compute_after_counts(resolutions):
    verified_true_pairs, all_pairs = set(), set()
    for r in resolutions:
        if r['department_id'] is None:
            continue
        all_pairs.add((r['department_id'], r['paper_id']))
        if r['affiliation_verified'] is True:
            verified_true_pairs.add((r['department_id'], r['paper_id']))
    verified_true, all_papers = defaultdict(int), defaultdict(int)
    for dept_id, _paper_id in verified_true_pairs:
        verified_true[dept_id] += 1
    for dept_id, _paper_id in all_pairs:
        all_papers[dept_id] += 1
    return dict(verified_true), dict(all_papers)


def build_sample(resolutions, target_size):
    mandatory = [r for r in resolutions if len(r['all_matched_department_ids']) > 1 or r['sub_basis'] == 'name']
    mandatory_ids = {r['author_link_id'] for r in mandatory}
    rest = [r for r in resolutions if r['author_link_id'] not in mandatory_ids]
    rest_sorted = sorted(rest, key=lambda r: r['author_link_id'])
    remaining_slots = max(0, target_size - len(mandatory))
    step = max(1, len(rest_sorted) // remaining_slots) if remaining_slots and rest_sorted else None
    filler = rest_sorted[::step][:remaining_slots] if step else []

    sample = []
    for r in mandatory:
        reason = []
        if len(r['all_matched_department_ids']) > 1:
            reason.append('multi_department_match')
        if r['sub_basis'] == 'name':
            reason.append('name_based_match')
        sample.append({**r, 'reason_in_sample': ','.join(reason)})
    for r in filler:
        sample.append({**r, 'reason_in_sample': 'sample_fill'})
    return sample


def build_report(tenant_id, overrides, resolutions, before_tv, before_all, after_tv, after_all, sample, rules='full'):
    basis_counts = defaultdict(int)
    for r in resolutions:
        basis_counts[r['basis']] += 1
    name_based = sum(1 for r in resolutions if r['sub_basis'] == 'name')
    multi_match = sum(1 for r in resolutions if len(r['all_matched_department_ids']) > 1)

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'tenant_id': tenant_id,
        'rules': rules,
        'overrides_applied': {str(k): v for k, v in overrides.items()},
        'before_counts_by_department_verified_true': {str(k): v for k, v in before_tv.items()},
        'after_counts_by_department_verified_true': {str(k): v for k, v in after_tv.items()},
        'before_counts_by_department_all_papers': {str(k): v for k, v in before_all.items()},
        'after_counts_by_department_all_papers': {str(k): v for k, v in after_all.items()},
        'basis_counts': dict(basis_counts),
        'name_based_match_count': name_based,
        'multi_department_match_count': multi_match,
        'manual_review_sample': sample,
    }


def write_report(report, out_dir):
    """Never silently overwrite an existing report -- a real run's report
    (and a second same-day run, test or real) must never clobber one that
    already exists. If today's file is already there, append an HHMMSS
    time suffix instead."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f'department_attribution_dry_run_{date.today().isoformat()}'
    path = out_dir / f'{stem}.json'
    if path.exists():
        path = out_dir / f"{stem}_{datetime.now().strftime('%H%M%S')}.json"
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return path


def print_human_summary(report):
    print('\n=== PRIMARY (AffiliationVerified = TRUE only) ===')
    depts = sorted(set(report['before_counts_by_department_verified_true']) |
                    set(report['after_counts_by_department_verified_true']))
    for d in depts:
        before = report['before_counts_by_department_verified_true'].get(d, 0)
        after = report['after_counts_by_department_verified_true'].get(d, 0)
        print(f'  Department {d}: before={before}  after={after}')

    print('\n=== SECONDARY (all papers) ===')
    depts = sorted(set(report['before_counts_by_department_all_papers']) |
                    set(report['after_counts_by_department_all_papers']))
    for d in depts:
        before = report['before_counts_by_department_all_papers'].get(d, 0)
        after = report['after_counts_by_department_all_papers'].get(d, 0)
        print(f'  Department {d}: before={before}  after={after}')

    print('\n=== Basis counts ===')
    for basis, count in sorted(report['basis_counts'].items()):
        print(f'  {basis}: {count}')
    print(f"  name-based matches: {report['name_based_match_count']}")
    print(f"  multi-department matches: {report['multi_department_match_count']}")


def _parse_override(value):
    dept_id, _, year = value.partition(':')
    return int(dept_id), int(year)


def main():
    for _stream in ('stdout', 'stderr'):
        s = getattr(sys, _stream)
        if getattr(s, 'encoding', '') and s.encoding.lower() != 'utf-8' and hasattr(s, 'buffer'):
            setattr(sys, _stream, io.TextIOWrapper(s.buffer, encoding='utf-8', errors='replace'))

    ap = argparse.ArgumentParser()
    ap.add_argument('--tenant-id', type=int, default=1)
    ap.add_argument('--rules', choices=['full', 'year-only'], default='full',
                     help="'full' (default) = Rule 1 (AffiliationRaw/authorships via matcher.py) "
                          "+ Rule 2a/2b, unchanged. 'year-only' = the pure year rule alone "
                          "(current department, redirected to PredecessorDepartmentID when "
                          "PubYear < EstablishedYear) -- zero calls to matcher.py.")
    ap.add_argument('--override-established-year', action='append', default=[],
                     metavar='DEPT_ID:YEAR', help='Repeatable, e.g. --override-established-year 4:2015')
    ap.add_argument('--sample-size', type=int, default=20)
    ap.add_argument('--out-dir', type=Path, default=REPORTS_DIR)
    args = ap.parse_args()

    overrides = dict(_parse_override(v) for v in args.override_established_year)

    conn = psycopg2.connect(dsn=os.environ['DATABASE_URL'], connect_timeout=15)
    try:
        conn.set_session(readonly=True)
        cur = conn.cursor()

        departments = apply_overrides(load_departments(cur, args.tenant_id), overrides)
        current_departments = load_current_departments(cur, args.tenant_id)

        if args.rules == 'year-only':
            rows = fetch_year_only_rows(cur, args.tenant_id)
            resolutions = [resolve_one_year_only(row, departments, current_departments.get(row['UserID']))
                           for row in rows]
        else:
            aliases = load_aliases(cur, args.tenant_id)
            rows = fetch_authorship_rows(cur, args.tenant_id)
            resolutions = [resolve_one(row, departments, aliases, current_departments.get(row['UserID']))
                           for row in rows]

        before_tv, before_all = compute_before_counts(cur, args.tenant_id)
        after_tv, after_all = compute_after_counts(resolutions)
        sample = build_sample(resolutions, args.sample_size)
        report = build_report(args.tenant_id, overrides, resolutions, before_tv, before_all, after_tv, after_all,
                               sample, rules=args.rules)

        path = write_report(report, args.out_dir)
        print_human_summary(report)
        print(f'\nReport: {path}')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
