"""Import every scimagojr<YEAR>.csv (repo root, 2006-2025) into
"JournalRankings" as Source='SCImago' rows, one per (JournalID,
RankingYear) matched by ISSN -- the data paper_quartile() reads
(migrations/20261212_paper_quartile_function.sql).

2026-12-12 rankings policy: do NOT run --apply against production without
explicit authorization. Build/prepare/dry-run freely; --apply --confirm is
gated the same as every other apply_*.py in this repo.

Two steps:

  prepare   Read-only. Loads every scimagojr<YEAR>.csv, matches each row's
            ISSN(s) against every "Journals" row's own ISSN_Print,
            ISSN_Online, and IssnL (if that column exists), accepting any
            of: the raw 8-char form, "NNNN-NNNN", or "ISSN NNNN-NNNN" --
            all normalized the same way as classification/scimago_import.py's
            normalize_issn(). Writes candidates.csv (one row per matched
            (JournalID, RankingYear) -- deduped; a RankingYear where the
            matched SJR rows disagree on Quartile is written to
            conflicts.csv instead and excluded from candidates) plus a
            summary of unmatched SJR rows per year.

  apply     Reads a candidates.csv (from `prepare`). Dry-run by default.
            --apply --confirm: for each candidate, checks for ANY existing
            "JournalRankings" row at that (JournalID, RankingYear) slot,
            any Source -- production has a real UNIQUE("JournalID",
            "RankingYear") constraint ("unique_journal_year"), one row per
            slot REGARDLESS of Source. If the existing row is already
            Source='SCImago', skip as 'skip_already_exists' (idempotent
            re-run). If it's a DIFFERENT Source (Scopus, or the mislabeled
            lowercase 'scimago'), skip as 'blocked_by_other_source' --
            never crash on the INSERT -- and count/log it separately from
            an ordinary already-exists skip, since it means
            apply_archive_non_scimago_rankings.py needs to run first to
            free that slot (see its own docstring and
            reports/quartile_policy_release_plan.md's release order).
            Only when the slot is free does it INSERT and record one
            "ScimagoImportAudit" row (RunID = this run's id) for --revert.
            One transaction per candidate row. JSONL log under reports/.

            The inserted "JournalRankings" row's "Issn" is always NULL --
            production has a real UNIQUE("Issn") constraint
            ("unique_rank_issn"), and a journal with more than one
            RankingYear in the candidates matches the SAME Issn for every
            one of its rows, which collided on that constraint on the very
            first production --apply. paper_quartile()
            (migrations/20261212_paper_quartile_function.sql) keys on
            JournalID + RankingYear, never on Issn, so nothing reads this
            column off these rows. The ISSN that matched is recorded in
            "ScimagoImportAudit"."MatchedIssn" instead
            (migrations/20261213_scimago_import_audit_matched_issn.sql),
            purely for traceability.

            --revert RUN_ID: deletes only the "JournalRankings" rows this
            exact run inserted (via "ScimagoImportAudit"."RunID"), and only
            if they still have Source='SCImago' (defensive -- same
            "scoped to what this script itself set" pattern as every other
            apply tool's revert in this repo).
"""
import argparse
import csv
import glob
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
from classification.scimago_import import (  # noqa: E402
    extract_journal_issns, parse_sjr, split_issn_field,
)

setup_utf8_stdout()

CANDIDATE_FIELDS = [
    'JournalID', 'JournalName', 'RankingYear', 'Quartile', 'ImpactFactor',
    'Category', 'NormalizedName', 'MatchedIssn', 'MatchedField',
]
CONFLICT_FIELDS = [
    'JournalID', 'JournalName', 'RankingYear', 'DisagreeingQuartiles', 'MatchedIssns',
]


def discover_sjr_files():
    """{year: path} for every scimagojr<YEAR>.csv at the repo root."""
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
    files = {}
    for path in glob.glob(os.path.join(root, 'scimagojr*.csv')):
        base = os.path.basename(path)
        digits = ''.join(c for c in base if c.isdigit())
        if len(digits) == 4:
            files[int(digits)] = path
    return files


def load_sjr_rows(path):
    """[(normalized_issns, quartile, sjr, category, normalized_title)] for one year file."""
    out = []
    with open(path, encoding='utf-8-sig') as f:
        sample = f.read(2048)
        f.seek(0)
        delim = ';' if sample.count(';') > sample.count(',') else ','
        reader = csv.DictReader(f, delimiter=delim)
        col_title = next((c for c in reader.fieldnames if c.lower() == 'title'), None)
        col_issn = next((c for c in reader.fieldnames if c.lower() == 'issn'), None)
        col_quartile = next((c for c in reader.fieldnames if 'best quartile' in c.lower()), None)
        col_sjr = next((c for c in reader.fieldnames if c.lower() == 'sjr'), None)
        col_categories = next((c for c in reader.fieldnames if c.lower() == 'categories'), None)

        for row in reader:
            title = (row.get(col_title) or '').strip()
            issn_raw = row.get(col_issn) or ''
            quartile = (row.get(col_quartile) or '').strip() or None
            if quartile == '-':
                quartile = None
            sjr = parse_sjr(row.get(col_sjr) or '')
            category = (row.get(col_categories) or '').strip() if col_categories else None

            issns = split_issn_field(issn_raw)
            if not issns:
                continue
            out.append((issns, quartile, sjr, category, title))
    return out


def has_audit_table(conn):
    cur = conn.cursor()
    cur.execute('''SELECT 1 FROM information_schema.tables
                    WHERE table_name = 'ScimagoImportAudit' ''')
    found = cur.fetchone() is not None
    cur.close()
    return found


def require_audit_table(conn):
    """Read-only check. This tool never creates "ScimagoImportAudit"
    itself -- it only ever comes from running the migration file named
    below. Refuses (exit 1) rather than crashing later on a raw DB error
    mid-apply."""
    if not has_audit_table(conn):
        print('Missing schema: "ScimagoImportAudit" table.', file=sys.stderr)
        print('Run: python tools/run_migration.py migrations/20261212_scimago_import_audit.sql',
              file=sys.stderr)
        sys.exit(1)


def has_matched_issn_column(conn):
    cur = conn.cursor()
    cur.execute('''SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'ScimagoImportAudit' AND column_name = 'MatchedIssn' ''')
    found = cur.fetchone() is not None
    cur.close()
    return found


def require_matched_issn_column(conn):
    """Read-only check, same pattern as require_audit_table. cmd_apply
    records the matched ISSN here instead of on "JournalRankings"."Issn"
    (which production's "unique_rank_issn" constraint allows only one row
    per value) -- refuse rather than crash mid-apply if the column is
    missing."""
    if not has_matched_issn_column(conn):
        print('Missing schema: "ScimagoImportAudit"."MatchedIssn" column.', file=sys.stderr)
        print('Run: python tools/run_migration.py '
              'migrations/20261213_scimago_import_audit_matched_issn.sql', file=sys.stderr)
        sys.exit(1)


def load_journal_issn_map(conn):
    """normalized_issn -> [(JournalID, JournalName)], from every Journals
    row's own ISSN(s) -- classification.scimago_import.extract_journal_issns()
    across ISSN_Print/ISSN_Online/IssnL (if present), the same shared
    extractor validate_journal_rankings.py, quartile_policy_impact_report.py
    and apply_journal_issnl_fill.py use."""
    cur = conn.cursor()
    cur.execute('''
        SELECT column_name FROM information_schema.columns
         WHERE table_name = 'Journals' AND column_name = 'IssnL'
    ''')
    has_issnl = cur.fetchone() is not None

    cols = '"ISSN_Print", "ISSN_Online"' + (', "IssnL"' if has_issnl else '')
    cur.execute(f'SELECT "JournalID", "JournalName", {cols} FROM "Journals"')
    col_names = ['ISSN_Print', 'ISSN_Online'] + (['IssnL'] if has_issnl else [])

    issn_map = {}
    for row in cur.fetchall():
        jid, jname = row[0], row[1]
        row_dict = dict(zip(col_names, row[2:]))
        for norm in extract_journal_issns(row_dict):
            issn_map.setdefault(norm, []).append((jid, jname))
    cur.close()
    return issn_map, has_issnl


def build_candidates(sjr_files, issn_map):
    """Returns (candidates, conflicts, unmatched_counts_by_year).

    candidates: {(JournalID, RankingYear): dict of CANDIDATE_FIELDS}
    conflicts:  {(JournalID, RankingYear): dict of CONFLICT_FIELDS}
    """
    # (JournalID, RankingYear) -> list of (quartile, sjr, category, norm_name, issn, field)
    matches = {}
    unmatched_counts = {}

    for year, path in sorted(sjr_files.items()):
        unmatched_counts[year] = 0
        for issns, quartile, sjr, category, title in load_sjr_rows(path):
            matched_any = False
            for issn in issns:
                for jid, jname in issn_map.get(issn, []):
                    matched_any = True
                    matches.setdefault((jid, year), []).append(
                        (quartile, sjr, category, title, issn, jname)
                    )
            if not matched_any:
                unmatched_counts[year] += 1

    candidates, conflicts = {}, {}
    for (jid, year), rows in matches.items():
        quartiles = {q for q, *_ in rows if q is not None}
        jname = rows[0][5]
        if len(quartiles) > 1:
            conflicts[(jid, year)] = {
                'JournalID': jid, 'JournalName': jname, 'RankingYear': year,
                'DisagreeingQuartiles': ';'.join(sorted(quartiles)),
                'MatchedIssns': ';'.join(sorted({r[4] for r in rows})),
            }
            continue
        quartile = next(iter(quartiles), None)
        sjr_val = next((s for _, s, *_ in rows if s is not None), None)
        category = next((c for _, _, c, *_ in rows if c), None)
        norm_name = next((t for *_, t, _, _ in rows if t), None)
        issn, field = rows[0][4], 'Own/IssnL'
        candidates[(jid, year)] = {
            'JournalID': jid, 'JournalName': jname, 'RankingYear': year,
            'Quartile': quartile or '', 'ImpactFactor': sjr_val if sjr_val is not None else '',
            'Category': category or '', 'NormalizedName': norm_name or '',
            'MatchedIssn': issn, 'MatchedField': field,
        }
    return candidates, conflicts, unmatched_counts


def _unique_path(base_dir, prefix, ext):
    os.makedirs(base_dir, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    return os.path.join(base_dir, f'{prefix}_{ts}.{ext}')


def cmd_prepare(args):
    sjr_files = discover_sjr_files()
    print(f'SJR files found: {sorted(sjr_files.keys())}')
    if not sjr_files:
        print('No scimagojr*.csv files found at repo root. Nothing to do.')
        return

    conn = db_connect(args)
    try:
        issn_map, has_issnl = load_journal_issn_map(conn)
    finally:
        conn.close()
    print(f'Journals table has IssnL column: {has_issnl}')
    print(f'{len(issn_map)} distinct normalized ISSNs known across all Journals rows')

    candidates, conflicts, unmatched_counts = build_candidates(sjr_files, issn_map)

    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'scimago_import')
    cand_path = _unique_path(out_dir, 'candidates', 'csv')
    with open(cand_path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=CANDIDATE_FIELDS)
        w.writeheader()
        for row in sorted(candidates.values(), key=lambda r: (r['JournalID'], r['RankingYear'])):
            w.writerow(row)

    conf_path = _unique_path(out_dir, 'conflicts', 'csv')
    with open(conf_path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=CONFLICT_FIELDS)
        w.writeheader()
        for row in sorted(conflicts.values(), key=lambda r: (r['JournalID'], r['RankingYear'])):
            w.writerow(row)

    print(f'\n{cand_path}: {len(candidates)} candidate (JournalID, RankingYear) rows')
    print(f'{conf_path}: {len(conflicts)} conflicting (JournalID, RankingYear) rows (excluded from candidates)')
    print('\nUnmatched SJR rows per year (no Journals row has a matching ISSN):')
    for year, n in sorted(unmatched_counts.items()):
        print(f'  {year}: {n}')


def db_connect(args):
    if args.target_test:
        return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('DATABASE_URL not set and --target-test not passed. Refusing to connect.')
        sys.exit(1)
    guard_host(resolve_host(database_url))
    return psycopg2.connect(dsn=database_url, connect_timeout=15)


def load_candidates_csv(path):
    with open(path, encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def cmd_apply(args):
    rows = load_candidates_csv(args.candidates)
    print(f'Loaded {len(rows)} candidate rows from {args.candidates}')

    conn = db_connect(args)
    require_audit_table(conn)
    require_matched_issn_column(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)

    run_id = args.run_id or f'scimago-import-{uuid.uuid4().hex[:12]}'
    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'scimago_import')
    log_path = _unique_path(out_dir, f'apply_{"write" if args.confirm else "dryrun"}', 'jsonl')
    log_entries = []

    n_would_insert = n_would_skip = n_inserted = n_skipped = 0
    n_would_block = n_blocked = 0

    try:
        for row in rows:
            jid = int(row['JournalID'])
            year = int(row['RankingYear'])
            quartile = row['Quartile'] or None
            impact_factor = float(row['ImpactFactor']) if row['ImpactFactor'] else None
            category = row['Category'] or None
            norm_name = row['NormalizedName'] or None
            issn = row['MatchedIssn'] or None

            # Production has UNIQUE("JournalID", "RankingYear")
            # (unique_journal_year) -- ONE row per year REGARDLESS of
            # Source. Check for ANY row at this (JournalID, RankingYear)
            # slot, not just an existing SCImago one, or the INSERT below
            # would crash on a slot a Scopus/lowercase-'scimago' row
            # still occupies (see apply_archive_non_scimago_rankings.py,
            # which must run first to free those slots).
            cur.execute(
                '''SELECT "RankingID", "Source" FROM "JournalRankings"
                    WHERE "JournalID" = %s AND "RankingYear" = %s''',
                (jid, year),
            )
            existing = cur.fetchone()

            if existing and existing['Source'] == 'SCImago':
                n_would_skip += 1
                entry = {'action': 'skip_already_exists', 'JournalID': jid, 'RankingYear': year,
                         'RankingID': existing['RankingID']}
                if args.confirm:
                    n_skipped += 1
                log_entries.append(entry)
                continue

            if existing and existing['Source'] != 'SCImago':
                n_would_block += 1
                entry = {'action': 'blocked_by_other_source', 'JournalID': jid, 'RankingYear': year,
                         'RankingID': existing['RankingID'], 'Source': existing['Source']}
                if args.confirm:
                    n_blocked += 1
                log_entries.append(entry)
                continue

            n_would_insert += 1
            if not args.confirm:
                log_entries.append({'action': 'would_insert', 'JournalID': jid, 'RankingYear': year,
                                     'Quartile': quartile})
                continue

            cur.execute(
                '''INSERT INTO "JournalRankings"
                       ("JournalID", "RankingYear", "Source", "Quartile", "ImpactFactor",
                        "Issn", "Category", "NormalizedName")
                   VALUES (%s, %s, 'SCImago', %s, %s, NULL, %s, %s)
                   RETURNING "RankingID"''',
                (jid, year, quartile, impact_factor, category, norm_name),
            )
            ranking_id = cur.fetchone()['RankingID']
            cur.execute(
                '''INSERT INTO "ScimagoImportAudit" ("RankingID", "RunID", "MatchedIssn")
                   VALUES (%s, %s, %s)''',
                (ranking_id, run_id, issn),
            )
            conn.commit()
            n_inserted += 1
            log_entries.append({'action': 'inserted', 'JournalID': jid, 'RankingYear': year,
                                 'Quartile': quartile, 'RankingID': ranking_id, 'RunID': run_id})
    finally:
        with open(log_path, 'w', encoding='utf-8') as f:
            for entry in log_entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        cur.close()
        conn.close()

    print(f'\n{log_path}')
    if args.confirm:
        print(f'RunID: {run_id}')
        print(f'inserted={n_inserted}, skipped_already_exists={n_skipped}, '
              f'blocked_by_other_source={n_blocked}')
    else:
        print(f'[DRY RUN] would_insert={n_would_insert}, would_skip_already_exists={n_would_skip}, '
              f'would_block_by_other_source={n_would_block}')
        print('Pass --apply --confirm to write.')


def cmd_revert(args):
    conn = db_connect(args)
    require_audit_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    out_dir = os.path.join(os.path.dirname(__file__), 'reports', 'scimago_import')
    log_path = _unique_path(out_dir, f'revert_{args.run_id}', 'jsonl')
    log_entries = []
    n_reverted = n_skipped_already_changed = 0

    try:
        cur.execute(
            '''SELECT saa."ImportAuditID", saa."RankingID", jr."Source"
                 FROM "ScimagoImportAudit" saa
                 JOIN "JournalRankings" jr ON jr."RankingID" = saa."RankingID"
                WHERE saa."RunID" = %s AND saa."RevertedAt" IS NULL''',
            (args.run_id,),
        )
        audit_rows = cur.fetchall()
        print(f'{len(audit_rows)} audited row(s) for RunID {args.run_id}')

        for a in audit_rows:
            if a['Source'] != 'SCImago':
                n_skipped_already_changed += 1
                log_entries.append({'action': 'skip_source_changed', 'RankingID': a['RankingID']})
                continue

            if args.confirm:
                cur.execute('DELETE FROM "JournalRankings" WHERE "RankingID" = %s', (a['RankingID'],))
                cur.execute(
                    '''UPDATE "ScimagoImportAudit" SET "RevertedAt" = now()
                        WHERE "ImportAuditID" = %s''',
                    (a['ImportAuditID'],),
                )
                conn.commit()
            n_reverted += 1
            log_entries.append({'action': 'reverted' if args.confirm else 'would_revert',
                                 'RankingID': a['RankingID']})
    finally:
        with open(log_path, 'w', encoding='utf-8') as f:
            for entry in log_entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        cur.close()
        conn.close()

    print(f'\n{log_path}')
    if args.confirm:
        print(f'reverted={n_reverted}, skipped_source_changed={n_skipped_already_changed}')
    else:
        print(f'[DRY RUN] would_revert={n_reverted}, would_skip_source_changed={n_skipped_already_changed}')
        print('Pass --confirm to write.')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target-test', action='store_true',
                     help='Force ::1:5433/litrix_mt_test regardless of DATABASE_URL/.env')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_prepare = sub.add_parser('prepare')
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
    if args.cmd == 'apply' and args.confirm and not args.do_apply:
        print('--confirm requires --apply.')
        sys.exit(1)
    args.func(args)


if __name__ == '__main__':
    main()
