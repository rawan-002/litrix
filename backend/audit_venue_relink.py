"""Read-only relink/merge planner (2026-12-13). NO writes anywhere.

Consumes the output of a FRESH audit_paper_venue_links.py run (per_paper.csv
+ rename_proposals.csv under its OUTPUT_DIR -- pass that directory with
--audit-dir) plus a fresh, read-only DB snapshot of "Journals"/
"JournalRankings"/department attribution, and produces three files under
reports/venue_relink_2026-12-13/:

  relink_proposals.csv  -- one row per paper whose audit verdict was
      NO_LINK, TRUE_MISLINK, or a MIXED_ROW outlier (audit_paper_venue_
      links.py tags all three the same way: per_paper.csv's
      QuartileChangeReason is 'NO_LINK' or 'TRUE_MISLINK' for exactly
      these three cases -- a MIXED_ROW paper that matches its row's
      majority venue gets no reason at all and is excluded here). The
      relink TARGET is recomputed from scratch against a FRESH Journals
      snapshot using classification.scimago_import.extract_journal_issns()
      (ISSN_Print, ISSN_Online, AND IssnL -- audit_paper_venue_links.py's
      own find_target_journal() only ever looked at ISSN_Print/ISSN_Online,
      which misses every row apply_journal_rename_in_place.py has already
      renamed and given a fresh IssnL since the audit ran). Quartile now
      and quartile after both come from the real paper_quartile(JournalID,
      PubYear) SQL function for an EXISTING target; for a NEW target
      (no existing Journals row carries a matching ISSN) quartile after
      comes from the matching scimagojr<YEAR>.csv row for that ISSN,
      clamped to [2006, 2025] exactly like paper_quartile() itself clamps.

  merge_candidates.csv  -- "Journals" rows that are the same venue and
      should collapse into one row, from TWO independent sources unioned
      together: (1) any two rows sharing a normalized ISSN (via
      extract_journal_issns(), covering ISSN_Print/ISSN_Online/IssnL), and
      (2) any two rows audit_paper_venue_links.py's rename_proposals.csv
      proposes the SAME ProposedName for (the real production shape:
      7 separate JournalIDs for "Lecture notes in computer science", none
      of which carry an ISSN at all, so source (1) alone would never group
      them). The survivor in each group is whichever member already has a
      Source='SCImago' JournalRankings row (paper_quartile() only ever
      reads SCImago rows, so a merge that didn't preserve that row would
      silently zero out every member's quartile), else the lowest
      JournalID. Every OTHER member's own RankingYear set is split into
      MovableRankingYears (years the survivor doesn't already have --
      apply_journal_merge.py can repoint these) and OverlappingRankingYears
      (years the survivor already has -- "unique_journal_year" forbids
      moving these; apply_journal_merge.py must archive them instead).

  summary.json           -- the official set (AffiliationVerified=TRUE AND
      ExcludedReason IS NULL)'s Q1-Q4/unranked quartile breakdown, overall
      and per department (department_for_paper()), BEFORE this plan vs.
      AFTER it (every relink_proposals.csv row moved to its target /SJR
      quartile, every merge_candidates.csv non-survivor row's papers moved
      to the survivor's quartile), plus counts per planned action.

2026-12-13 fixes (found reviewing a real run): resolved_issns_for_paper()
now normalizes the raw, hyphenated ISSNs audit_paper_venue_links.py
writes before matching them against extract_journal_issns()'s
normalized index -- previously every relink target silently missed
(proposed NEW even when the real Journals row existed) and every NEW
target's quartile came back 'unranked' even when SJR data existed for
that ISSN. quartile_bucket() now maps a literal None (paper_quartile()'s
real SQL NULL) to 'unranked', not 'other'.

Usage (run from backend/, DATABASE_URL set to the target DB; read-only,
never falls back to Django settings):
    python audit_venue_relink.py --audit-dir reports/paper_venue_audit_2026-12-11_v2
"""
import argparse
import csv
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import setup_utf8_stdout, guard_host, resolve_host, _load_dotenv_once  # noqa: E402
from classification.scimago_import import extract_journal_issns, normalize_issn  # noqa: E402
from import_scimago_rankings import discover_sjr_files, load_sjr_rows  # noqa: E402

setup_utf8_stdout()

OUTPUT_DIR = os.path.join('reports', 'venue_relink_2026-12-13')

_KEEPALIVE = dict(keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=5)

RELINK_REASONS = {'NO_LINK', 'TRUE_MISLINK'}

QUARTILE_KEYS = ('Q1', 'Q2', 'Q3', 'Q4', 'unranked', 'other')


# ---------------------------------------------------------------------------
# Pure helpers -- no I/O.
# ---------------------------------------------------------------------------

def clamp_ranking_year(pub_year):
    """Same clamp as paper_quartile() (migrations/20261212_paper_quartile_
    function.sql): LEAST(GREATEST(p_pub_year, 2006), 2025). None in, None
    out (never guesses a year)."""
    if pub_year is None:
        return None
    return min(max(int(pub_year), 2006), 2025)


def quartile_bucket(q):
    """2026-12-13: a NULL quartile (paper_quartile() returns actual SQL
    NULL -> Python None when no SCImago row exists for that journal/year)
    is 'unranked', never 'other' -- only a non-None value outside the
    known set lands in 'other'."""
    if q is None:
        return 'unranked'
    return q if q in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked') else 'other'


def empty_quartile_breakdown():
    return {k: 0 for k in QUARTILE_KEYS}


def load_resolved_papers(audit_dir):
    """per_paper.csv rows from a FRESH audit_paper_venue_links.py run,
    unmodified except AffiliationVerified parsed to bool and PaperID/
    CurrentJournalID/ProposedTargetJournalID parsed to int-or-None."""
    path = os.path.join(audit_dir, 'per_paper.csv')
    rows = []
    with open(path, encoding='utf-8') as f:
        for row in csv.DictReader(f):
            row['PaperID'] = int(row['PaperID'])
            row['CurrentJournalID'] = int(row['CurrentJournalID']) if row['CurrentJournalID'] else None
            row['ProposedTargetJournalID'] = (
                int(row['ProposedTargetJournalID']) if row['ProposedTargetJournalID'] else None)
            row['AffiliationVerified'] = str(row['AffiliationVerified']).strip().lower() in ('true', 't', '1')
            rows.append(row)
    return rows


def load_rename_proposals(audit_dir):
    path = os.path.join(audit_dir, 'rename_proposals.csv')
    rows = []
    with open(path, encoding='utf-8') as f:
        for row in csv.DictReader(f):
            row['JournalID'] = int(row['JournalID'])
            rows.append(row)
    return rows


def select_relink_candidates(resolved_papers):
    """Papers whose audit verdict was NO_LINK, TRUE_MISLINK, or a
    MIXED_ROW outlier -- audit_paper_venue_links.py tags all three the
    same way via QuartileChangeReason (see classify_and_write()). A
    MIXED_ROW paper that matches its row's majority venue gets no reason
    at all (it stays on the row, same as RENAME_IN_PLACE) and is excluded
    here."""
    return [p for p in resolved_papers if p.get('QuartileChangeReason') in RELINK_REASONS]


def build_issn_index(journals_by_id):
    """{normalized_issn: [{'JournalID', 'JournalName'}, ...]}, via the
    SHARED extractor (classification.scimago_import.extract_journal_issns)
    -- covers ISSN_Print, ISSN_Online, AND IssnL, unlike audit_paper_venue_
    links.py's own build_issn_index() (ISSN_Print/ISSN_Online only)."""
    idx = {}
    for jid, j in journals_by_id.items():
        for norm in extract_journal_issns(j):
            idx.setdefault(norm, []).append({'JournalID': jid, 'JournalName': j.get('JournalName')})
    return idx


def resolved_issns_for_paper(paper):
    """Normalized ISSNs from a per_paper.csv row's ResolvedIssnL/
    ResolvedIssns columns. 2026-12-13 fix: those columns are written RAW
    by audit_paper_venue_links.py -- OpenAlex's own hyphenated form (e.g.
    "1546-2218"), NEVER normalized -- so every value here is run through
    classification.scimago_import.normalize_issn() before use. Without
    this, nothing here ever matched build_issn_index()'s normalized
    8-char keys (via extract_journal_issns()), so every relink target
    silently missed and every paper was proposed as NEW; it also fed
    sjr_quartile_for_new_target()'s lookup, which uses the same
    normalized keys -- so a NEW target's quartile came back 'unranked'
    even when the SJR files had real ranking data for that ISSN."""
    out = []
    for raw in [paper.get('ResolvedIssnL')] + (paper.get('ResolvedIssns') or '').split(';'):
        norm = normalize_issn((raw or '').strip())
        if norm and norm not in out:
            out.append(norm)
    return out


def find_relink_target(resolved_issns, issn_index, scimago_ranked_journal_ids):
    """The existing Journals row for the same ISSN that actually holds a
    Source='SCImago' JournalRankings row (paper_quartile() never reads
    any other Source); else any existing row with that ISSN; else None
    (propose NEW). Deterministic tie-break: lowest JournalID."""
    candidates, seen = [], set()
    for n in resolved_issns:
        for c in issn_index.get(n, []):
            if c['JournalID'] not in seen:
                seen.add(c['JournalID'])
                candidates.append(c)
    if not candidates:
        return None
    scimago_ranked = [c for c in candidates if c['JournalID'] in scimago_ranked_journal_ids]
    pool = sorted(scimago_ranked or candidates, key=lambda c: c['JournalID'])
    return pool[0]


def build_sjr_quartile_index(sjr_files):
    """{(year, normalized_issn): quartile} across every scimagojr<YEAR>.csv
    -- only valid, non-conflicting entries (if two rows in the SAME year
    file disagree on quartile for the same ISSN, that ISSN/year is dropped
    entirely rather than guessing)."""
    raw = {}
    for year, path in sjr_files.items():
        for issns, quartile, _sjr, _category, _title in load_sjr_rows(path):
            for issn in issns:
                raw.setdefault((year, issn), set()).add(quartile)
    return {k: next(iter(v)) for k, v in raw.items() if len(v) == 1 and next(iter(v)) is not None}


def sjr_quartile_for_new_target(resolved_issns, pub_year, sjr_quartile_index):
    year = clamp_ranking_year(pub_year)
    if year is None:
        return None
    for issn in resolved_issns:
        q = sjr_quartile_index.get((year, issn))
        if q:
            return q
    return None


def build_relink_proposal_row(paper, target, quartile_now, quartile_after, proposed_issn_l):
    resolved_issns = resolved_issns_for_paper(paper)
    if target:
        evidence = (f"ISSN match ({'; '.join(resolved_issns) or 'n/a'}) -> existing JournalID "
                    f"{target['JournalID']} ({target['JournalName']})")
    else:
        evidence = (f"No existing Journals row matches ISSN ({'; '.join(resolved_issns) or 'n/a'}) "
                    f"for resolved venue '{paper.get('ResolvedVenueName') or ''}' "
                    f"(via {paper.get('ResolutionMethod') or 'unknown'}); proposing NEW")
    return {
        'PaperID': paper['PaperID'],
        'DOI': paper.get('DOI', ''),
        'Title': paper.get('Title', ''),
        'CurrentJournalID': paper['CurrentJournalID'] or '',
        'CurrentJournalName': paper.get('CurrentJournalName', ''),
        'Verdict': paper.get('QuartileChangeReason', ''),
        'TargetJournalID': target['JournalID'] if target else 'NEW',
        'TargetJournalName': target['JournalName'] if target else (paper.get('ResolvedVenueName') or ''),
        'TargetIssnL': '' if target else (proposed_issn_l or ''),
        'Evidence': evidence,
        'AffiliationVerified': paper['AffiliationVerified'],
        'QuartileNow': quartile_now or 'unranked',
        'QuartileAfter': quartile_after or 'unranked',
    }


class UnionFind:
    """Minimal union-find over hashable keys -- used to group Journals
    rows that share an ISSN, or that collide on the same ProposedName,
    into the same merge_candidates.csv group transitively (if A~B via
    ISSN and B~C via a name collision, A/B/C all land in one group)."""
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self, members):
        out = {}
        for m in members:
            out.setdefault(self.find(m), []).append(m)
        return list(out.values())


def group_merge_candidates(journals_by_id, rename_proposals):
    """[{'journal_ids': [...], 'source': 'issn' | 'name_collision' | 'issn+name_collision'}]
    -- one entry per connected group of 2+ JournalIDs, via shared ISSN
    (extract_journal_issns) UNIONED with identical rename ProposedName.
    A JournalID with neither kind of evidence never appears in any group."""
    uf = UnionFind()
    sources = {}  # frozenset pair -> set of source tags, for reporting only

    issn_index = build_issn_index(journals_by_id)
    for jids in issn_index.values():
        ids = sorted({c['JournalID'] for c in jids})
        for a, b in zip(ids, ids[1:]):
            uf.union(a, b)
            sources.setdefault((a, b), set()).add('issn')

    by_proposed_name = {}
    for row in rename_proposals:
        name = (row.get('ProposedName') or '').strip()
        if name:
            by_proposed_name.setdefault(name, []).append(row['JournalID'])
    for jids in by_proposed_name.values():
        ids = sorted(set(jids))
        for a, b in zip(ids, ids[1:]):
            uf.union(a, b)
            sources.setdefault((a, b), set()).add('name_collision')

    all_grouped_ids = set()
    for jids in issn_index.values():
        all_grouped_ids.update(c['JournalID'] for c in jids)
    for jids in by_proposed_name.values():
        all_grouped_ids.update(jids)

    groups = []
    for member_ids in uf.groups(all_grouped_ids):
        if len(member_ids) < 2:
            continue
        group_sources = set()
        for a, b in zip(sorted(member_ids), sorted(member_ids)[1:]):
            group_sources |= sources.get((a, b), set())
        if not group_sources:
            # Transitively joined via an intermediate member -- look at
            # every pair actually recorded instead of just consecutive ones.
            for a in member_ids:
                for b in member_ids:
                    if a < b:
                        group_sources |= sources.get((a, b), set())
        groups.append({'journal_ids': sorted(member_ids), 'source': '+'.join(sorted(group_sources)) or 'unknown'})
    return groups


def pick_survivor(journal_ids, scimago_ranked_journal_ids):
    """Whichever member already has a Source='SCImago' JournalRankings
    row (paper_quartile() only reads SCImago rows -- losing that row in
    a merge would silently zero out every member's quartile); else the
    lowest JournalID."""
    scimago_ranked = [j for j in journal_ids if j in scimago_ranked_journal_ids]
    pool = scimago_ranked or journal_ids
    return min(pool)


def ranking_year_overlaps(survivor_years, member_years):
    """(movable, overlapping) -- member_years not already on the survivor
    (apply_journal_merge.py can repoint these) vs. member_years the
    survivor already has (unique_journal_year forbids moving these; must
    be archived instead)."""
    movable = sorted(y for y in member_years if y not in survivor_years)
    overlapping = sorted(y for y in member_years if y in survivor_years)
    return movable, overlapping


# ---------------------------------------------------------------------------
# DB reads -- ALL called from load_db_snapshot(), nowhere else.
# ---------------------------------------------------------------------------

def fetch_all_journals(conn):
    sql = 'SELECT "JournalID", "JournalName", "ISSN_Print", "ISSN_Online", "IssnL" FROM "Journals"'
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        return {row['JournalID']: row for row in cur.fetchall()}


def fetch_scimago_ranked_journal_ids(conn):
    with conn.cursor() as cur:
        cur.execute('''SELECT DISTINCT "JournalID" FROM "JournalRankings"
                        WHERE "JournalID" IS NOT NULL AND "Source" = 'SCImago' ''')
        return {row[0] for row in cur.fetchall()}


def fetch_ranking_years_by_journal(conn):
    with conn.cursor() as cur:
        cur.execute('SELECT "JournalID", "RankingYear" FROM "JournalRankings" WHERE "JournalID" IS NOT NULL')
        out = {}
        for jid, year in cur.fetchall():
            out.setdefault(jid, set()).add(year)
        return out


def fetch_paper_counts_by_journal(conn):
    with conn.cursor() as cur:
        cur.execute('''SELECT "JournalID", COUNT(*) FROM "ResearchPaper"
                        WHERE "JournalID" IS NOT NULL AND "ExcludedReason" IS NULL
                        GROUP BY "JournalID" ''')
        return dict(cur.fetchall())


def fetch_official_set(conn):
    sql = '''
        SELECT "PaperID", "JournalID", "PubYear"
        FROM "ResearchPaper"
        WHERE "AffiliationVerified" = TRUE AND "ExcludedReason" IS NULL
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql)
        return cur.fetchall()


def fetch_quartiles_for_papers(conn, paper_journal_years):
    """{PaperID: quartile_or_None} via the real paper_quartile() SQL
    function -- never approximated in Python."""
    if not paper_journal_years:
        return {}
    with conn.cursor() as cur:
        cur.execute('''
            SELECT p.pid, paper_quartile(p.jid, p.year)
            FROM UNNEST(%s::int[], %s::int[], %s::int[]) AS p(pid, jid, year)
        ''', (
            [x[0] for x in paper_journal_years],
            [x[1] for x in paper_journal_years],
            [x[2] for x in paper_journal_years],
        ))
        return dict(cur.fetchall())


def fetch_department_for_paper_ids(conn, paper_ids):
    if not paper_ids:
        return []
    sql = '''
        SELECT rp."PaperID",
               d."DepartmentID" AS department_id, d."DepartmentName" AS department_name
        FROM "Works_In" w
        JOIN "Authors" a ON a."UserID" = w."UserID"
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        JOIN "Department" d ON d."DepartmentID" = department_for_paper(w."DepartmentID", rp."PubYear")
        WHERE w."IsCurrentPosition" = true AND rp."PaperID" = ANY(%s)
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (list(paper_ids),))
        return cur.fetchall()


def load_db_snapshot(conn):
    journals_by_id = fetch_all_journals(conn)
    scimago_ranked_journal_ids = fetch_scimago_ranked_journal_ids(conn)
    ranking_years_by_journal = fetch_ranking_years_by_journal(conn)
    paper_counts_by_journal = fetch_paper_counts_by_journal(conn)
    official_set = fetch_official_set(conn)
    dept_rows = fetch_department_for_paper_ids(conn, [p['PaperID'] for p in official_set])
    return {
        'journals_by_id': journals_by_id,
        'scimago_ranked_journal_ids': scimago_ranked_journal_ids,
        'ranking_years_by_journal': ranking_years_by_journal,
        'paper_counts_by_journal': paper_counts_by_journal,
        'official_set': official_set,
        'dept_rows': dept_rows,
    }


# ---------------------------------------------------------------------------
# Planning + output -- pure given snapshot + resolved_papers + conn-free
# quartile lookups (the two SQL batches below ARE DB reads, but they're
# isolated here rather than folded into load_db_snapshot() because they
# depend on relink_targets computed from resolved_papers first).
# ---------------------------------------------------------------------------

def plan_relink(conn, snapshot, resolved_papers, sjr_quartile_index):
    issn_index = build_issn_index(snapshot['journals_by_id'])
    candidates = select_relink_candidates(resolved_papers)

    # Need each candidate's PubYear (not in per_paper.csv) -- one batched read.
    paper_ids = [p['PaperID'] for p in candidates]
    pub_years = {}
    if paper_ids:
        with conn.cursor() as cur:
            cur.execute('SELECT "PaperID", "PubYear" FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)',
                        (paper_ids,))
            pub_years = dict(cur.fetchall())

    rows, targets_by_paper = [], {}
    now_lookups, after_lookups = [], []
    for p in candidates:
        resolved_issns = resolved_issns_for_paper(p)
        target = find_relink_target(resolved_issns, issn_index, snapshot['scimago_ranked_journal_ids'])
        pub_year = pub_years.get(p['PaperID'])
        targets_by_paper[p['PaperID']] = (p, target, resolved_issns, pub_year)
        if p['CurrentJournalID'] is not None and pub_year is not None:
            now_lookups.append((p['PaperID'], p['CurrentJournalID'], pub_year))
        if target and pub_year is not None:
            after_lookups.append((p['PaperID'], target['JournalID'], pub_year))

    now_quartiles = fetch_quartiles_for_papers(conn, now_lookups)
    after_quartiles_existing = fetch_quartiles_for_papers(
        conn, [(pid, jid, yr) for pid, jid, yr in after_lookups])

    for pid, (p, target, resolved_issns, pub_year) in targets_by_paper.items():
        quartile_now = now_quartiles.get(pid)
        proposed_issn_l = resolved_issns[0] if resolved_issns else None
        if target:
            quartile_after = after_quartiles_existing.get(pid)
        else:
            quartile_after = sjr_quartile_for_new_target(resolved_issns, pub_year, sjr_quartile_index)
        rows.append(build_relink_proposal_row(p, target, quartile_now, quartile_after, proposed_issn_l))

    return rows


def plan_merge(snapshot, rename_proposals):
    journals_by_id = snapshot['journals_by_id']
    ranking_years_by_journal = snapshot['ranking_years_by_journal']
    paper_counts_by_journal = snapshot['paper_counts_by_journal']
    scimago_ranked_journal_ids = snapshot['scimago_ranked_journal_ids']

    groups = group_merge_candidates(journals_by_id, rename_proposals)
    rows = []
    for group_idx, group in enumerate(groups, start=1):
        journal_ids = group['journal_ids']
        survivor_id = pick_survivor(journal_ids, scimago_ranked_journal_ids)
        survivor_years = ranking_years_by_journal.get(survivor_id, set())
        for jid in journal_ids:
            if jid == survivor_id:
                continue
            member_years = ranking_years_by_journal.get(jid, set())
            movable, overlapping = ranking_year_overlaps(survivor_years, member_years)
            rows.append({
                'GroupID': group_idx,
                'GroupSource': group['source'],
                'SurvivorJournalID': survivor_id,
                'SurvivorJournalName': journals_by_id.get(survivor_id, {}).get('JournalName', ''),
                'MemberJournalID': jid,
                'MemberJournalName': journals_by_id.get(jid, {}).get('JournalName', ''),
                'MemberPaperCount': paper_counts_by_journal.get(jid, 0),
                'MemberRankingYears': ';'.join(str(y) for y in sorted(member_years)),
                'MovableRankingYears': ';'.join(str(y) for y in movable),
                'OverlappingRankingYears': ';'.join(str(y) for y in overlapping),
            })
    return rows


def compute_summary(conn, snapshot, relink_rows, merge_rows, audit_dir):
    official_set = snapshot['official_set']
    dept_rows = snapshot['dept_rows']
    dept_by_paper = {d['PaperID']: d['department_name'] for d in dept_rows}

    relink_after_by_paper = {r['PaperID']: r['QuartileAfter'] for r in relink_rows}
    merge_survivor_by_member = {r['MemberJournalID']: r['SurvivorJournalID'] for r in merge_rows}

    # "before" for every official-set paper -- one batched real paper_quartile() call.
    lookups = [(p['PaperID'], p['JournalID'], p['PubYear']) for p in official_set
               if p['JournalID'] is not None and p['PubYear'] is not None]
    before_quartiles = fetch_quartiles_for_papers(conn, lookups)

    # "after" for papers whose journal will be merged into a survivor --
    # the survivor's own paper_quartile(), not the member's.
    merge_after_lookups = [(p['PaperID'], merge_survivor_by_member[p['JournalID']], p['PubYear'])
                            for p in official_set
                            if p['JournalID'] in merge_survivor_by_member and p['PubYear'] is not None
                            and p['PaperID'] not in relink_after_by_paper]
    merge_after_quartiles = fetch_quartiles_for_papers(conn, merge_after_lookups)

    before = empty_quartile_breakdown()
    after = empty_quartile_breakdown()
    by_department = {}
    changed = 0
    for p in official_set:
        pid = p['PaperID']
        b = quartile_bucket(before_quartiles.get(pid))
        if pid in relink_after_by_paper:
            a = quartile_bucket(relink_after_by_paper[pid])
        elif pid in merge_after_quartiles:
            a = quartile_bucket(merge_after_quartiles[pid])
        else:
            a = b
        before[b] += 1
        after[a] += 1
        if a != b:
            changed += 1
        dept = dept_by_paper.get(pid)
        if dept:
            bucket = by_department.setdefault(dept, {'before': empty_quartile_breakdown(),
                                                       'after': empty_quartile_breakdown()})
            bucket['before'][b] += 1
            bucket['after'][a] += 1

    relink_existing = sum(1 for r in relink_rows if r['TargetJournalID'] != 'NEW')
    relink_new = sum(1 for r in relink_rows if r['TargetJournalID'] == 'NEW')
    merge_groups = len({r['GroupID'] for r in merge_rows})

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'audit_source_dir': audit_dir,
        'counts_per_action': {
            'relink_to_existing_journal': relink_existing,
            'relink_to_new_journal': relink_new,
            'merge_groups': merge_groups,
            'merge_rows_to_merge': len(merge_rows),
        },
        'official_set': {
            'papers_in_set': len(official_set),
            'papers_with_quartile_change': changed,
            'before': before,
            'after': after,
            'by_department': by_department,
        },
    }


def write_outputs(relink_rows, merge_rows, summary, output_dir=OUTPUT_DIR):
    os.makedirs(output_dir, exist_ok=True)

    with open(os.path.join(output_dir, 'relink_proposals.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = ['PaperID', 'DOI', 'Title', 'CurrentJournalID', 'CurrentJournalName', 'Verdict',
                      'TargetJournalID', 'TargetJournalName', 'TargetIssnL', 'Evidence',
                      'AffiliationVerified', 'QuartileNow', 'QuartileAfter']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(relink_rows)

    with open(os.path.join(output_dir, 'merge_candidates.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = ['GroupID', 'GroupSource', 'SurvivorJournalID', 'SurvivorJournalName',
                      'MemberJournalID', 'MemberJournalName', 'MemberPaperCount',
                      'MemberRankingYears', 'MovableRankingYears', 'OverlappingRankingYears']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(merge_rows)

    with open(os.path.join(output_dir, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    print(f'relink_proposals.csv: {len(relink_rows)} rows')
    print(f'merge_candidates.csv: {len(merge_rows)} rows')
    print(f'summary.json: {json.dumps(summary, indent=2, ensure_ascii=False, default=str)}')
    print(f'\nAll written under {output_dir}/')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--audit-dir', required=True,
                         help='Output directory of a FRESH audit_paper_venue_links.py run '
                              '(must contain per_paper.csv and rename_proposals.csv).')
    parser.add_argument('--output-dir', default=OUTPUT_DIR,
                         help=f'Where to write the 3 planner outputs (default: {OUTPUT_DIR}).')
    args = parser.parse_args()

    _load_dotenv_once()
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print('ERROR: DATABASE_URL must be set (read-only; never falls back to Django settings).')
        sys.exit(1)
    guard_host(resolve_host(database_url))

    resolved_papers = load_resolved_papers(args.audit_dir)
    rename_proposals = load_rename_proposals(args.audit_dir)
    sjr_quartile_index = build_sjr_quartile_index(discover_sjr_files())

    try:
        conn = psycopg2.connect(dsn=database_url, connect_timeout=15, **_KEEPALIVE)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    try:
        snapshot = load_db_snapshot(conn)
        relink_rows = plan_relink(conn, snapshot, resolved_papers, sjr_quartile_index)
        merge_rows = plan_merge(snapshot, rename_proposals)
        summary = compute_summary(conn, snapshot, relink_rows, merge_rows, args.audit_dir)
    finally:
        conn.close()

    write_outputs(relink_rows, merge_rows, summary, output_dir=args.output_dir)


if __name__ == '__main__':
    main()
