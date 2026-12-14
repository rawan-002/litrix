"""Apply audit_duplicate_papers.py's reviewed pairs.csv -- 2026-12-14
(duplicate-paper audit, phase 2). Per reports/duplicate_audit_2026-12-14/
design_note_phase2.md.

For each (ProposedSurvivorPaperID, ProposedLoserPaperID) row in a
human-reviewed pairs.csv (edit/delete rows there to approve only some
pairs -- this script trusts every row it's given, same as
apply_journal_merge.py trusts merge_candidates.csv):
  1. Unions the loser's "Authors" rows onto the survivor -- skips any
     loser author whose UserID (if linked) or normalized AuthorNameRaw
     (if not) the survivor already has, appends the rest after the
     survivor's current max AuthorOrder. "Authors"."AuthorLinkID" is a
     surrogate PK (nullable UserID, no UNIQUE(UserID, PaperID)) -- every
     newly INSERTed row's own AuthorLinkID is captured for --revert.
  2. Unions the loser's "ExternalAuthors" rows onto the survivor -- skips
     any loser row whose normalized FullName the survivor already has.
     Newly inserted "ExtAuthorID"s are captured for --revert.
  3. citations = max(survivor, loser) -- written into the SAME JSONB leaf
     audit_duplicate_papers.py's own fetch_candidate_papers() reads first
     ("RawData_Log"->'cited_by'->>'value'), never downgraded, never
     touching any other "RawData_Log" key.
  4. Sets the LOSER's "ExcludedReason" = 'duplicate', "ExcludedAt" = now(),
     "DuplicateOfPaperID" = survivor. The loser row is NEVER deleted --
     see the design note's FK walkthrough (reports/duplicate_audit_2026-12-14/
     design_note_phase2.md) for why every one of ResearchPaper's 27
     inbound FKs stays satisfied by a kept-but-excluded row.

The CSV is a point-in-time planner snapshot and is NEVER trusted blindly:
every row re-fetches both sides' CURRENT state under FOR UPDATE at apply
time and re-derives everything (which authors/externals are already
present, which citations value is currently higher) fresh.

Re-checks, never trusts the CSV:
  - Refuses (skips, logged) if survivor == loser.
  - Refuses (skips, logged) if either PaperID doesn't exist, or they're on
    different TenantID (defensive -- should never happen; pairs.csv is
    already scoped to one --tenant-id run).
  - Refuses (skips, logged) if the loser is ALREADY excluded for a
    DIFFERENT reason ("ExcludedReason" IS NOT NULL AND != 'duplicate') --
    never overwrites an existing, unrelated exclusion rationale.
  - Refuses (skips, logged) if the proposed SURVIVOR is itself already
    excluded ("ExcludedReason" IS NOT NULL) -- the CSV is stale (this is
    the normal, expected outcome for a "chained" row in a 3+-paper
    cluster once a stronger member has already absorbed it earlier in
    the SAME run -- see the transitivity note below; depending on row
    order, such a row may instead be caught by the loser-already-
    excluded check above it, equally safely).
  - Treats the loser already pointing at this exact survivor
    ("ExcludedReason" = 'duplicate' AND "DuplicateOfPaperID" = survivor)
    as a no-op success (idempotent re-run), not an error.

Cluster transitivity, handled WITHOUT any special cluster-aware logic:
survivor_score() is a scalar per-paper function, so pairwise and cluster-
wide "best" always agree -- choose_survivor([A,B]) and
choose_survivor([A,B,C]) can never disagree on which paper wins among any
two of them. For a 3+ cluster, pairs.csv lists one row per pairwise
comparison that blocking actually found; processing every row in any
order is safe: a row between two non-winning members is naturally skipped
-- either because its "survivor" side was already excluded by an earlier
row in the same run ('skipped_survivor_itself_excluded'), or because its
loser side was (it's already pointing at the TRUE global survivor,
'skipped_loser_already_excluded') -- whichever check this function hits
first for that row. Either way every true loser still gets (or already
has) a direct row against the global survivor (that's how it ended up in
the same clusters.csv group to begin with).

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together.
  - One transaction PER ROW: a failure on one pair never aborts the rest.
  - Every row's outcome is appended to a JSONL log under reports/,
    whether or not --apply was passed.
  - --local / require_explicit_local(): refuses to run against an empty
    DATABASE_URL unless --local is passed -- same convention as every
    other apply_*.py in this repo. db()'s own guard_host() separately
    refuses any non-local host unless LITRIX_ALLOW_PROD=1.
  - --revert RUN_ID (optionally scoped to --loser-paper-id): removes
    exactly the Authors/ExternalAuthors rows this run inserted (by their
    own captured surrogate PKs, never by a re-derived name/UserID match),
    restores the survivor's citations to its captured before-value, and
    clears the loser's ExcludedReason/ExcludedAt/DuplicateOfPaperID --
    only when the loser's CURRENT state still matches what this run set
    (same marker-scoping convention as apply_journal_merge.py's
    --revert). Marks the audit row RevertedAt (never deleted).

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_duplicate_exclusion.py reports/duplicate_audit_2026-12-14/pairs.csv
    python apply_duplicate_exclusion.py reports/duplicate_audit_2026-12-14/pairs.csv --apply --confirm
    python apply_duplicate_exclusion.py --revert RUN_ID --apply --confirm
    python apply_duplicate_exclusion.py --revert RUN_ID --apply --confirm --loser-paper-id 7860
"""
import argparse
import csv
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402

setup_utf8_stdout()

_WS_RE = re.compile(r'\s+')


def normalize_name(name):
    """Lowercased, whitespace-collapsed -- just enough to dedupe
    "the same person typed slightly differently", never a fuzzy/
    surname-only match (that belongs to identity_match's co-author-
    sharing use case, not this one -- we'd rather keep a genuinely
    distinct external author than silently drop one)."""
    if not name:
        return ''
    return _WS_RE.sub(' ', name.strip()).lower()


def _unique_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f'{base}_{n}{ext}'):
        n += 1
    return f'{base}_{n}{ext}'


def _log_path(mode):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')
    return _unique_path(os.path.join('reports', f'apply_duplicate_exclusion_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def load_pairs_csv(path):
    with open(path, encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    out = []
    for row in rows:
        out.append({
            'SurvivorPaperID': int(row['ProposedSurvivorPaperID']),
            'LoserPaperID': int(row['ProposedLoserPaperID']),
        })
    return out


def fetch_paper_state(cur, paper_id):
    cur.execute(
        'SELECT "PaperID", "TenantID", "ExcludedReason", "DuplicateOfPaperID", "RawData_Log" '
        'FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE',
        (paper_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {
        'paper_id': row[0], 'tenant_id': row[1], 'excluded_reason': row[2],
        'duplicate_of_paper_id': row[3], 'raw_data_log': row[4] or {},
    }


def current_citations(raw_data_log):
    cited_by = raw_data_log.get('cited_by')
    if isinstance(cited_by, dict) and isinstance(cited_by.get('value'), (int, float)):
        return int(cited_by['value'])
    count = raw_data_log.get('cited_by_count')
    if isinstance(count, (int, float)):
        return int(count)
    return 0


def fetch_authors(cur, paper_id):
    cur.execute(
        'SELECT "AuthorLinkID", "UserID", "AuthorOrder", "IsCorrespondingAuthor", '
        '"MappingConfidence", "MappingCriteria", "AuthorNameRaw", "Is_Verified", '
        '"AffiliationRaw", "AttributedDepartmentID", "DepartmentBasis" '
        'FROM "Authors" WHERE "PaperID" = %s',
        (paper_id,),
    )
    cols = ['author_link_id', 'user_id', 'author_order', 'is_corresponding_author',
            'mapping_confidence', 'mapping_criteria', 'author_name_raw', 'is_verified',
            'affiliation_raw', 'attributed_department_id', 'department_basis']
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def fetch_external_authors(cur, paper_id):
    cur.execute(
        'SELECT "ExtAuthorID", "FullName", "Affiliation" FROM "ExternalAuthors" WHERE "PaperID" = %s',
        (paper_id,),
    )
    return [{'ext_author_id': r[0], 'full_name': r[1], 'affiliation': r[2]} for r in cur.fetchall()]


def union_authors(cur, survivor_id, loser_authors, survivor_authors):
    """Inserts onto `survivor_id` every `loser_authors` row not already
    represented there (by UserID when linked, by normalized AuthorNameRaw
    when not). Returns the list of newly-inserted AuthorLinkIDs."""
    existing_user_ids = {a['user_id'] for a in survivor_authors if a['user_id'] is not None}
    existing_names = {normalize_name(a['author_name_raw']) for a in survivor_authors
                       if a['user_id'] is None and a['author_name_raw']}
    next_order = max([a['author_order'] or 0 for a in survivor_authors], default=0) + 1

    inserted_ids = []
    for a in loser_authors:
        if a['user_id'] is not None:
            if a['user_id'] in existing_user_ids:
                continue
        else:
            norm = normalize_name(a['author_name_raw'])
            if norm and norm in existing_names:
                continue
        cur.execute(
            'INSERT INTO "Authors" '
            '("UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor", "MappingConfidence", '
            '"MappingCriteria", "AuthorNameRaw", "Is_Verified", "AffiliationRaw", '
            '"AttributedDepartmentID", "DepartmentBasis") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING "AuthorLinkID"',
            (a['user_id'], survivor_id, next_order, a['is_corresponding_author'],
             a['mapping_confidence'], a['mapping_criteria'], a['author_name_raw'],
             a['is_verified'], a['affiliation_raw'], a['attributed_department_id'],
             a['department_basis']),
        )
        inserted_ids.append(cur.fetchone()[0])
        next_order += 1
        if a['user_id'] is not None:
            existing_user_ids.add(a['user_id'])
        else:
            norm = normalize_name(a['author_name_raw'])
            if norm:
                existing_names.add(norm)
    return inserted_ids


def union_external_authors(cur, survivor_id, loser_externals, survivor_externals):
    existing_names = {normalize_name(e['full_name']) for e in survivor_externals if e['full_name']}
    inserted_ids = []
    for e in loser_externals:
        norm = normalize_name(e['full_name'])
        if norm and norm in existing_names:
            continue
        cur.execute(
            'INSERT INTO "ExternalAuthors" ("FullName", "Affiliation", "PaperID") '
            'VALUES (%s, %s, %s) RETURNING "ExtAuthorID"',
            (e['full_name'], e['affiliation'], survivor_id),
        )
        inserted_ids.append(cur.fetchone()[0])
        if norm:
            existing_names.add(norm)
    return inserted_ids


def bump_citations_if_higher(cur, survivor_id, survivor_raw_log, new_value):
    """Writes `new_value` into "RawData_Log"->'cited_by'->'value' ONLY if
    it's higher than what's already there -- never downgrades, never
    touches any other "RawData_Log" key."""
    before = current_citations(survivor_raw_log)
    if new_value <= before:
        return before, before
    raw_log = dict(survivor_raw_log)
    cited_by = dict(raw_log.get('cited_by') or {})
    cited_by['value'] = new_value
    raw_log['cited_by'] = cited_by
    cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s::jsonb WHERE "PaperID" = %s',
                (json.dumps(raw_log, default=str), survivor_id))
    return before, new_value


def apply_exclusion_row(conn, row, do_write, log_fh, run_id):
    survivor_id, loser_id = row['SurvivorPaperID'], row['LoserPaperID']
    cur = conn.cursor()
    try:
        if survivor_id == loser_id:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='skipped', reason='survivor_equals_loser')
            conn.rollback()
            return 'skipped_survivor_equals_loser'

        survivor = fetch_paper_state(cur, survivor_id)
        loser = fetch_paper_state(cur, loser_id)
        if survivor is None or loser is None:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='skipped', reason='paper_not_found')
            conn.rollback()
            return 'skipped_not_found'

        if survivor['tenant_id'] != loser['tenant_id']:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='skipped', reason='tenant_mismatch')
            conn.rollback()
            return 'skipped_tenant_mismatch'

        if loser['excluded_reason'] == 'duplicate' and loser['duplicate_of_paper_id'] == survivor_id:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='skipped', reason='already_applied_this_pair')
            conn.rollback()
            return 'skipped_already_applied'

        if loser['excluded_reason'] is not None:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='skipped', reason='loser_already_excluded_other_reason',
                       currentExcludedReason=loser['excluded_reason'])
            conn.rollback()
            return 'skipped_loser_already_excluded'

        if survivor['excluded_reason'] is not None:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='skipped', reason='survivor_itself_excluded',
                       survivorExcludedReason=survivor['excluded_reason'])
            conn.rollback()
            return 'skipped_survivor_itself_excluded'

        survivor_authors = fetch_authors(cur, survivor_id)
        loser_authors = fetch_authors(cur, loser_id)
        survivor_externals = fetch_external_authors(cur, survivor_id)
        loser_externals = fetch_external_authors(cur, loser_id)
        loser_citations = current_citations(loser['raw_data_log'])
        survivor_citations_before = current_citations(survivor['raw_data_log'])

        if not do_write:
            new_authors = sum(
                1 for a in loser_authors
                if (a['user_id'] is not None and a['user_id'] not in
                    {x['user_id'] for x in survivor_authors if x['user_id'] is not None})
                or (a['user_id'] is None and normalize_name(a['author_name_raw']) not in
                    {normalize_name(x['author_name_raw']) for x in survivor_authors if x['user_id'] is None})
            )
            new_externals = sum(
                1 for e in loser_externals
                if normalize_name(e['full_name']) not in
                {normalize_name(x['full_name']) for x in survivor_externals}
            )
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id,
                       action='would_apply', newAuthors=new_authors, newExternalAuthors=new_externals,
                       survivorCitationsBefore=survivor_citations_before, loserCitations=loser_citations)
            conn.rollback()
            return 'would_apply'

        inserted_author_ids = union_authors(cur, survivor_id, loser_authors, survivor_authors)
        inserted_external_ids = union_external_authors(cur, survivor_id, loser_externals, survivor_externals)
        _before, after = bump_citations_if_higher(cur, survivor_id, survivor['raw_data_log'], loser_citations)

        cur.execute(
            'UPDATE "ResearchPaper" SET "ExcludedReason" = %s, "ExcludedAt" = now(), '
            '"DuplicateOfPaperID" = %s WHERE "PaperID" = %s',
            ('duplicate', survivor_id, loser_id),
        )

        cur.execute(
            'INSERT INTO "DuplicateExclusionAudit" '
            '("RunID", "SurvivorPaperID", "LoserPaperID", "InsertedAuthorLinkIds", '
            '"InsertedExternalAuthorIds", "SurvivorCitationsBefore", "LoserCitationsAtMerge", '
            '"LoserExcludedReasonBefore") VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
            (run_id, survivor_id, loser_id, inserted_author_ids, inserted_external_ids,
             survivor_citations_before, loser_citations, loser['excluded_reason']),
        )
        conn.commit()
        _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id, action='excluded',
                   insertedAuthorCount=len(inserted_author_ids),
                   insertedExternalAuthorCount=len(inserted_external_ids),
                   survivorCitationsBefore=survivor_citations_before, survivorCitationsAfter=after)
        return 'excluded'
    except Exception as e:
        conn.rollback()
        _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id, action='error', error=str(e))
        return 'error'
    finally:
        cur.close()


def apply_fix(conn, csv_path, do_write, log_fh, run_id=None):
    run_id = run_id or f'[DUPEXCL]-{uuid.uuid4().hex[:12]}'
    rows = load_pairs_csv(csv_path)
    counts = {}
    for row in rows:
        outcome = apply_exclusion_row(conn, row, do_write, log_fh, run_id)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts, run_id


def revert_exclusion_row(conn, audit_row, do_write, log_fh):
    (audit_id, survivor_id, loser_id, inserted_author_ids, inserted_external_ids,
     survivor_citations_before, loser_excluded_reason_before) = audit_row
    cur = conn.cursor()
    try:
        loser = fetch_paper_state(cur, loser_id)
        if loser is None or loser['excluded_reason'] != 'duplicate' or loser['duplicate_of_paper_id'] != survivor_id:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id, auditId=audit_id,
                       action='skipped', reason='marker_changed',
                       currentExcludedReason=loser['excluded_reason'] if loser else None)
            conn.rollback()
            return 'skipped_marker_changed'

        if not do_write:
            _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id, auditId=audit_id,
                       action='would_revert', authorsToRemove=len(inserted_author_ids),
                       externalsToRemove=len(inserted_external_ids))
            conn.rollback()
            return 'would_revert'

        removed_authors = 0
        if inserted_author_ids:
            cur.execute('DELETE FROM "Authors" WHERE "AuthorLinkID" = ANY(%s) AND "PaperID" = %s',
                        (inserted_author_ids, survivor_id))
            removed_authors = cur.rowcount

        removed_externals = 0
        if inserted_external_ids:
            cur.execute('DELETE FROM "ExternalAuthors" WHERE "ExtAuthorID" = ANY(%s) AND "PaperID" = %s',
                        (inserted_external_ids, survivor_id))
            removed_externals = cur.rowcount

        survivor = fetch_paper_state(cur, survivor_id)
        if survivor is not None and survivor_citations_before is not None:
            raw_log = dict(survivor['raw_data_log'])
            cited_by = dict(raw_log.get('cited_by') or {})
            cited_by['value'] = survivor_citations_before
            raw_log['cited_by'] = cited_by
            cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s::jsonb WHERE "PaperID" = %s',
                        (json.dumps(raw_log, default=str), survivor_id))

        cur.execute(
            'UPDATE "ResearchPaper" SET "ExcludedReason" = %s, "ExcludedAt" = NULL, '
            '"DuplicateOfPaperID" = NULL WHERE "PaperID" = %s',
            (loser_excluded_reason_before, loser_id),
        )
        cur.execute('UPDATE "DuplicateExclusionAudit" SET "RevertedAt" = now() WHERE "ExclusionAuditID" = %s',
                    (audit_id,))
        conn.commit()
        _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id, auditId=audit_id,
                   action='reverted', removedAuthors=removed_authors, removedExternals=removed_externals)
        return 'reverted'
    except Exception as e:
        conn.rollback()
        _write_log(log_fh, survivorPaperId=survivor_id, loserPaperId=loser_id, auditId=audit_id,
                   action='error', error=str(e))
        return 'error'
    finally:
        cur.close()


def revert_fix(conn, do_write, run_id, loser_paper_ids, log_fh):
    sel = conn.cursor()
    sql = (
        'SELECT "ExclusionAuditID", "SurvivorPaperID", "LoserPaperID", "InsertedAuthorLinkIds", '
        '"InsertedExternalAuthorIds", "SurvivorCitationsBefore", "LoserExcludedReasonBefore" '
        'FROM "DuplicateExclusionAudit" WHERE "RunID" = %s AND "RevertedAt" IS NULL'
    )
    params = [run_id]
    if loser_paper_ids:
        sql += ' AND "LoserPaperID" = ANY(%s)'
        params.append(loser_paper_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    counts = {}
    for audit_row in targets:
        outcome = revert_exclusion_row(conn, audit_row, do_write, log_fh)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='pairs.csv (required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', metavar='RUN_ID', default=None,
                     help='Revert a previously-applied RUN_ID instead of reading a CSV.')
    ap.add_argument('--loser-paper-id', dest='loser_paper_id', type=int, action='append', default=None,
                     help='Restrict --revert to these LoserPaperIDs (repeatable). Ignored otherwise.')
    ap.add_argument('--local', action='store_true',
                     help='Allow running against local DB_* Postgres when DATABASE_URL is empty')
    args = ap.parse_args()

    require_explicit_local(args.local)

    if not args.revert and not args.csv_file:
        print('ERROR: a CSV file is required unless --revert is given.')
        sys.exit(1)
    if args.apply and not args.confirm:
        print('ERROR: --apply requires --confirm too (destructive-operation guard).')
        sys.exit(1)
    do_write = args.apply and args.confirm

    print(f"Mode: {'REVERT' if args.revert else 'APPLY'} -- {'WRITE' if do_write else 'DRY RUN'}")

    conn = db()
    mode_name = ('revert' if args.revert else 'apply') + ('_write' if do_write else '_dryrun')
    log_path = _log_path(mode_name)
    try:
        with open(log_path, 'w', encoding='utf-8') as log_fh:
            if args.revert:
                counts = revert_fix(conn, do_write, args.revert, args.loser_paper_id, log_fh)
            else:
                counts, run_id = apply_fix(conn, args.csv_file, do_write, log_fh)
                print(f'RunID: {run_id}')
    finally:
        conn.close()

    print(f'\nLog written: {log_path}')
    print('\n=== SUMMARY ===')
    for k, v in counts.items():
        print(f'  {k}: {v}')


if __name__ == '__main__':
    main()
