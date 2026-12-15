"""Apply reports/venue_relink_2026-12-13/relink_proposals.csv's per-paper
relinks -- 2026-12-13 (venue-relink).

For each row: re-points "ResearchPaper"."JournalID" to TargetJournalID.
When TargetJournalID is the literal string 'NEW' (no existing Journals
row matched by ISSN at planning time), re-checks THAT too before
creating anything -- by exact JournalName, then by IssnL -- since two
different relink_proposals.csv rows can propose the SAME new venue, and
a PRIOR row in this same run (or an earlier run) may have already
created it. Only when neither check finds a row does it create one
(JournalName + IssnL from the CSV) and insert its Source='SCImago'
"JournalRankings" rows straight from the scimagojr<YEAR>.csv files for
every year that ISSN appears in them -- "Issn" stays NULL on every
inserted row, same as import_scimago_rankings.py, because production's
"unique_rank_issn" allows only one row per Issn value in the whole
table and a journal's own multiple RankingYear rows would all match the
same ISSN -- matched via the NORMALIZED form of TargetIssnL (see
resolve_target_journal()'s 2026-12-15 fix note), with the DOI's own
Crossref ISSN list as a fallback whenever TargetIssnL (normalized) finds
no SJR years at all -- including when TargetIssnL is blank outright
(common for conference papers). Only when NEITHER TargetIssnL nor any of
the DOI's Crossref ISSNs match an SJR row is the new row created with no
rankings; it stays unranked until a human supplies one.

The NEW-journal creation and the paper's own repoint happen in ONE
transaction per CSV row, so a crash can never leave a paper pointed at
a Journals row that doesn't exist, or a freshly-created row with its
SCImago rankings only half-inserted.

2026-12-13 fix: the exact-JournalName match above is NEVER trusted blind
-- it previously reused ANY row with that exact name, including a real,
unrelated journal that just happens to share a name with a book/chapter
(production: PaperID 7981, a CRC book chapter, was linked to the
Elsevier journal "Internet of Things" (Q1); PaperID 4842, a Springer
book, was linked to the journal "Computational Social Networks"). A
name match is now refused -- a distinct row is created instead (its name
disambiguated with the Crossref publisher, e.g. "Internet of Things
(CRC Press)") -- whenever either holds:
  - the proposal has no ISSN of its own AND the matched row already has
    one (ISSN_Print/ISSN_Online/IssnL) or at least one SCImago ranking;
  - the DOI's publisher-minting convention (venue_classifiers) or,
    failing that, Crossref's own 'type' for the DOI says this is a book
    or book chapter -- never the same venue as a journal of the same
    name, regardless of ISSN.
See name_match_is_unsafe().

A NEW Journals row is NEVER deleted on --revert (see migrations/
20261213_paper_relink_audit.sql's own docstring for why: it can be
shared by more than one relink_proposals.csv row). --revert only
restores "ResearchPaper"."JournalID" back to OldJournalID, scoped to
rows whose CURRENT JournalID still equals what THIS run set (same
marker-scoping convention as apply_journal_rename_in_place.py's
--revert).

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together.
  - One transaction PER ROW: a failure on one paper never aborts the
    rest of the batch.
  - Every row's outcome is appended to a JSONL log under reports/,
    whether or not --apply was passed.
  - --local / require_explicit_local(): refuses to run against an empty
    DATABASE_URL unless --local is passed -- same convention as
    apply_journal_rename_in_place.py/apply_journal_merge.py.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_paper_relink.py reports/venue_relink_2026-12-13/relink_proposals.csv
    python apply_paper_relink.py reports/venue_relink_2026-12-13/relink_proposals.csv --apply --confirm
    python apply_paper_relink.py --revert RUN_ID --apply --confirm
    python apply_paper_relink.py --revert RUN_ID --apply --confirm --paper-id 7421
"""
import argparse
import csv
import json
import os
import sys
import uuid
from datetime import datetime, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402
from classification.scimago_import import extract_journal_issns, normalize_issn  # noqa: E402
from import_scimago_rankings import discover_sjr_files, load_sjr_rows  # noqa: E402
from venue_classifiers import BOOK, BOOK_CHAPTER, classify_from_doi  # noqa: E402

setup_utf8_stdout()

# Crossref 'type' values that mean "this DOI is a book or part of one" --
# never the same venue as a journal of the same name, however the names
# happen to line up. Used only to disambiguate a NEW-target name match
# against an existing "Journals" row -- see name_match_is_unsafe().
BOOK_CROSSREF_TYPES = {
    'book', 'book-chapter', 'book-part', 'book-section', 'edited-book',
    'monograph', 'reference-book', 'reference-entry',
}

CROSSREF_REQUEST_TIMEOUT = 15


def crossref_user_agent():
    """Polite User-Agent with a mailto token, read from the environment at
    call time -- never a hardcoded email, same convention as every other
    Crossref-calling script in this repo (e.g. audit_doi_identity_network.py's
    own crossref_user_agent() -- kept as a local copy here rather than an
    import, so this lightweight apply script doesn't pull in that module's
    much heavier dependency chain (analytics/doi_pipeline/scrapers.orcid,
    and a .env load at import time) just for two small helpers."""
    contact_email = os.environ.get('LITRIX_CONTACT_EMAIL')
    if contact_email:
        return f'Litrix-ApplyPaperRelink/1.0 (mailto:{contact_email})'
    return 'Litrix-ApplyPaperRelink/1.0'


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
    return _unique_path(os.path.join('reports', f'apply_paper_relink_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def load_relink_csv(path):
    with open(path, encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        row['PaperID'] = int(row['PaperID'])
        row['CurrentJournalID'] = int(row['CurrentJournalID']) if row['CurrentJournalID'] else None
    return rows


def build_sjr_years_for_issn(sjr_files, issn):
    """{year: quartile} for every scimagojr<YEAR>.csv row matching `issn`
    -- a year where the matching SJR rows disagree on quartile is
    dropped (never guessed), same conflict-handling rule as
    import_scimago_rankings.py's build_candidates()."""
    if not issn:
        return {}
    by_year = {}
    for year, path in sjr_files.items():
        quartiles = set()
        for issns, quartile, _sjr, _category, _title in load_sjr_rows(path):
            if issn in issns and quartile is not None:
                quartiles.add(quartile)
        if len(quartiles) == 1:
            by_year[year] = next(iter(quartiles))
    return by_year


def fetch_crossref_metadata(doi):
    """(type, publisher, issns) from Crossref for `doi` -- (None, None, [])
    if `doi` is blank or the lookup fails. `type`/`publisher` decide
    whether a NEW-target name match against an existing "Journals" row is
    actually a book/book-chapter (see name_match_is_unsafe()) and, when it
    is, build a distinct name for the replacement row. `issns` (2026-12-15)
    is the DOI's own Crossref ISSN list -- resolve_target_journal()'s
    fallback when the proposal's own TargetIssnL has no SJR rankings (see
    that function's docstring); reusing this ONE call/response for both
    purposes, instead of a second Crossref request, is why this function
    returns three values instead of splitting into two helpers."""
    if not doi:
        return None, None, []
    try:
        resp = requests.get(
            f'https://api.crossref.org/works/{doi}',
            headers={'User-Agent': crossref_user_agent()},
            timeout=CROSSREF_REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None, None, []
        item = (resp.json() or {}).get('message') or {}
    except Exception:
        return None, None, []
    return item.get('type'), item.get('publisher'), item.get('ISSN') or []


def name_match_is_unsafe(cur, journal_id, target_issn_l, doi, crossref_metadata_fn):
    """True when the "Journals" row found by exact JournalName match must
    NOT be reused for a NEW relink target -- see this module's 2026-12-13
    fix note. Also returns the Crossref 'publisher' for `doi` when a
    Crossref lookup actually happened, so the caller can use it to name
    the distinct replacement row -- (unsafe: bool, publisher: str | None).
    `crossref_metadata_fn` now returns a 3-tuple (type, publisher, issns)
    -- see fetch_crossref_metadata()'s own docstring (2026-12-15); the
    issns are unused here, read only by resolve_target_journal()'s own
    caller of the same memoized function."""
    cur.execute(
        'SELECT "ISSN_Print", "ISSN_Online", "IssnL" FROM "Journals" WHERE "JournalID" = %s',
        (journal_id,),
    )
    issn_print, issn_online, issn_l = cur.fetchone()
    has_own_issn = bool(issn_print or issn_online or issn_l)

    issn_unsafe = False
    if not target_issn_l:
        if has_own_issn:
            issn_unsafe = True
        else:
            cur.execute('SELECT 1 FROM "JournalRankings" WHERE "JournalID" = %s LIMIT 1', (journal_id,))
            issn_unsafe = cur.fetchone() is not None

    if classify_from_doi(doi) in (BOOK, BOOK_CHAPTER):
        return True, None

    crossref_type, publisher, _issns = crossref_metadata_fn(doi)
    if crossref_type in BOOK_CROSSREF_TYPES:
        return True, publisher

    return issn_unsafe, publisher


def resolve_target_journal(cur, target_name, target_issn_l, sjr_files, doi, crossref_metadata_fn):
    """(JournalID, created) for a 'NEW' relink_proposals.csv row -- finds
    an existing row by exact JournalName, then by IssnL, before creating
    anything (idempotent across multiple CSV rows proposing the same new
    venue, and across re-runs).

    2026-12-13: an exact JournalName match is reused ONLY when
    name_match_is_unsafe() says it's safe -- otherwise a distinct row is
    created instead, named with the Crossref publisher appended (falling
    back to "(Unknown Publisher)", kept stable across re-runs/multiple
    chapters of the same book, rather than something re-run-unstable like
    the DOI) so it never collides with journals_name_unique.

    2026-12-15 fix (production: journals 1683, 7, 2546, 1832 all created
    with an IssnL but zero "JournalRankings" rows): build_sjr_years_for_issn()
    matches against load_sjr_rows()'s NORMALIZED (no hyphen, uppercase X)
    ISSNs, but `target_issn_l` arrives straight from relink_proposals.csv
    in whatever hyphenated form the planner wrote (e.g. OpenAlex's own
    "2088-8708") -- normalize it first (classification.scimago_import.
    normalize_issn()) before the SJR lookup. "Journals"."IssnL" itself is
    still stored exactly as given (the ISSN-match query above, and every
    downstream reader of IssnL, is untouched).

    Second gap, same production evidence (JournalID 2546's own IssnL,
    1351-0622, simply isn't one of the ISSNs the SJR files list for that
    series -- 1472-0205 / 1472-0213): if the normalized IssnL finds no SJR
    years at all, fall back to the DOI's own Crossref ISSN list (the first
    one, in Crossref's own order, that DOES have SJR years wins). Reuses
    `crossref_metadata_fn` -- memoized here so a DOI already fetched for
    the name-collision check above (name_match_is_unsafe()) is never
    fetched from Crossref a second time for this fallback."""
    create_name = target_name
    crossref_cache = {}

    def memoized_crossref_fn(d):
        if d not in crossref_cache:
            crossref_cache[d] = crossref_metadata_fn(d)
        return crossref_cache[d]

    cur.execute('SELECT "JournalID" FROM "Journals" WHERE "JournalName" = %s', (target_name,))
    name_match = cur.fetchone()
    if name_match:
        unsafe, publisher = name_match_is_unsafe(cur, name_match[0], target_issn_l, doi, memoized_crossref_fn)
        if not unsafe:
            return name_match[0], False
        create_name = f'{target_name} ({publisher})' if publisher else f'{target_name} (Unknown Publisher)'
        cur.execute('SELECT "JournalID" FROM "Journals" WHERE "JournalName" = %s', (create_name,))
        distinct_match = cur.fetchone()
        if distinct_match:
            return distinct_match[0], False

    if target_issn_l:
        cur.execute('SELECT "JournalID" FROM "Journals" WHERE "IssnL" = %s', (target_issn_l,))
        issn_match = cur.fetchone()
        if issn_match and not (name_match and issn_match[0] == name_match[0]):
            return issn_match[0], False

    cur.execute('INSERT INTO "Journals" ("JournalName", "IssnL") VALUES (%s, %s) RETURNING "JournalID"',
                (create_name, target_issn_l))
    jid = cur.fetchone()[0]

    sjr_years = build_sjr_years_for_issn(sjr_files, normalize_issn(target_issn_l))
    if not sjr_years:
        _type, _publisher, crossref_issns = memoized_crossref_fn(doi)
        for issn in crossref_issns:
            sjr_years = build_sjr_years_for_issn(sjr_files, normalize_issn(issn))
            if sjr_years:
                break

    for year, quartile in sorted(sjr_years.items()):
        cur.execute(
            'INSERT INTO "JournalRankings" ("JournalID", "RankingYear", "Source", "Quartile", "Issn") '
            'VALUES (%s, %s, %s, %s, NULL)',
            (jid, year, 'SCImago', quartile),
        )
    return jid, True


def fetch_paper_state(cur, paper_id):
    """(found, JournalID) -- `found` distinguishes "no such paper" from
    "paper exists but JournalID is NULL" (both would otherwise collapse
    to None)."""
    cur.execute('SELECT "JournalID" FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE', (paper_id,))
    row = cur.fetchone()
    return (False, None) if row is None else (True, row[0])


def apply_relink_row(conn, row, do_write, log_fh, run_id, sjr_files, crossref_metadata_fn):
    paper_id = row['PaperID']
    cur = conn.cursor()
    try:
        found, current_journal_id = fetch_paper_state(cur, paper_id)
        if not found:
            _write_log(log_fh, paperId=paper_id, action='skipped', reason='paper_not_found')
            conn.rollback()
            return 'skipped_not_found'

        if row['TargetJournalID'] == 'NEW':
            target_name = (row.get('TargetJournalName') or '').strip()
            target_issn_l = (row.get('TargetIssnL') or '').strip() or None
            if not target_name:
                _write_log(log_fh, paperId=paper_id, action='skipped', reason='no_target_name_for_new')
                conn.rollback()
                return 'skipped_no_target_name'
        else:
            target_journal_id = int(row['TargetJournalID'])
            cur.execute('SELECT 1 FROM "Journals" WHERE "JournalID" = %s', (target_journal_id,))
            if cur.fetchone() is None:
                _write_log(log_fh, paperId=paper_id, action='skipped', reason='target_journal_not_found',
                           targetJournalId=target_journal_id)
                conn.rollback()
                return 'skipped_target_not_found'

        if current_journal_id is not None and row['TargetJournalID'] != 'NEW' and \
                current_journal_id == int(row['TargetJournalID']):
            _write_log(log_fh, paperId=paper_id, action='skipped', reason='already_at_target')
            conn.rollback()
            return 'skipped_already_at_target'

        if not do_write:
            _write_log(log_fh, paperId=paper_id, action='would_relink',
                       currentJournalId=current_journal_id, target=row['TargetJournalID'])
            conn.rollback()
            return 'would_relink'

        created_new = False
        if row['TargetJournalID'] == 'NEW':
            new_journal_id, created_new = resolve_target_journal(
                cur, target_name, target_issn_l, sjr_files, row.get('DOI'), crossref_metadata_fn)
        else:
            new_journal_id = int(row['TargetJournalID'])

        cur.execute('UPDATE "ResearchPaper" SET "JournalID" = %s WHERE "PaperID" = %s',
                    (new_journal_id, paper_id))
        cur.execute(
            'INSERT INTO "PaperRelinkAudit" '
            '("RunID", "PaperID", "OldJournalID", "NewJournalID", "CreatedNewJournal") '
            'VALUES (%s, %s, %s, %s, %s)',
            (run_id, paper_id, current_journal_id, new_journal_id, created_new),
        )
        conn.commit()
        _write_log(log_fh, paperId=paper_id, action='relinked', oldJournalId=current_journal_id,
                   newJournalId=new_journal_id, createdNewJournal=created_new)
        return 'relinked'
    except Exception as e:
        conn.rollback()
        _write_log(log_fh, paperId=paper_id, action='error', error=str(e))
        return 'error'
    finally:
        cur.close()


def apply_fix(conn, csv_path, do_write, log_fh, run_id=None, sjr_files=None, crossref_metadata_fn=None):
    run_id = run_id or f'[PAPERRELINK]-{uuid.uuid4().hex[:12]}'
    sjr_files = discover_sjr_files() if sjr_files is None else sjr_files
    crossref_metadata_fn = crossref_metadata_fn or fetch_crossref_metadata
    rows = load_relink_csv(csv_path)
    counts = {}
    for row in rows:
        outcome = apply_relink_row(conn, row, do_write, log_fh, run_id, sjr_files, crossref_metadata_fn)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts, run_id


def revert_relink_row(conn, audit_row, do_write, log_fh):
    audit_id, paper_id, old_journal_id, new_journal_id = audit_row
    cur = conn.cursor()
    try:
        cur.execute('SELECT "JournalID" FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE', (paper_id,))
        r = cur.fetchone()
        if r is None:
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                       reason='paper_not_found')
            conn.rollback()
            return 'skipped_not_found'

        if r[0] != new_journal_id:
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                       reason='journal_changed_since_apply', currentJournalId=r[0])
            conn.rollback()
            return 'skipped_marker_changed'

        if not do_write:
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='would_revert',
                       restoredJournalId=old_journal_id)
            conn.rollback()
            return 'would_revert'

        cur.execute('UPDATE "ResearchPaper" SET "JournalID" = %s WHERE "PaperID" = %s',
                    (old_journal_id, paper_id))
        cur.execute('UPDATE "PaperRelinkAudit" SET "RevertedAt" = now() WHERE "RelinkAuditID" = %s',
                    (audit_id,))
        conn.commit()
        _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='reverted',
                   restoredJournalId=old_journal_id)
        return 'reverted'
    except Exception as e:
        conn.rollback()
        _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='error', error=str(e))
        return 'error'
    finally:
        cur.close()


def revert_fix(conn, do_write, run_id, paper_ids, log_fh):
    sel = conn.cursor()
    sql = (
        'SELECT "RelinkAuditID", "PaperID", "OldJournalID", "NewJournalID" '
        'FROM "PaperRelinkAudit" WHERE "RunID" = %s AND "RevertedAt" IS NULL'
    )
    params = [run_id]
    if paper_ids:
        sql += ' AND "PaperID" = ANY(%s)'
        params.append(paper_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    counts = {}
    for audit_row in targets:
        outcome = revert_relink_row(conn, audit_row, do_write, log_fh)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='relink_proposals.csv (required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', metavar='RUN_ID', default=None,
                     help='Revert a previously-applied RUN_ID instead of reading a CSV.')
    ap.add_argument('--paper-id', dest='paper_id', type=int, action='append', default=None,
                     help='Restrict --revert to these PaperIDs (repeatable). Ignored otherwise.')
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
                counts = revert_fix(conn, do_write, args.revert, args.paper_id, log_fh)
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
