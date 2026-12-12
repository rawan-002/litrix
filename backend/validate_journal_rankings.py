"""Read-only validation of JournalRankings rows against Scimago SJR data,
by ISSN. NO writes anywhere -- this never relinks, renames, or touches
JournalRankings/Journals/ResearchPaper in any way. Produces
rankings_validation.csv; nothing here applies anything.

Why this exists (2026-12-12): the venue audit v2 flagged 165 "suspect"
JournalRankings rows (reports/paper_venue_audit_2026-12-11_v2/
rankings_suspect.csv) where the ranking's own ISSN disagrees with the
Journal's own ISSN or with what the majority of that Journal's papers
independently resolve to via Crossref/OpenAlex. Before building anything
that RELINKS a paper based on quartile (quartile_changes.csv's
ProposedTarget), we need to know whether the target's own ranking is
even trustworthy. Two confirmed live examples of a bad ranking:
"IOP Conference Series: Materials Science and Engineering" (ISSN-L
1757-8981) carries Q1 in JournalRankings -- it is a conference-
proceedings series, never actually Q1, and discontinued in Scopus; 4
papers (3878, 3893, 4090, 4457) would wrongly jump to Q1 purely because
of that bad ranking. 5636's "arXiv" row with a Q1 ranking is the same
class of error (a preprint server/non-journal carrying a journal-grade
quartile).

Rows validated (2026-12-12 v2): EVERY row in "JournalRankings", fetched
fresh from the DB -- not just the 165 in rankings_suspect.csv plus the
quartile_changes.csv targets (v1's scope, ~203 rows). rankings_suspect.csv
is still read, only to enrich matching RankingIDs with
MajorityResolvedIssn (what the majority of that Journal's own papers
independently resolved to via Crossref/OpenAlex -- computed by
audit_paper_venue_links.py's network pass, not recomputed here); every
other row only has the 2 DB-native candidates (RankingIssn, JournalOwnIssn).

ISSN matching (2026-12-12 v2 -- CHANGED from v1): v1 picked ONE "winning"
ISSN by priority and based the verdict on that ISSN alone, which produced
false NOT_IN_SJR verdicts for rows where the ranking's own ISSN was stale
but the Journal's own ISSN (JournalOwnIssn) matched SJR fine (e.g.
"Arabian Journal for Science and Engineering" Q1). Now EVERY candidate
ISSN (RankingIssn, JournalOwnIssn, MajorityResolvedIssn when available)
is checked independently: if ANY of them has an SJR quartile equal to
ours, the verdict is MATCH and MatchedOnField says which one. Only if at
least one candidate resolved in SJR but NONE equal ours is it MISMATCH.
NOT_IN_SJR means every candidate ISSN was looked up and found nothing;
NO_ISSN means there was no usable ISSN on any candidate field at all.
All three candidate ISSNs' own SJR quartiles are still reported as
separate columns so a reviewer can see disagreement between them even
when it doesn't change the verdict.

SJR source data: reuses classification/scimago_import.py's own
normalize_issn()/parse_sjr()/delimiter-and-column detection verbatim, so
this can never silently drift from how that importer itself reads the
same files. Every "scimagojr<YEAR>.csv" file found at the repo root is
indexed; which years exist vs. which RankingYears in the input have no
matching file is printed at the end -- as of 2026-12-12 only
scimagojr2025.csv exists, so every row is actually compared against 2025
SJR data regardless of its own stated RankingYear (see SjrYearUsed in
the output; a RankingYear far from 2025, e.g. 2013/2017/2018/2020,
almost always means Source='Scopus' -- see below -- a cross-system
comparison, not necessarily an error).

How rankings actually get into JournalRankings (traced via grep, not
guessed): THREE independent writers, with inconsistent Source casing --
  - classification/scimago_import.py: Source='SCImago' (capital S-C-I),
    matches by ISSN only, --year passed explicitly on the command line
    (used for the 2025 import).
  - analytics/management/commands/enrich_quartiles.py (Django mgmt
    command): Source='scimago' (lowercase), looks up via
    analytics/lookups/core.py's journal_by_issn()/journal_by_name(),
    which read analytics/lookups/scimago_cache.csv -- a byte-for-byte
    copy of the same scimagojr2025.csv data. BUT this command stamps
    RankingYear = the year the command happens to be RUN in (--year
    defaults to datetime.now().year), not the year of the underlying
    SJR data it actually pulled (always the 2025 file via the cache).
    This is why rows with RankingYear=2026 exist despite there being no
    2026 SJR file at all -- they are 2025 SJR data mislabeled with the
    run date.
  - scopus_attribution_fix.py: Source='Scopus' -- an entirely different
    system (the original Scopus migration spreadsheet's own quartile
    field, not Scimago/SJR at all), with RankingYear set to the PAPER's
    own publication year as a convenience label, not an actual ranking
    year. A MISMATCH on one of these rows means Scopus and Scimago
    disagree, which is normal and expected -- not necessarily a defect.

Usage (run from backend/, DATABASE_URL set to the target DB -- read-only,
never falls back to Django settings):
    DATABASE_URL=... python validate_journal_rankings.py
"""
import argparse
import csv
import glob
import os
import re
import sys

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import guard_host, resolve_host, setup_utf8_stdout  # noqa: E402
from classification.scimago_import import (  # noqa: E402
    extract_journal_issns, normalize_issn, parse_sjr, split_issn_field,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RANKINGS_SUSPECT = os.path.join(
    'reports', 'paper_venue_audit_2026-12-11_v2', 'rankings_suspect.csv')
DEFAULT_OUT = os.path.join(
    'reports', 'paper_venue_audit_2026-12-11_v2', 'rankings_validation.csv')

SJR_FILENAME_RE = re.compile(r'^scimagojr(\d{4})\.csv$', re.IGNORECASE)

OUT_FIELDS = [
    'RankingID', 'JournalID', 'JournalName', 'RankingYear', 'Source', 'OurQuartile',
    'RankingIssn', 'JournalOwnIssn', 'MajorityResolvedIssn',
    'MatchedOnField', 'MatchedIssn', 'SjrYearUsed', 'SjrQuartile', 'SjrTitle',
    'RankingIssnSjrQuartile', 'JournalOwnIssnSjrQuartile', 'MajorityResolvedIssnSjrQuartile',
    'Verdict', 'Notes',
]


def discover_sjr_files():
    """{year:int -> path}, scanning the repo root for scimagojr<YEAR>.csv."""
    out = {}
    for path in glob.glob(os.path.join(REPO_ROOT, 'scimagojr*.csv')):
        m = SJR_FILENAME_RE.match(os.path.basename(path))
        if m:
            out[int(m.group(1))] = path
    return out


def load_sjr_index(path):
    """issn -> {'quartile', 'sjr', 'title'} -- same delimiter/column
    detection and normalize_issn()/parse_sjr() as scimago_import.py, so
    this never silently drifts from how that importer itself reads the
    identical file."""
    index = {}
    with open(path, encoding='utf-8-sig') as f:
        sample = f.read(2048)
        f.seek(0)
        delim = ';' if sample.count(';') > sample.count(',') else ','
        reader = csv.DictReader(f, delimiter=delim)
        col_title = next((c for c in reader.fieldnames if c.lower() == 'title'), None)
        col_issn = next((c for c in reader.fieldnames if c.lower() == 'issn'), None)
        col_quartile = next((c for c in reader.fieldnames if 'best quartile' in c.lower()), None)
        col_sjr = next((c for c in reader.fieldnames if c.lower() == 'sjr'), None)
        for row in reader:
            title = (row.get(col_title) or '').strip()
            issn_raw = row.get(col_issn) or ''
            quartile = (row.get(col_quartile) or '').strip() or None
            sjr = parse_sjr(row.get(col_sjr) or '')
            for issn in split_issn_field(issn_raw):
                if issn not in index:
                    index[issn] = {'quartile': quartile, 'sjr': sjr, 'title': title}
    return index


def load_rankings_suspect(path):
    with open(path, encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def has_issnl_column(conn):
    cur = conn.cursor()
    cur.execute('''SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'Journals' AND column_name = 'IssnL' ''')
    found = cur.fetchone() is not None
    cur.close()
    return found


def fetch_all_rankings(conn):
    issnl_col = ', j."IssnL"' if has_issnl_column(conn) else ''
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        f'''
        SELECT jr."RankingID", jr."JournalID", j."JournalName", jr."RankingYear",
               jr."Source", jr."Quartile", jr."Issn" AS "RankingIssn",
               j."ISSN_Print", j."ISSN_Online"{issnl_col}
        FROM "JournalRankings" jr
        JOIN "Journals" j ON j."JournalID" = jr."JournalID"
        '''
    )
    rows = cur.fetchall()
    cur.close()
    return rows


def sjr_lookup(sjr_indexes_by_year, issn, preferred_year):
    """Returns (year_used, entry_or_None). Tries preferred_year's index
    first, then every other available year (oldest-data-is-still-useful-
    for-a-sanity-check beats no comparison at all), in descending year
    order so the most recent available file is preferred as a fallback."""
    if not issn:
        return None, None
    years = sorted(sjr_indexes_by_year, reverse=True)
    if preferred_year in sjr_indexes_by_year:
        years = [preferred_year] + [y for y in years if y != preferred_year]
    for year in years:
        entry = sjr_indexes_by_year[year].get(issn)
        if entry:
            return year, entry
    return None, None


def build_validation_row(ranking_issn, journal_own_issns, majority_resolved_issn,
                          sjr_indexes_by_year, our_quartile, our_ranking_year):
    """Returns a dict of the Issn*/Sjr*/Verdict/Notes fields (everything
    in OUT_FIELDS except RankingID/JournalID/JournalName/RankingYear/
    Source/OurQuartile/Ranking*/JournalOwnIssn/MajorityResolvedIssn,
    which the caller already has). 2026-12-12 v2: checks ALL candidate
    ISSNs independently and verdicts MATCH if ANY of them agrees with
    our_quartile -- a stale RankingIssn no longer hides a perfectly good
    JournalOwnIssn match (or vice versa). journal_own_issns is a LIST --
    classification.scimago_import.extract_journal_issns() across
    ISSN_Print/ISSN_Online/IssnL -- since a journal can legitimately have
    a different print vs. online ISSN and either one might be the one
    SJR has on file; every one of them is tried, not just the first
    non-empty column."""
    candidates = [
        ('RankingIssn', [ranking_issn] if ranking_issn else []),
        ('JournalOwnIssn', list(journal_own_issns or [])),
        ('MajorityResolvedIssn', [majority_resolved_issn] if majority_resolved_issn else []),
    ]
    our_q = (our_quartile or '').strip().upper() or None

    resolved = []  # [(field, norm_issn, sjr_year, entry), ...]
    per_field_quartile = {}
    any_issn_present = False
    for field, issns in candidates:
        per_field_quartile[field] = None
        for raw in issns:
            norm = normalize_issn(raw) if raw else None
            if not norm:
                continue
            any_issn_present = True
            sjr_year, entry = sjr_lookup(sjr_indexes_by_year, norm, our_ranking_year)
            if entry:
                if per_field_quartile[field] is None:
                    per_field_quartile[field] = entry['quartile']
                resolved.append((field, norm, sjr_year, entry))

    if not any_issn_present:
        return {
            'MatchedOnField': '', 'MatchedIssn': '', 'SjrYearUsed': '', 'SjrQuartile': '',
            'SjrTitle': '', 'RankingIssnSjrQuartile': '', 'JournalOwnIssnSjrQuartile': '',
            'MajorityResolvedIssnSjrQuartile': '',
            'Verdict': 'NO_ISSN', 'Notes': 'no usable ISSN on any of the 3 candidate fields',
        }
    if not resolved:
        return {
            'MatchedOnField': '', 'MatchedIssn': '', 'SjrYearUsed': '', 'SjrQuartile': '',
            'SjrTitle': '', 'RankingIssnSjrQuartile': '', 'JournalOwnIssnSjrQuartile': '',
            'MajorityResolvedIssnSjrQuartile': '',
            'Verdict': 'NOT_IN_SJR', 'Notes': 'every candidate ISSN was looked up, none found in SJR',
        }

    match = next(
        ((field, norm, sjr_year, entry) for field, norm, sjr_year, entry in resolved
         if our_q and (entry['quartile'] or '').strip().upper() == our_q),
        None,
    )
    chosen = match or resolved[0]
    field, norm, sjr_year, entry = chosen
    verdict = 'MATCH' if match else 'MISMATCH'
    if match:
        notes = ''
    else:
        resolved_summary = ', '.join(f'{f}={e["quartile"] or "?"}' for f, _, _, e in resolved)
        notes = f'none of the resolved candidate ISSNs agree with our quartile ({resolved_summary})'
    if sjr_year is not None and our_ranking_year and sjr_year != our_ranking_year:
        notes = (notes + '; ' if notes else '') + \
            f'compared against SJR {sjr_year} data (no {our_ranking_year} SJR file exists)'

    return {
        'MatchedOnField': field, 'MatchedIssn': norm,
        'SjrYearUsed': sjr_year if sjr_year is not None else '',
        'SjrQuartile': entry['quartile'] or '', 'SjrTitle': entry['title'] or '',
        'RankingIssnSjrQuartile': per_field_quartile['RankingIssn'] or '',
        'JournalOwnIssnSjrQuartile': per_field_quartile['JournalOwnIssn'] or '',
        'MajorityResolvedIssnSjrQuartile': per_field_quartile['MajorityResolvedIssn'] or '',
        'Verdict': verdict, 'Notes': notes,
    }


def main():
    setup_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--rankings-suspect', default=DEFAULT_RANKINGS_SUSPECT,
                     help='Only used to enrich matching RankingIDs with MajorityResolvedIssn.')
    ap.add_argument('--out', default=DEFAULT_OUT)
    args = ap.parse_args()

    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('ERROR: DATABASE_URL must be set (read-only; never falls back to Django settings).')
        sys.exit(1)
    guard_host(resolve_host(database_url))

    try:
        conn = psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    sjr_files = discover_sjr_files()
    print(f'SJR files found at repo root: {sorted(sjr_files.values()) or "NONE"}')
    sjr_indexes_by_year = {year: load_sjr_index(path) for year, path in sjr_files.items()}

    majority_resolved_by_ranking_id = {}
    if os.path.exists(args.rankings_suspect):
        suspect_rows = load_rankings_suspect(args.rankings_suspect)
        for r in suspect_rows:
            if r.get('MajorityResolvedIssn'):
                majority_resolved_by_ranking_id[int(r['RankingID'])] = r['MajorityResolvedIssn']
        print(f'rankings_suspect.csv: {len(suspect_rows)} rows '
              f'({len(majority_resolved_by_ranking_id)} with a MajorityResolvedIssn to enrich with)')
    else:
        print(f'rankings_suspect.csv not found at {args.rankings_suspect} -- skipping enrichment')

    db_rows = fetch_all_rankings(conn)
    print(f'JournalRankings: {len(db_rows)} total rows')

    out_rows = []
    referenced_years = set()
    for r in db_rows:
        rid = r['RankingID']
        ranking_year = r['RankingYear']
        referenced_years.add(ranking_year)
        journal_own_issns = extract_journal_issns(r)
        majority_resolved_issn = majority_resolved_by_ranking_id.get(rid, '')
        fields = build_validation_row(
            r['RankingIssn'], journal_own_issns, majority_resolved_issn,
            sjr_indexes_by_year, r['Quartile'], ranking_year)
        out_rows.append({
            'RankingID': rid, 'JournalID': r['JournalID'], 'JournalName': r['JournalName'],
            'RankingYear': ranking_year if ranking_year is not None else '',
            'Source': r['Source'] or '', 'OurQuartile': r['Quartile'] or '',
            'RankingIssn': r['RankingIssn'] or '', 'JournalOwnIssn': ';'.join(journal_own_issns),
            'MajorityResolvedIssn': majority_resolved_issn,
            **fields,
        })

    conn.close()

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=OUT_FIELDS)
        w.writeheader()
        w.writerows(out_rows)

    verdict_counts = {}
    source_counts = {}
    for r in out_rows:
        verdict_counts[r['Verdict']] = verdict_counts.get(r['Verdict'], 0) + 1
        source_counts[r['Source']] = source_counts.get(r['Source'], 0) + 1

    missing_years = sorted(y for y in referenced_years if y is not None and y not in sjr_files)
    print(f'\n{args.out}: {len(out_rows)} rows')
    print(f'Verdict counts: {verdict_counts}')
    print(f'Source counts: {source_counts}')
    print(f'RankingYear values referenced with no matching scimagojr<YEAR>.csv file: {missing_years}')


if __name__ == '__main__':
    main()
