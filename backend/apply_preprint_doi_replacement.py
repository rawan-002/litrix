"""Apply the Crossref DOI-replacement proposals for published papers that
were scraped carrying a preprint-server DOI (2026-12-09/10 re-audit
review follow-up).

Reads reports/preprint_doi_replacement_proposals_2026-12-09.csv --
generate_preprint_doi_replacement_proposals.py's output -- and, for every
row that actually has a ProposedDOI (NO_CONFIDENT_MATCH rows, e.g. 5776,
6099, are always skipped), replaces "ResearchPaper"."DOI" with the
proposed one. The CSV is a point-in-time snapshot from a Crossref title
search; nothing in it is trusted blindly at apply time:

  1. The paper's CURRENT "DOI" (normalized) must still equal the CSV's
     CurrentDOI -- something else may have changed it since the CSV was
     generated (same guard apply_wrong_doi_fix.py uses).
  2. The proposed DOI is RE-FETCHED from Crossref right now (never the
     CSV's cached title/year/authors) and doi_identity_match() --
     the one shared title/year/author-overlap rule (doi_pipeline.
     identity_match) -- must pass again against this fresh record.
  3. The proposed DOI must NOT itself be on a preprint-server prefix
     (preprint_filter.is_preprint_doi()/is_review_only_preprint_doi()) --
     refuses rather than ever replacing one preprint DOI with another.
  4. The proposed DOI must not already belong to a DIFFERENT PaperID
     (case-insensitive -- mirrors the DB's own uq_paper_doi_normalized
     unique index, migrations/20260804_data_quality_check_constraints.sql).

"AffiliationVerified" is deliberately left untouched -- this is a DOI
correction, not a re-verification decision. "DoiResolvedBy" is set to
'crossref-preprint-replacement' (DoiResolvedAt = now()) so this
provenance is visible on the row going forward.

Venue strings (CSV's CurrentScrapedVenue/ProposedVenue, and Crossref's
own container-title) are HTML-unescaped before being logged -- Crossref
titles/container-titles routinely carry entities (e.g. "Computers &amp;
Security") that must not leak into the JSONL log unescaped.

Safety:
  - Dry-run by default. Writes ONLY with --apply AND --confirm together
    (CLAUDE.md's "destructive scripts require --confirm" rule).
  - One transaction PER ROW: a failure on one PaperID never aborts the
    rest of the batch; the WrongDoiAudit insert + the ResearchPaper
    update share the same transaction, so they can never go out of sync.
  - Every row's outcome (replaced / would_replace / skipped + reason /
    error) is appended to a JSONL log under reports/, whether or not
    --apply was passed.
  - Reuses "WrongDoiAudit" (migrations/20261208_wrong_doi_audit.sql) --
    same table apply_wrong_doi_fix.py uses, with its own free-text
    Verdict = 'PREPRINT_DOI_REPLACED' (no allowlist on that column, same
    reasoning as apply_non_paper_exclusion_fix.py's ExcludedReason).
    "WrongDoi" holds the OLD preprint DOI, so --revert restores it
    exactly. --revert here is SCOPED to Verdict = 'PREPRINT_DOI_REPLACED'
    only -- it must never touch apply_wrong_doi_fix.py's own BOTH/
    MANUAL_WRONG_DOI rows in the same table.

--revert restores "DOI" to the stored WrongDoi value and clears
DoiResolvedBy/DoiResolvedAt back to NULL (their value before this
replacement, for every paper in scope -- none of these 5 papers had a
resolver-assigned DOI; they were scraped directly with the preprint DOI
via openalex_enrich()). Skipped (never touched) when the paper's CURRENT
"DoiResolvedBy" is no longer exactly DOI_RESOLVED_BY ('crossref-preprint-
replacement') -- unlike apply_wrong_doi_fix.py (whose apply sets "DOI" =
NULL, so a non-NULL DOI alone proves a reassignment happened since),
this fix's apply sets a REAL DOI, so a changed DOI value can't be told
apart from our own fix without this marker; anything that reassigns a
new DOI (e.g. affiliation_verifier.py's resolver) overwrites
"DoiResolvedBy" with ITS OWN provenance value, never leaves ours in
place. "AffiliationVerified"/"VerificationSource" are logged on the
audit row for visibility only -- apply never changes them, so revert
never needs to restore them either.

Usage (run from backend/, DATABASE_URL set to the target DB):
    python apply_preprint_doi_replacement.py reports/preprint_doi_replacement_proposals_2026-12-09.csv
    python apply_preprint_doi_replacement.py reports/preprint_doi_replacement_proposals_2026-12-09.csv --apply --confirm
    python apply_preprint_doi_replacement.py --revert --apply --confirm
    python apply_preprint_doi_replacement.py --revert --apply --confirm --paper-id 4742 --paper-id 5488
"""
import argparse
import csv
import html
import os
import json
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from litrix_db import db, require_explicit_local, setup_utf8_stdout  # noqa: E402
from analytics.display_name import decode_linked_user_display_names  # noqa: E402
from doi_pipeline.identity_match import doi_identity_match  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from preprint_filter import is_preprint_doi, is_review_only_preprint_doi  # noqa: E402
from audit_doi_identity_network import fetch_crossref_fallback  # noqa: E402

setup_utf8_stdout()

VERDICT = 'PREPRINT_DOI_REPLACED'
DOI_RESOLVED_BY = 'crossref-preprint-replacement'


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
    return _unique_path(os.path.join('reports', f'apply_preprint_doi_replacement_{mode}_{ts}.jsonl'))


def _write_log(fh, **fields):
    fh.write(json.dumps(fields, ensure_ascii=False, default=str) + '\n')
    fh.flush()


def _unescape(text):
    return html.unescape(text) if text else text


def fetch_paper_identity(cur, paper_id):
    """Title/PubYear/authors_raw for ONE paper, locked FOR UPDATE -- the
    same authors_raw shape (raw Authors strings + linked Users display
    names) the shared doi_identity_match() rule expects elsewhere in this
    pipeline (audit_doi_identity_network.py, generate_preprint_doi_
    replacement_proposals.py)."""
    cur.execute(
        'SELECT "Title", "PubYear", "DOI", "AffiliationVerified", "VerificationSource" '
        'FROM "ResearchPaper" WHERE "PaperID" = %s FOR UPDATE',
        (paper_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    title, pub_year, current_doi, affiliation_verified, verification_source = row

    cur.execute(
        'SELECT string_agg(DISTINCT "AuthorNameRaw", \' | \') FROM "Authors" '
        'WHERE "PaperID" = %s AND "AuthorNameRaw" IS NOT NULL AND "AuthorNameRaw" <> \'\'',
        (paper_id,),
    )
    authors_raw_text = cur.fetchone()[0] or ''

    cur.execute(
        'SELECT string_agg(DISTINCT COALESCE(u."ScholarDisplayName", \'\') || chr(31) || '
        'COALESCE(u."FirstName", \'\') || chr(31) || COALESCE(u."LastName", \'\'), chr(30)) '
        'FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID" WHERE a."PaperID" = %s',
        (paper_id,),
    )
    linked_names = decode_linked_user_display_names(cur.fetchone()[0])
    authors_raw = authors_raw_text + ' | ' + ' | '.join(linked_names)

    return {
        'Title': title, 'PubYear': pub_year, 'DOI': current_doi,
        'AffiliationVerified': affiliation_verified,
        'VerificationSource': verification_source,
        'authors_raw': authors_raw,
    }


def apply_fix(conn, csv_path, do_write, log_fh):
    counts = {
        'considered': 0, 'replaced': 0, 'would_replace': 0,
        'skipped_no_confident_match': 0, 'skipped_not_found': 0,
        'skipped_doi_changed_since_proposal': 0, 'skipped_proposed_doi_is_preprint': 0,
        'skipped_identity_recheck_failed': 0, 'skipped_proposed_doi_already_owned': 0,
        'errors': 0,
    }
    with open(csv_path, encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            proposed_doi_raw = (row.get('ProposedDOI') or '').strip()
            if not proposed_doi_raw:
                counts['skipped_no_confident_match'] += 1
                continue
            counts['considered'] += 1
            paper_id = int(row['PaperID'])
            csv_current_doi = normalize_doi(row.get('CurrentDOI'))
            proposed_doi_normalized = normalize_doi(proposed_doi_raw)

            cur = conn.cursor()
            try:
                identity = fetch_paper_identity(cur, paper_id)
                if identity is None:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='paper_not_found')
                    counts['skipped_not_found'] += 1
                    conn.rollback()
                    continue

                if normalize_doi(identity['DOI']) != csv_current_doi:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='doi_changed_since_proposal',
                               csvDoi=row.get('CurrentDOI'), currentDoi=identity['DOI'])
                    counts['skipped_doi_changed_since_proposal'] += 1
                    conn.rollback()
                    continue

                if (is_preprint_doi(proposed_doi_normalized)
                        or is_review_only_preprint_doi(proposed_doi_normalized)):
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='proposed_doi_is_preprint', proposedDoi=proposed_doi_raw)
                    counts['skipped_proposed_doi_is_preprint'] += 1
                    conn.rollback()
                    continue

                cur.execute(
                    'SELECT "PaperID" FROM "ResearchPaper" '
                    'WHERE LOWER(TRIM("DOI")) = %s AND "PaperID" <> %s',
                    (proposed_doi_normalized, paper_id),
                )
                owner = cur.fetchone()
                if owner:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='proposed_doi_already_owned',
                               proposedDoi=proposed_doi_raw, ownedByPaperId=owner[0])
                    counts['skipped_proposed_doi_already_owned'] += 1
                    conn.rollback()
                    continue

                crossref_result = fetch_crossref_fallback(proposed_doi_raw)
                cand_year, cand_title, cand_names = (
                    crossref_result if crossref_result is not None else (None, None, []))
                identity_ok = crossref_result is not None and doi_identity_match(
                    identity['Title'], identity['PubYear'], identity['authors_raw'],
                    cand_title, cand_year, cand_names)
                if not identity_ok:
                    _write_log(log_fh, paperId=paper_id, action='skipped',
                               reason='identity_recheck_failed', proposedDoi=proposed_doi_raw,
                               crossrefTitle=_unescape(cand_title), crossrefYear=cand_year)
                    counts['skipped_identity_recheck_failed'] += 1
                    conn.rollback()
                    continue

                old_doi = identity['DOI']
                if not do_write:
                    _write_log(log_fh, paperId=paper_id, action='would_replace',
                               oldDoi=old_doi, proposedDoi=proposed_doi_raw,
                               currentScrapedVenue=_unescape(row.get('CurrentScrapedVenue')),
                               proposedVenue=_unescape(row.get('ProposedVenue')))
                    counts['would_replace'] += 1
                    conn.rollback()
                    continue

                cur.execute(
                    'INSERT INTO "WrongDoiAudit" '
                    '("PaperID", "WrongDoi", "Verdict", "AuditRunFile", '
                    ' "PreviousAffiliationVerified", "PreviousVerificationSource") '
                    'VALUES (%s, %s, %s, %s, %s, %s)',
                    (paper_id, old_doi, VERDICT, csv_path,
                     identity['AffiliationVerified'], identity['VerificationSource']),
                )
                cur.execute(
                    'UPDATE "ResearchPaper" SET "DOI" = %s, '
                    '"DoiResolvedBy" = %s, "DoiResolvedAt" = NOW() '
                    'WHERE "PaperID" = %s',
                    (proposed_doi_raw, DOI_RESOLVED_BY, paper_id),
                )
                conn.commit()
                _write_log(log_fh, paperId=paper_id, action='replaced',
                           oldDoi=old_doi, newDoi=proposed_doi_raw,
                           currentScrapedVenue=_unescape(row.get('CurrentScrapedVenue')),
                           proposedVenue=_unescape(row.get('ProposedVenue')))
                counts['replaced'] += 1
            except Exception as e:
                conn.rollback()
                _write_log(log_fh, paperId=paper_id, action='error', error=str(e))
                counts['errors'] += 1
            finally:
                cur.close()
    return counts


def revert_fix(conn, do_write, paper_ids, log_fh):
    """SCOPED to Verdict = 'PREPRINT_DOI_REPLACED' only -- never touches
    apply_wrong_doi_fix.py's own rows in the same WrongDoiAudit table."""
    counts = {'considered': 0, 'reverted': 0, 'would_revert': 0,
              'skipped_doi_reassigned': 0, 'skipped_not_found': 0, 'errors': 0}
    sel = conn.cursor()
    sql = ('SELECT "WrongDoiAuditID", "PaperID", "WrongDoi" FROM "WrongDoiAudit" '
           'WHERE "RevertedAt" IS NULL AND "Verdict" = %s')
    params = [VERDICT]
    if paper_ids:
        sql += ' AND "PaperID" = ANY(%s)'
        params.append(paper_ids)
    sel.execute(sql, params)
    targets = sel.fetchall()
    sel.close()

    for audit_id, paper_id, old_preprint_doi in targets:
        counts['considered'] += 1
        cur = conn.cursor()
        try:
            cur.execute(
                'SELECT "DOI", "DoiResolvedBy" FROM "ResearchPaper" '
                'WHERE "PaperID" = %s FOR UPDATE',
                (paper_id,))
            r = cur.fetchone()
            if r is None:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                           reason='paper_not_found')
                counts['skipped_not_found'] += 1
                conn.rollback()
                continue

            # The paper's "DoiResolvedBy" must still be exactly what THIS
            # fix set it to -- if something else has since reassigned a
            # new DOI (e.g. affiliation_verifier.py's resolver), it will
            # have overwritten "DoiResolvedBy" with its OWN provenance
            # value (never DOI_RESOLVED_BY), which is the only reliable
            # signal available here: unlike apply_wrong_doi_fix.py (whose
            # apply sets "DOI" = NULL, so "non-NULL" alone means
            # "reassigned since"), this fix's apply sets a REAL DOI, so a
            # changed value alone can't be told apart from our own fix
            # without this marker.
            if r[1] != DOI_RESOLVED_BY:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='skipped',
                           reason='doi_reassigned_since_fix', currentDoi=r[0],
                           currentDoiResolvedBy=r[1])
                counts['skipped_doi_reassigned'] += 1
                conn.rollback()
                continue

            if not do_write:
                _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='would_revert',
                           restoredDoi=old_preprint_doi, currentDoi=r[0])
                counts['would_revert'] += 1
                conn.rollback()
                continue

            cur.execute(
                'UPDATE "ResearchPaper" SET "DOI" = %s, "DoiResolvedBy" = NULL, '
                '"DoiResolvedAt" = NULL WHERE "PaperID" = %s',
                (old_preprint_doi, paper_id),
            )
            cur.execute(
                'UPDATE "WrongDoiAudit" SET "RevertedAt" = now() WHERE "WrongDoiAuditID" = %s',
                (audit_id,),
            )
            conn.commit()
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='reverted',
                       restoredDoi=old_preprint_doi)
            counts['reverted'] += 1
        except Exception as e:
            conn.rollback()
            _write_log(log_fh, paperId=paper_id, auditId=audit_id, action='error', error=str(e))
            counts['errors'] += 1
        finally:
            cur.close()
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('csv_file', nargs='?', default=None,
                     help='preprint_doi_replacement_proposals_2026-12-09.csv '
                          '(required unless --revert)')
    ap.add_argument('--apply', action='store_true',
                     help='Write changes (requires --confirm too). Default: dry run.')
    ap.add_argument('--confirm', action='store_true',
                     help='Required alongside --apply for any write.')
    ap.add_argument('--revert', action='store_true',
                     help='Revert previously-applied PREPRINT_DOI_REPLACED rows instead of '
                          'reading a CSV.')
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
                counts = revert_fix(conn, do_write, args.paper_id, log_fh)
            else:
                counts = apply_fix(conn, args.csv_file, do_write, log_fh)
    finally:
        conn.close()

    print(f'\nLog written: {log_path}')
    print('\n=== SUMMARY ===')
    for k, v in counts.items():
        print(f'  {k}: {v}')


if __name__ == '__main__':
    main()
