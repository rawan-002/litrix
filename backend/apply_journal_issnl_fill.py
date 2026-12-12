"""Fill "Journals"."IssnL" for rows that have NO ISSN at all
(ISSN_Print, ISSN_Online, IssnL all NULL) but are linked to at least one
official-set paper ("AffiliationVerified" = TRUE AND "ExcludedReason" IS
NULL) -- the 62-of-152 "data gap" slice of the 2026-12-12 rankings-policy
impact report: paper_quartile() has no ISSN to look up for these, so
they fall to unranked purely because the Journals row is missing data,
not because of the new policy itself.

The proposed ISSN-L comes from the venue audit v2's own per-paper,
network-resolved data (reports/paper_venue_audit_2026-12-11_v2/
per_paper.csv -- ResolvedIssnL, falling back to ResolvedIssns only when
that paper's own ResolvedIssns resolve to one distinct ISSN), NEVER
invented or looked up by this tool itself. A Journals row only gets a
proposal when ALL of it:

  1. has at least one official-set linked paper (the row-selection
     filter -- a row with no official-set paper at all doesn't matter
     for the impact report, so this tool doesn't touch it);
  2. every ONE of its linked papers (official or not -- a non-official
     paper sharing this JournalID is just as much evidence of a
     mislink) that the venue audit actually resolved agrees on exactly
     one ISSN-L. A linked paper whose own venue-audit Verdict is
     MIXED_ROW or TRUE_MISLINK (both mean "this paper's own link/
     resolution is already known-bad") disqualifies the ENTIRE row --
     any ISSN-L proposal built partly from a known-mislinked paper is
     exactly the kind of error this tool must never introduce;
  3. that agreed-on ISSN-L actually exists in at least one
     scimagojr<YEAR>.csv file at the repo root, AND the SJR entry's own
     Title, normalized the same way Journals rows dedupe
     (classification.classify.normalize_journal_name -- the one
     existing, established journal-name normalizer in this repo),
     equals our Journals row's own JournalName normalized the same way.
     This is the final sanity check: the ISSN really does belong to the
     journal we think it does, independent of how confident the earlier
     per-paper agreement looked.

Every row failing any of 2/3 is skipped and listed with why, never
silently dropped.

Two steps, mirroring import_scimago_rankings.py's own prepare/apply/
revert shape:

  prepare   Read-only. Writes candidates.csv (one row per JournalID that
            passed every check above) and skipped.csv (every row that
            didn't, with its reason).

  apply     Reads a candidates.csv (from `prepare`). Dry-run by default.
            --apply --confirm: for each candidate, UPDATE "Journals" SET
            "IssnL" = ... WHERE "JournalID" = ... AND "IssnL" IS NULL
            (idempotent -- the WHERE guard means a second run against the
            same candidates.csv, or one that already got some rows
            filled by a prior run, only ever touches rows still NULL),
            and records one "JournalIssnFillAudit" row for --revert. One
            transaction per row. JSONL log under reports/.

            --revert RUN_ID: restores "IssnL" to NULL for only the rows
            this exact run filled (via "JournalIssnFillAudit"."RunID"),
            and only if "IssnL" still equals what this run set (defensive
            -- same "scoped to what this script itself set" pattern as
            every other apply tool's revert in this repo).

2026-12-12: do NOT run --apply against production without explicit
authorization. Build/prepare/dry-run freely; --apply --confirm is gated
the same as every other apply_*.py in this repo.
"""
import argparse
import csv
import json
import os
import sys
import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import RealDictCursor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))  # noqa: E402

from litrix_db import guard_host, resolve_host, setup_utf8_stdout  # noqa: E402
from classification.classify import normalize_journal_name  # noqa: E402
from classification.scimago_import import normalize_issn  # noqa: E402
from validate_journal_rankings import discover_sjr_files, load_sjr_index  # noqa: E402

setup_utf8_stdout()

DEFAULT_PER_PAPER_AUDIT = os.path.join(
    'reports', 'paper_venue_audit_2026-12-11_v2', 'per_paper.csv')

FLAGGED_VERDICTS = {'MIXED_ROW', 'TRUE_MISLINK'}

CANDIDATE_FIELDS = [
    'JournalID', 'JournalName', 'ProposedIssnL', 'SjrTitle', 'SjrYearMatched', 'SourcePaperIDs',
]
SKIPPED_FIELDS = ['JournalID', 'JournalName', 'Reason', 'Detail']


def has_issnl_column(conn):
    cur = conn.cursor()
    cur.execute('''SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'Journals' AND column_name = 'IssnL' ''')
    found = cur.fetchone() is not None
    cur.close()
    return found


def has_audit_table(conn):
    cur = conn.cursor()
    cur.execute('''SELECT 1 FROM information_schema.tables
                    WHERE table_name = 'JournalIssnFillAudit' ''')
    found = cur.fetchone() is not None
    cur.close()
    return found


MIGRATION_HINT = (
    'migrations/20261212_journal_issnl_fill_support.sql'
)


def require_schema(conn):
    """Read-only schema check for prepare/apply/revert. This tool never
    creates the "IssnL" column or "JournalIssnFillAudit" itself -- both
    only ever come from running the migration file named below. Refuses
    (exit 1) rather than silently adapting or crashing later on a raw
    DB error mid-apply."""
    missing = []
    if not has_issnl_column(conn):
        missing.append('"Journals"."IssnL" column')
    if not has_audit_table(conn):
        missing.append('"JournalIssnFillAudit" table')
    if missing:
        print(f'Missing schema: {", ".join(missing)}.', file=sys.stderr)
        print(f'Run: python tools/run_migration.py {MIGRATION_HINT}', file=sys.stderr)
        sys.exit(1)


def load_per_paper_audit(path):
    """PaperID (int) -> {'verdict': str, 'issnl': normalized_or_None,
    'resolved_issns': [normalized, ...]} from the venue audit v2's own
    per-paper, network-resolved data. Missing file simply yields an empty
    dict -- never a new network call here."""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            pid = row.get('PaperID')
            if not pid:
                continue
            resolved = []
            for raw in (row.get('ResolvedIssns') or '').replace(';', ',').split(','):
                n = normalize_issn(raw.strip())
                if n and n not in resolved:
                    resolved.append(n)
            out[int(pid)] = {
                'verdict': (row.get('Verdict') or '').strip(),
                'issnl': normalize_issn((row.get('ResolvedIssnL') or '').strip()),
                'resolved_issns': resolved,
            }
    return out


def candidate_issn_for_paper(audit_entry):
    """This one paper's own candidate ISSN-L, or None if it has none or
    is itself internally ambiguous. Prefers ResolvedIssnL; falls back to
    ResolvedIssns only when that list resolves to exactly one distinct
    normalized ISSN (more than one means even this single paper's own
    resolution disagrees with itself -- not usable as a vote)."""
    if audit_entry['issnl']:
        return audit_entry['issnl']
    distinct = set(audit_entry['resolved_issns'])
    if len(distinct) == 1:
        return next(iter(distinct))
    return None


def fetch_candidate_journals(conn, issnl_col):
    """Journals rows with NO ISSN at all, linked to >=1 official-set
    paper -- the row-selection filter (item 1 in this module's
    docstring)."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    issnl_clause = 'AND j."IssnL" IS NULL' if issnl_col else ''
    cur.execute(f'''
        SELECT j."JournalID", j."JournalName"
        FROM "Journals" j
        WHERE j."ISSN_Print" IS NULL AND j."ISSN_Online" IS NULL {issnl_clause}
          AND EXISTS (
            SELECT 1 FROM "ResearchPaper" rp
            WHERE rp."JournalID" = j."JournalID"
              AND rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
          )
    ''')
    rows = cur.fetchall()
    cur.close()
    return rows


def fetch_linked_paperids(conn, journal_ids):
    """JournalID -> [PaperID, ...], for EVERY linked paper regardless of
    affiliation status (item 2 in this module's docstring needs the
    whole row's evidence, not just the official-set slice)."""
    if not journal_ids:
        return {}
    cur = conn.cursor()
    cur.execute(
        'SELECT "JournalID", "PaperID" FROM "ResearchPaper" WHERE "JournalID" = ANY(%s)',
        (list(journal_ids),),
    )
    out = {}
    for jid, pid in cur.fetchall():
        out.setdefault(jid, []).append(pid)
    cur.close()
    return out


def sjr_entry_any_year(sjr_indexes_by_year, issn):
    """Most-recent-year SJR entry for this ISSN across every discovered
    scimagojr<YEAR>.csv file -- titles are stable across years, so any
    year found is fine for the title sanity check."""
    for year in sorted(sjr_indexes_by_year, reverse=True):
        entry = sjr_indexes_by_year[year].get(issn)
        if entry:
            return year, entry
    return None, None


def compute_fill_proposals(conn, per_paper_audit, sjr_indexes_by_year, issnl_col=None):
    """Returns (proposals: {JournalID: dict of CANDIDATE_FIELDS},
    skipped: [dict of SKIPPED_FIELDS, ...]). Read-only -- issues SELECTs
    against `conn` only."""
    if issnl_col is None:
        issnl_col = has_issnl_column(conn)

    candidate_rows = fetch_candidate_journals(conn, issnl_col)
    linked_by_journal = fetch_linked_paperids(conn, [r['JournalID'] for r in candidate_rows])

    proposals = {}
    skipped = []

    for row in candidate_rows:
        jid, jname = row['JournalID'], row['JournalName']
        linked = linked_by_journal.get(jid, [])

        flagged = []
        votes = []  # [(PaperID, issn), ...]
        for pid in linked:
            audit = per_paper_audit.get(pid)
            if audit is None:
                continue
            if audit['verdict'] in FLAGGED_VERDICTS:
                flagged.append(f'{pid}:{audit["verdict"]}')
                continue
            issn = candidate_issn_for_paper(audit)
            if issn:
                votes.append((pid, issn))

        if flagged:
            skipped.append({'JournalID': jid, 'JournalName': jname,
                             'Reason': 'has_flagged_paper_verdict', 'Detail': ';'.join(flagged)})
            continue
        if not votes:
            skipped.append({'JournalID': jid, 'JournalName': jname,
                             'Reason': 'no_resolvable_linked_papers', 'Detail': ''})
            continue

        distinct = sorted({issn for _, issn in votes})
        if len(distinct) > 1:
            skipped.append({'JournalID': jid, 'JournalName': jname,
                             'Reason': 'resolvable_papers_disagree', 'Detail': ';'.join(distinct)})
            continue

        issn = distinct[0]
        year, entry = sjr_entry_any_year(sjr_indexes_by_year, issn)
        if entry is None:
            skipped.append({'JournalID': jid, 'JournalName': jname,
                             'Reason': 'issn_not_in_any_sjr_file', 'Detail': issn})
            continue

        if normalize_journal_name(jname) != normalize_journal_name(entry['title']):
            skipped.append({'JournalID': jid, 'JournalName': jname,
                             'Reason': 'title_mismatch',
                             'Detail': f'{entry["title"]!r} (SJR {year}) vs {jname!r}'})
            continue

        proposals[jid] = {
            'JournalID': jid, 'JournalName': jname, 'ProposedIssnL': issn,
            'SjrTitle': entry['title'] or '', 'SjrYearMatched': year,
            'SourcePaperIDs': ';'.join(str(pid) for pid, _ in sorted(votes)),
        }

    return proposals, skipped


def _unique_path(base_dir, prefix, ext):
    os.makedirs(base_dir, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    return os.path.join(base_dir, f'{prefix}_{ts}.{ext}')


def db_connect(args):
    if args.target_test:
        return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('DATABASE_URL not set and --target-test not passed. Refusing to connect.')
        sys.exit(1)
    guard_host(resolve_host(database_url))
    return psycopg2.connect(dsn=database_url, connect_timeout=15)


def cmd_prepare(args):
    sjr_files = discover_sjr_files()
    print(f'SJR files found: {sorted(sjr_files.keys())}')
    sjr_indexes_by_year = {year: load_sjr_index(path) for year, path in sjr_files.items()}

    per_paper_audit = load_per_paper_audit(args.per_paper_audit)
    print(f'Venue audit rows loaded from {args.per_paper_audit}: {len(per_paper_audit)}')

    conn = db_connect(args)
    try:
        require_schema(conn)
        proposals, skipped = compute_fill_proposals(conn, per_paper_audit, sjr_indexes_by_year)
    finally:
        conn.close()

    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'journal_issnl_fill')
    cand_path = _unique_path(out_dir, 'candidates', 'csv')
    with open(cand_path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=CANDIDATE_FIELDS)
        w.writeheader()
        for row in sorted(proposals.values(), key=lambda r: r['JournalID']):
            w.writerow(row)

    skip_path = _unique_path(out_dir, 'skipped', 'csv')
    with open(skip_path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=SKIPPED_FIELDS)
        w.writeheader()
        for row in sorted(skipped, key=lambda r: r['JournalID']):
            w.writerow(row)

    reason_counts = {}
    for row in skipped:
        reason_counts[row['Reason']] = reason_counts.get(row['Reason'], 0) + 1

    print(f'\n{cand_path}: {len(proposals)} Journals row(s) proposed for IssnL fill')
    print(f'{skip_path}: {len(skipped)} Journals row(s) skipped')
    print(f'Skip reasons: {reason_counts}')


def load_candidates_csv(path):
    with open(path, encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def cmd_apply(args):
    rows = load_candidates_csv(args.candidates)
    print(f'Loaded {len(rows)} candidate rows from {args.candidates}')

    conn = db_connect(args)
    require_schema(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)

    run_id = args.run_id or f'journal-issnl-fill-{uuid.uuid4().hex[:12]}'
    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'journal_issnl_fill')
    log_path = _unique_path(out_dir, f'apply_{"write" if args.confirm else "dryrun"}', 'jsonl')
    log_entries = []

    n_would_fill = n_would_skip = n_filled = n_skipped = 0

    try:
        for row in rows:
            jid = int(row['JournalID'])
            issnl = row['ProposedIssnL']

            cur.execute('SELECT "IssnL" FROM "Journals" WHERE "JournalID" = %s', (jid,))
            current = cur.fetchone()
            current_issnl = current['IssnL'] if current else None

            if current_issnl is not None:
                n_would_skip += 1
                entry = {'action': 'skip_already_set', 'JournalID': jid, 'CurrentIssnL': current_issnl}
                if args.confirm:
                    n_skipped += 1
                log_entries.append(entry)
                continue

            n_would_fill += 1
            if not args.confirm:
                log_entries.append({'action': 'would_fill', 'JournalID': jid, 'ProposedIssnL': issnl})
                continue

            cur.execute(
                '''UPDATE "Journals" SET "IssnL" = %s WHERE "JournalID" = %s AND "IssnL" IS NULL''',
                (issnl, jid),
            )
            cur.execute(
                '''INSERT INTO "JournalIssnFillAudit" ("JournalID", "OldIssnL", "NewIssnL", "RunID")
                   VALUES (%s, NULL, %s, %s)''',
                (jid, issnl, run_id),
            )
            conn.commit()
            n_filled += 1
            log_entries.append({'action': 'filled', 'JournalID': jid, 'NewIssnL': issnl, 'RunID': run_id})
    finally:
        with open(log_path, 'w', encoding='utf-8') as f:
            for entry in log_entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        cur.close()
        conn.close()

    print(f'\n{log_path}')
    if args.confirm:
        print(f'RunID: {run_id}')
        print(f'filled={n_filled}, skipped_already_set={n_skipped}')
    else:
        print(f'[DRY RUN] would_fill={n_would_fill}, would_skip_already_set={n_would_skip}')
        print('Pass --apply --confirm to write.')


def cmd_revert(args):
    conn = db_connect(args)
    require_schema(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'journal_issnl_fill')
    log_path = _unique_path(out_dir, f'revert_{args.run_id}', 'jsonl')
    log_entries = []
    n_reverted = n_skipped_already_changed = 0

    try:
        cur.execute(
            '''SELECT jifa."IssnFillAuditID", jifa."JournalID", jifa."OldIssnL", jifa."NewIssnL",
                      j."IssnL" AS "CurrentIssnL"
                 FROM "JournalIssnFillAudit" jifa
                 JOIN "Journals" j ON j."JournalID" = jifa."JournalID"
                WHERE jifa."RunID" = %s AND jifa."RevertedAt" IS NULL''',
            (args.run_id,),
        )
        audit_rows = cur.fetchall()
        print(f'{len(audit_rows)} audited row(s) for RunID {args.run_id}')

        for a in audit_rows:
            if a['CurrentIssnL'] != a['NewIssnL']:
                n_skipped_already_changed += 1
                log_entries.append({'action': 'skip_issnl_changed', 'JournalID': a['JournalID']})
                continue

            if args.confirm:
                cur.execute(
                    'UPDATE "Journals" SET "IssnL" = %s WHERE "JournalID" = %s',
                    (a['OldIssnL'], a['JournalID']),
                )
                cur.execute(
                    '''UPDATE "JournalIssnFillAudit" SET "RevertedAt" = now()
                        WHERE "IssnFillAuditID" = %s''',
                    (a['IssnFillAuditID'],),
                )
                conn.commit()
            n_reverted += 1
            log_entries.append({'action': 'reverted' if args.confirm else 'would_revert',
                                 'JournalID': a['JournalID']})
    finally:
        with open(log_path, 'w', encoding='utf-8') as f:
            for entry in log_entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        cur.close()
        conn.close()

    print(f'\n{log_path}')
    if args.confirm:
        print(f'reverted={n_reverted}, skipped_issnl_changed={n_skipped_already_changed}')
    else:
        print(f'[DRY RUN] would_revert={n_reverted}, would_skip_issnl_changed={n_skipped_already_changed}')
        print('Pass --confirm to write.')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target-test', action='store_true',
                     help='Force ::1:5433/litrix_mt_test regardless of DATABASE_URL/.env')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_prepare = sub.add_parser('prepare')
    p_prepare.add_argument('--per-paper-audit', default=DEFAULT_PER_PAPER_AUDIT)
    p_prepare.set_defaults(func=cmd_prepare)

    p_apply = sub.add_parser('apply')
    p_apply.add_argument('candidates')
    p_apply.add_argument('--apply', dest='do_apply', action='store_true')
    p_apply.add_argument('--confirm', action='store_true')
    p_apply.add_argument('--run-id')
    p_apply.set_defaults(func=cmd_apply)

    p_revert = sub.add_parser('revert')
    p_revert.add_argument('run_id')
    p_revert.add_argument('--confirm', action='store_true')
    p_revert.set_defaults(func=cmd_revert)

    args = ap.parse_args()
    if args.target_test:
        print('Target DB host: ::1 (--target-test)')
    else:
        print(f'Target DB host: {resolve_host(os.environ.get("DATABASE_URL"))}')
    if args.cmd == 'apply' and args.confirm and not args.do_apply:
        print('--confirm requires --apply.')
        sys.exit(1)
    args.func(args)


if __name__ == '__main__':
    main()
