"""Read-only near-duplicate-paper audit (2026-12-14). NO writes anywhere.

Production already enforces UNIQUE on lower(trim("DOI")) (uq_paper_doi_
normalized), on "Title", and on "NormalizedTitle" -- so every remaining
duplicate among ExcludedReason IS NULL papers is a NEAR-duplicate that
slipped past those exact-match constraints: a different DOI formatting,
a retyped title, a Scopus import and a Scholar scrape of the same work
(known example: PaperID 7494 (Scopus) and 7574 (Scholar), same
corrigendum notice -- see _is_distinct_record() below for why a
corrigendum/erratum/retraction pair like this one is still a legitimate
duplicate, while a corrigendum paired with the ORIGINAL article it
corrects is never one).

SCAN POPULATION: every ExcludedReason IS NULL paper, ANY AffiliationVerified
value (2026-12-14 BUG FIX -- see fetch_candidate_papers()'s docstring for
the full story: this used to also require AffiliationVerified=TRUE, which
silently hid one side of every real pair where that side wasn't yet
verified, missing 5 confirmed production pairs entirely). The "official
set" (AffiliationVerified=TRUE AND ExcludedReason IS NULL) is only used
for summary.json's IMPACT numbers (compute_summary()) -- pairs.csv/
related.csv/clusters.csv cover the full scan population. Run with
--self-check (no DB connection at all) to regression-test the 5 pairs
this bug fix addresses.

Candidate pairs are classified into four tiers, cheapest/most certain
first:

  A) same DOI after full normalization (doi_pipeline.normalize.normalize_
     doi() -- strips surrounding whitespace/quotes/brackets/braces/
     parens, the https://doi.org/ | dx.doi.org | "doi:" wrapper, trailing
     punctuation, lowercases; the same canonicalization production's
     uq_paper_doi_normalized constraint intends, per that function's own
     docstring) -- CERTAIN.

  A2) near-identical title (doi_pipeline.normalize.title_token_jaccard
     >= 0.95 -- a token SET comparison, so a title whose two halves are
     swapped scores no differently than an exact match; "token-set
     equality" is just the jaccard==1.0 case, already inside this
     threshold), same year +-1, NO author evidence required -- CERTAIN.
     Added 2026-12-14 (task 2b) after real near-duplicates were missed
     because their author-name formatting differed too much ACROSS
     scrape sources (Scholar vs Scopus vs OpenAlex) to pass the author-
     overlap gate Tiers B/C both still require -- a near-identical title
     is strong enough evidence on its own. Found via a dedicated title-
     token blocking index (build_title_token_index()), not the author-
     surname index, specifically so a pair with no usable author overlap
     can still be discovered at all.

  B) one side has a DOI, the other none (or neither has one), title token
     Jaccard >= 0.9, PubYear within 1, AND author overlap (doi_pipeline.
     identity_match.author_name_lists_overlap(), surname + first-initial)
     -- LIKELY.

  C) title Jaccard in [0.8, 0.9), or one (normalized) title is a prefix/
     suffix of the other (a subtitle difference), same year +-1, author
     overlap -- REVIEW.

A Tier B/C pair is reclassified out of "duplicate" entirely into a
separate RELATED bucket (related.csv, task 2c) when both sides have a
DOI, the two DOIs are DIFFERENT, and the two papers' venue class differs
(Conference vs Journal, via venue_class()/is_related_not_duplicate()) --
e.g. a conference paper later extended into a journal article. Tier A/A2
pairs are never reclassified this way. BOTH papers in a RELATED pair
still count toward the official set -- this is explicitly NOT a
duplicate-removal signal, just a separate, reviewable observation. Known
limitation (not special-cased, see is_related_not_duplicate()'s own
docstring): this mechanical rule cannot distinguish that shape from a
conference POSTER/abstract of a full journal paper, which IS still a
duplicate -- a human must confirm every related.csv row.

A paper whose normalized DOI's registrant prefix is a dataset/code
repository rather than a publisher (non_paper_filter.is_dataset_doi() --
10.17632 Mendeley Data, 10.5281 Zenodo; found via PaperID 7934,
"Replication Package for ...") is flagged to non_paper_flagged.csv and
excluded from the candidate pool entirely -- pairing a dataset against a
real paper is meaningless and would only produce noise.

Two pairs are NEVER candidates, regardless of tier, even though the
population this audit reads (ExcludedReason IS NULL) should already
exclude most of them -- defensive, per the task:
  - exactly one side's title matches the erratum/corrigendum/retraction/
    correction-notice pattern (_DISTINCT_RECORD_RE: non_paper_filter.
    TITLE_PATTERN_RE's errata/corrigenda AND correction-notice legs,
    plus "retraction", the same prefix set tools/dedup_papers.py's
    _DISTINCT_RECORD_PREFIXES already uses) and the other does not -- that
    is the "corrigendum paired with its original article" shape, never a
    duplicate. BOTH sides matching (the 7494/7574 shape: two copies of the
    SAME corrigendum notice) is fine and proceeds to normal tiering. The
    "correction" leg was added 2026-12-14 after PaperID 5451 (a bare
    "Correction:" notice) slipped past the original 3-prefix guard
    entirely and surfaced as an unresolved duplicate candidate against
    its own original article instead of being blocked outright.
  - exactly one side's VenueType (COALESCE(rp.VenueType, j.VenueType), the
    same precedence 20260617_views_prefer_paper_venuetype.sql established)
    is 'Preprint' and the other is not -- the "preprint paired with its
    published version" shape.

Author overlap always reads the FULL credited author list per paper --
every "Authors"."AuthorNameRaw" plus every "ExternalAuthors"."FullName" --
not just Al-Baha-linked co-authors; two external-only papers can still be
the same duplicate. The separate "SharedAlBahaAuthors" column in
pairs.csv is Al-Baha-linked ("Authors" JOIN "Users") authors ONLY, for a
human reviewer's benefit, via the same display-name chain audit_doi_
identity_network.py's fetch_target_papers() uses (analytics.display_name).

Outputs under reports/duplicate_audit_2026-12-14/ (or --output-dir):
  pairs.csv     one row per duplicate-candidate pair (Tier A/A2/B/C,
                excluding anything reclassified RELATED -- see above).
  related.csv   Tier B/C pairs reclassified RELATED (task 2c) -- NOT
                duplicates, both papers still count; needs human review
                (see is_related_not_duplicate()'s known limitation).
  non_paper_flagged.csv  official-set rows flagged as a dataset/code DOI
                (non_paper_filter.is_dataset_doi()) -- excluded from the
                candidate pool entirely, listed here for awareness.
  clusters.csv  transitive-closure groups over every pairs.csv pair via
                plain union-find -- NOT the order-invariant "Evidence-
                Based Equivalence Classes" design the phase-5 clustering
                research (reports/Litrix_Duplicate_Clustering_Final_
                Results.json) recommends for an actual merge executor;
                this is read-only detection, so a human reviews every
                multi-member cluster pair-by-pair in pairs.csv before
                trusting any cluster-level survivor pick -- see that
                design if a future apply script is built on this.
  summary.json  official-set impact: how many official papers are
                duplicates (every non-survivor across every pair/cluster),
                before/after totals, Q1-Q4/unranked quartile breakdown
                (paper_quartile()) overall and per department
                (department_for_paper(), same Works_In/Authors join
                analytics/stats.py's dept_papers CTE uses), before vs.
                after excluding them.

Scoped to ONE TenantID (default 1, Al-Baha -- see --tenant-id) throughout:
production's own official-set query (analytics/views.py) filters by
TenantID, and pairing candidates across tenants would be both meaningless
and a tenant-isolation bug.

Defensively cross-references "MergeApproval" (if that relation exists --
to_regclass() check, never assumed) to flag a pair/row already tracked
there; see the inventory note below on why this must stay defensive.

INVENTORY NOTE (2026-12-14, task step 1): analytics/duplicate_merge_
service.py + duplicate_merge_views.py are live and wired into analytics/
urls.py (/api/duplicates/candidates/, .../approvals/, ...) with a merged
Angular admin UI (frontend/src/app/pages/admin/duplicate-papers/) -- but
read-only detection only is safe to rely on. Every approve/reject/execute
endpoint reads/writes "MergeApproval". Its own creating migration
(analytics/migrations/sprint11_merge_approval.sql) documents itself as
never having been applied, and tests/fixtures/base_schema_from_dbml.sql
also says it is "deliberately NOT here" -- but BOTH of those are stale:
confirmed directly (to_regclass() + a live SELECT, 2026-12-14) that
"MergeApproval" exists RIGHT NOW in both production (reports/issn_
mapping_fk_inventory_2026-12-13_output.txt, a real production read, row
22: "MergeApproval_SurvivorPaperID_fkey") and litrix_mt_test (10 real
rows already there, dated 2026-11-13/14, covering every Status value --
PENDING/APPROVED/REJECTED/REVOKED/EXECUTED). It was applied directly at
some point, outside this tracked migration file, to both. Unlike the
ISSN_Mapping gap task B fixed, this is NOT a mirroring gap -- just two
stale docstrings; fetch_merge_approval_index() below still checks
to_regclass() defensively rather than assuming, since the fixture file's
own comment should not be trusted either way. tools/dedup_papers.py /
merge_plan_generator.py / merge_approval.py / merge_executor.py form a
separate, fully-built, mocked-cursor-only detection+approval+execution
CLI pipeline that -- per the inventory's reading of their own docstrings
-- has never been run end-to-end against a real database by that code
path specifically (distinct from the MergeApproval table itself having
real rows, which must have been written some other way, e.g. directly
via psycopg2 in a prior session/phase not captured in those docstrings).
Phase 2's planned ResearchPaper.ExcludedReason='duplicate' + DuplicateOf
PaperID design does not collide with any of this -- dedup_papers.py's own
merge path deletes the loser row outright rather than soft-excluding it,
a different and more conservative approach.

Usage (run from backend/; prints the resolved target host first):
    python audit_duplicate_papers.py --tenant-id 1
    python audit_duplicate_papers.py --local      # against local DB_* Postgres
    python audit_duplicate_papers.py --self-check # no DB at all, see above
"""
import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from itertools import combinations

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from litrix_db import db, guard_host, require_explicit_local, resolve_host, setup_utf8_stdout  # noqa: E402
from doi_pipeline.normalize import normalize_doi, normalize_title, title_token_jaccard, title_tokens  # noqa: E402
from doi_pipeline.identity_match import author_name_lists_overlap, split_author_list, parse_name_candidates  # noqa: E402
from analytics.display_name import decode_linked_user_display_names  # noqa: E402
from non_paper_filter import is_dataset_doi  # noqa: E402

setup_utf8_stdout()

OUTPUT_DIR = os.path.join('reports', 'duplicate_audit_2026-12-14')

QUARTILE_KEYS = ('Q1', 'Q2', 'Q3', 'Q4', 'unranked', 'other')

TITLE_JACCARD_SAME_TITLE_MIN = 0.95  # Tier A2 -- see classify_pair()
TITLE_JACCARD_TIER_B_MIN = 0.9
TITLE_JACCARD_TIER_C_MIN = 0.8
YEAR_DIFF_MAX = 1

# A title-token-index blocking bucket this large is too generic a word to
# usefully narrow candidates (a real >=0.95-Jaccard match needs almost
# every token shared, which a huge bucket can't deliver cheaply) -- skip
# it rather than pay O(bucket^2) on it. Not expected to trigger at this
# audit's ~1000-paper scale; a defensive cap, not a tuned value.
MAX_TITLE_BLOCK_BUCKET_SIZE = 40

# Same prefix set tools/dedup_papers.py's _DISTINCT_RECORD_PREFIXES uses
# (errata/corrigenda phrasing per non_paper_filter.TITLE_PATTERN_RE,
# "retraction" is that module's own addition since it is "a formally
# distinct record type with its own handling", per its docstring), PLUS
# non_paper_filter.TITLE_PATTERN_RE's own "Correction:"/"Correction
# to:"/"Publisher Correction"/"Author Correction" clause (added here
# 2026-12-14, after PaperID 5451 -- a bare "Correction:" notice -- slipped
# past this guard entirely and surfaced as an unresolved duplicate
# candidate against its original article instead of being blocked
# outright). Kept as a local copy (not an import of a private tools.
# dedup_papers name, nor of non_paper_filter.TITLE_PATTERN_RE itself,
# which also matches unrelated junk-row signals like "committee"/
# "editorial board" that have no "original article" to guard against here)
# since this module only needs the "notice about one other paper" subset.
_DISTINCT_RECORD_RE = re.compile(
    r'^\s*(?:corrigendum|erratum|retraction|'
    r'correction\s*(?:to\b|:)|publisher\s+correction\b|author\s+correction\b)',
    re.IGNORECASE,
)

PREFERRED_SOURCES = {'Scopus', 'OpenAlex'}


# ---------------------------------------------------------------------------
# Pure helpers -- no I/O.
# ---------------------------------------------------------------------------

def is_distinct_record(title):
    """True if `title` (trimmed) starts with 'corrigendum', 'erratum',
    'retraction', or one of non_paper_filter's own correction-notice
    phrasings ('Correction:'/'Correction to:'/'Publisher Correction'/
    'Author Correction') -- see _DISTINCT_RECORD_RE above."""
    if not title:
        return False
    return bool(_DISTINCT_RECORD_RE.match(title.strip()))


def quartile_bucket(q):
    """None (paper_quartile()'s real SQL NULL) -> 'unranked'; a known
    Q1-Q4 value passes through; anything else -> 'other'. Same convention
    as audit_venue_relink.py's own quartile_bucket()."""
    if q is None:
        return 'unranked'
    return q if q in ('Q1', 'Q2', 'Q3', 'Q4', 'unranked') else 'other'


def empty_quartile_breakdown():
    return {k: 0 for k in QUARTILE_KEYS}


def title_prefix_or_suffix(title_a, title_b):
    """True if one side's normalize_title() output is a non-trivial
    (>=15 char) prefix or suffix of the other's -- the "subtitle
    difference" shape Tier C allows as an alternative to the Jaccard
    band. The 15-char floor guards against two short, generic titles
    (e.g. both just "Introduction") trivially satisfying startswith."""
    na, nb = normalize_title(title_a), normalize_title(title_b)
    if len(na) < 15 or len(nb) < 15:
        return False
    if na == nb:
        return False  # exact match is Tier A/handled elsewhere, not a "difference"
    return na.startswith(nb) or nb.startswith(na) or na.endswith(nb) or nb.endswith(na)


def combined_author_names(paper):
    """Every standalone credited-author full-name string for one paper --
    "Authors"."AuthorNameRaw" pieces (via split_author_list(), since that
    column can hold a combined raw blob) plus "ExternalAuthors"."FullName"
    rows verbatim (already one person per row). Used for the author-
    overlap SIGNAL (every credited author); NOT the same list as the
    Al-Baha-linked-only display-name chain used for the SharedAlBahaAuthors
    report column."""
    names = list(split_author_list(paper['authors_raw_text']))
    if paper['external_authors_text']:
        names.extend(n.strip() for n in paper['external_authors_text'].split('|') if n.strip())
    return names


def shared_al_baha_authors(paper_a, paper_b):
    """Display names of Al-Baha-linked authors shared between two papers
    (same (initial, surname) key, via parse_name_candidates() -- the
    identity primitive author_name_lists_overlap() itself is built on),
    for a human reviewer's benefit. Returns a sorted, deduplicated list
    of display-name strings drawn from paper_a's own linked names."""
    names_a = paper_a['al_baha_display_names']
    keys_b = set()
    for n in paper_b['al_baha_display_names']:
        keys_b |= parse_name_candidates(n)
    shared = []
    seen = set()
    for n in names_a:
        keys_a = parse_name_candidates(n)
        if keys_a & keys_b and n not in seen:
            shared.append(n)
            seen.add(n)
    return sorted(shared)


def classify_pair(paper_a, paper_b):
    """(tier, evidence) for one candidate pair, or None if no tier's
    conditions are met. Tier 'A' (same DOI) and 'A2' (near-identical
    title) are checked first and short-circuit -- neither needs author
    evidence. 'A2' exists specifically because author evidence is often
    unreliable ACROSS scrape sources (different name-formatting between
    e.g. Scholar vs Scopus for the same real author), which was silently
    hiding genuine near-duplicates behind the author-overlap gate below
    (2026-12-14 recall fix, task 2b) -- title_token_jaccard() already
    operates on a token SET, so word-order differences (e.g. a title
    whose two halves are swapped) score no differently than an exact
    match; "token-set equality" is just the jaccard==1.0 case, already
    covered by the >=0.95 threshold, not a separate check. Callers must
    already have applied the corrigendum/preprint asymmetry guards (see
    module docstring) before calling this."""
    doi_a, doi_b = paper_a['norm_doi'], paper_b['norm_doi']
    if doi_a and doi_b and doi_a == doi_b:
        return 'A', f'same DOI after normalization ({doi_a})'

    year_a, year_b = paper_a['pub_year'], paper_b['pub_year']
    if year_a is not None and year_b is not None and abs(year_a - year_b) > YEAR_DIFF_MAX:
        return None

    jaccard = title_token_jaccard(paper_a['title'], paper_b['title'])

    if jaccard >= TITLE_JACCARD_SAME_TITLE_MIN:
        return 'A2', f'same title (title_jaccard={jaccard:.2f}), no author evidence required'

    names_a = combined_author_names(paper_a)
    names_b = combined_author_names(paper_b)
    if not author_name_lists_overlap(names_a, names_b):
        return None

    prefix_suffix = title_prefix_or_suffix(paper_a['title'], paper_b['title'])

    one_sided_doi = not (doi_a and doi_b)
    if one_sided_doi and jaccard >= TITLE_JACCARD_TIER_B_MIN:
        return 'B', f'title_jaccard={jaccard:.2f}, one side has a DOI, author overlap'

    if jaccard >= TITLE_JACCARD_TIER_C_MIN or prefix_suffix:
        reason = f'title_jaccard={jaccard:.2f}' if jaccard >= TITLE_JACCARD_TIER_C_MIN else 'title is a prefix/suffix of the other (subtitle)'
        return 'C', f'{reason}, year diff<=1, author overlap'

    return None


def venue_class(paper):
    """Coarse Conference / Journal / Other bucket from venue_type, for
    is_related_not_duplicate() below. 'Other' (Book/BookChapter/Preprint)
    deliberately never participates in the conference-vs-journal check --
    the task names that pair of venue kinds specifically."""
    vt = (paper['venue_type'] or '').strip().lower()
    if vt.startswith('conference'):
        return 'Conference'
    if vt in ('book', 'bookchapter', 'preprint'):
        return 'Other'
    return 'Journal'


def is_related_not_duplicate(paper_a, paper_b, tier):
    """True if a Tier B/C candidate is a conference-vs-journal 'related
    version' (2026-12-14, task 2c) rather than a genuine duplicate: both
    sides have a DOI, the two DOIs are DIFFERENT, and the two papers'
    venue_class() differs (Conference vs Journal). Tier A/A2 (certain
    same-DOI or near-identical-title matches) are never downgraded this
    way -- a same-DOI or same-title pair is a duplicate regardless of
    venue.

    KNOWN LIMITATION, deliberately not special-cased: this cannot tell
    apart a conference POSTER/abstract of a full journal paper (no new
    contribution -- still a duplicate; e.g. the reviewed ICDE-poster vs.
    TKDE-paper pair) from a genuinely extended version with new material
    at another venue (a real RELATED pair; e.g. the reviewed "improved
    version at another venue" pair) -- both have this exact shape. A
    human must confirm every related.csv row, same as every pairs.csv
    row already requires."""
    if tier not in ('B', 'C'):
        return False
    doi_a, doi_b = paper_a['norm_doi'], paper_b['norm_doi']
    if not (doi_a and doi_b and doi_a != doi_b):
        return False
    return {venue_class(paper_a), venue_class(paper_b)} == {'Conference', 'Journal'}


def pair_is_blocked(paper_a, paper_b):
    """True if this pair must NEVER be considered a candidate, regardless
    of tier -- see module docstring's two asymmetry guards."""
    dist_a = is_distinct_record(paper_a['title'])
    dist_b = is_distinct_record(paper_b['title'])
    if dist_a != dist_b:
        return True
    preprint_a = paper_a['venue_type'] == 'Preprint'
    preprint_b = paper_b['venue_type'] == 'Preprint'
    if preprint_a != preprint_b:
        return True
    return False


def survivor_score(paper):
    """Sort key for choose_survivor() -- higher wins, lexicographic tuple
    comparison: has DOI > AffiliationVerified TRUE > Source in {Scopus,
    OpenAlex} over Scholar > more citations > lower PaperID (negated so
    max() picks the LOWEST id on a full tie)."""
    return (
        1 if paper['doi'] else 0,
        1 if paper['affiliation_verified'] else 0,
        1 if paper['source'] in PREFERRED_SOURCES else 0,
        paper['citations'] or 0,
        -paper['paper_id'],
    )


def choose_survivor(papers):
    """The single best-ranked paper (by survivor_score()) among `papers`
    (a list of paper dicts, >=1)."""
    return max(papers, key=survivor_score)


class UnionFind:
    """Minimal union-find for clusters.csv's transitive-closure grouping.
    See module docstring for why this is explicitly NOT the order-
    invariant clustering design the phase-5 research recommends for an
    actual merge executor -- fine for read-only detection, reviewed
    pair-by-pair by a human before any action."""

    def __init__(self, items):
        self.parent = {i: i for i in items}

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self):
        out = defaultdict(list)
        for i in self.parent:
            out[self.find(i)].append(i)
        return list(out.values())


# ---------------------------------------------------------------------------
# DB I/O.
# ---------------------------------------------------------------------------

def fetch_candidate_papers(conn, tenant_id):
    """Every ExcludedReason IS NULL paper for one tenant -- ANY
    AffiliationVerified value (2026-12-14 BUG FIX: this previously also
    required AffiliationVerified=TRUE, which is the ORIGINAL task's own
    "ExcludedReason IS NULL papers" scope narrowed by mistake to the
    "official set" -- a duplicate pair only needs ONE side verified to
    matter, and in production every real missed pair the user reported
    (4740/7860, 4304/7765, 7788/8006, 6164/7948, 4226/4232) had at least
    one side with AffiliationVerified NULL or FALSE, so that side was
    silently never fetched at all and the pair could never be found no
    matter how good the classifier was. Confirmed via a reproducing
    fixture: with the old WHERE clause, pairs_count was 0 for exactly
    this reason. compute_summary() below restricts the "official set"
    IMPACT numbers to the AffiliationVerified=TRUE subset of this
    (now broader) population -- same split audit_retractions.py's own
    fetch_scan_population()/compute_summary() already use.) Every field
    classify_pair() and the report need. Same string_agg/chr() display-
    name-chain pattern audit_doi_identity_network.py's fetch_target_
    papers() uses."""
    sql = '''
        SELECT
            rp."PaperID", rp."Title", rp."DOI", rp."PubYear", rp."Source",
            rp."AffiliationVerified", rp."JournalID", j."JournalName",
            COALESCE(rp."VenueType", j."VenueType") AS venue_type,
            COALESCE((("RawData_Log" -> 'cited_by') ->> 'value')::integer,
                      ("RawData_Log" ->> 'cited_by_count')::integer, 0) AS citations,
            COALESCE((SELECT string_agg(DISTINCT a."AuthorNameRaw", ' | ')
                      FROM "Authors" a WHERE a."PaperID" = rp."PaperID"
                      AND a."AuthorNameRaw" IS NOT NULL AND a."AuthorNameRaw" <> ''), '')
                AS authors_raw_text,
            COALESCE((SELECT string_agg(DISTINCT ea."FullName", ' | ')
                      FROM "ExternalAuthors" ea WHERE ea."PaperID" = rp."PaperID"
                      AND ea."FullName" IS NOT NULL AND ea."FullName" <> ''), '')
                AS external_authors_text,
            COALESCE((SELECT string_agg(
                          DISTINCT COALESCE(u."ScholarDisplayName", '') || chr(31) ||
                                   COALESCE(u."FirstName", '') || chr(31) ||
                                   COALESCE(u."LastName", ''),
                          chr(30))
                      FROM "Authors" a2 JOIN "Users" u ON u."UserID" = a2."UserID"
                      WHERE a2."PaperID" = rp."PaperID"), '')
                AS linked_users_encoded
        FROM "ResearchPaper" rp
        LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
        WHERE rp."ExcludedReason" IS NULL
          AND rp."TenantID" = %s
        ORDER BY rp."PaperID"
    '''
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (tenant_id,))
        rows = cur.fetchall()

    papers = {}
    for r in rows:
        papers[r['PaperID']] = {
            'paper_id': r['PaperID'],
            'title': r['Title'],
            'doi': r['DOI'],
            'norm_doi': normalize_doi(r['DOI']),
            'pub_year': r['PubYear'],
            'source': r['Source'],
            'affiliation_verified': r['AffiliationVerified'],
            'journal_id': r['JournalID'],
            'journal_name': r['JournalName'],
            'venue_type': r['venue_type'],
            'citations': r['citations'],
            'authors_raw_text': r['authors_raw_text'],
            'external_authors_text': r['external_authors_text'],
            'al_baha_display_names': decode_linked_user_display_names(r['linked_users_encoded']),
            'quartile': None,
        }
    return papers


def fetch_paper_quartiles(conn, papers):
    """paper_quartile(JournalID, PubYear) for every distinct (JournalID,
    PubYear) pair among `papers` in ONE round trip (unnest over two
    parallel arrays), then fans the result back out onto every paper."""
    pairs = sorted({(p['journal_id'], p['pub_year']) for p in papers.values()
                     if p['journal_id'] is not None and p['pub_year'] is not None})
    if not pairs:
        return
    jids = [p[0] for p in pairs]
    years = [p[1] for p in pairs]
    with conn.cursor() as cur:
        cur.execute(
            'SELECT jid, py, paper_quartile(jid, py) '
            'FROM unnest(%s::int[], %s::int[]) AS t(jid, py)',
            (jids, years),
        )
        lookup = {(jid, py): q for jid, py, q in cur.fetchall()}
    for p in papers.values():
        p['quartile'] = lookup.get((p['journal_id'], p['pub_year']))


def fetch_departments_by_paper(conn, tenant_id):
    """PaperID -> set of DepartmentIDs, via the exact same Works_In/
    Authors/department_for_paper() join analytics/stats.py's dept_papers
    CTE and effective_quartile_audit.py's own fetch_departments_by_paper()
    use, scoped to this tenant."""
    cur = conn.cursor()
    cur.execute(
        '''
        SELECT DISTINCT a."PaperID", department_for_paper(w."DepartmentID", rp."PubYear") AS department_id
        FROM "Works_In" w
        JOIN "Authors" a ON a."UserID" = w."UserID"
        JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
        WHERE w."IsCurrentPosition" = TRUE
          AND rp."AffiliationVerified" = TRUE AND rp."ExcludedReason" IS NULL
          AND rp."TenantID" = %s
        ''',
        (tenant_id,),
    )
    out = {}
    for paper_id, dept_id in cur.fetchall():
        if dept_id is not None:
            out.setdefault(paper_id, set()).add(dept_id)
    cur.close()
    return out


def fetch_department_names(conn):
    cur = conn.cursor()
    cur.execute('SELECT "DepartmentID", "DepartmentName" FROM "Department"')
    out = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()
    return out


def fetch_merge_approval_index(conn, tenant_id):
    """{(min(PaperID), max(PaperID)): Status} for every "MergeApproval"
    row for this tenant -- checked via to_regclass() rather than assumed
    to exist, since that table's own migration docstring and the test
    fixture's comment both claim it was never applied anywhere, which is
    stale (see module docstring's inventory note: it demonstrably exists,
    with real rows, in both production and litrix_mt_test). Returns {} if
    the relation is absent, so this still degrades gracefully if it is
    ever actually dropped."""
    cur = conn.cursor()
    cur.execute('SELECT to_regclass(%s)', ('"MergeApproval"',))
    if cur.fetchone()[0] is None:
        cur.close()
        return {}
    cur.execute(
        'SELECT "SurvivorPaperID", "LoserPaperID", "Status" FROM "MergeApproval" '
        'WHERE "TenantID" = %s',
        (tenant_id,),
    )
    out = {}
    for survivor_id, loser_id, status in cur.fetchall():
        out[(min(survivor_id, loser_id), max(survivor_id, loser_id))] = status
    cur.close()
    return out


# ---------------------------------------------------------------------------
# Candidate generation.
# ---------------------------------------------------------------------------

def build_author_surname_index(papers):
    """surname -> set of PaperIDs, from every (initial, surname) pair of
    every credited author on every paper -- a blocking index: two papers
    are compared for Tier B/C evidence if they share at least one
    surname, which keeps this audit fast even at full official-set scale
    (no O(n^2) over the whole population)."""
    index = defaultdict(set)
    for p in papers.values():
        for name in combined_author_names(p):
            for _initial, surname in parse_name_candidates(name):
                if surname:
                    index[surname].add(p['paper_id'])
    return index


def build_title_token_index(papers):
    """token -> set of PaperIDs -- the "title-only" blocking index
    (2026-12-14, task 2b) that lets a near-identical-title (Tier A2)
    pair be found even when author evidence is missing or unreliable
    (different name-formatting between scrape sources), which is exactly
    why A2 must be reachable WITHOUT going through the author-surname
    index above -- if it only used that index, a pair whose author
    overlap check genuinely fails would never even reach classify_pair()
    to be considered for A2 in the first place."""
    index = defaultdict(set)
    for p in papers.values():
        for tok in title_tokens(p['title']):
            index[tok].add(p['paper_id'])
    return index


def find_candidate_pairs(papers):
    """Every (PaperID, PaperID) pair worth evidence-checking, deduplicated
    across three blocking passes: an exact normalized-DOI group (Tier A),
    a shared title token (Tier A2 reachability), and a shared author
    surname (Tier B/C). Blocked pairs (see pair_is_blocked()) are never
    classified. Returns (duplicate_pairs, related_pairs) -- a classified
    pair is routed to `related_pairs` instead of `duplicate_pairs` when
    is_related_not_duplicate() says so (task 2c); both are lists of
    (paper_id_a, paper_id_b, tier, evidence)."""
    seen_pairs = set()
    duplicate_pairs = []
    related_pairs = []

    def consider(a, b):
        key = (a, b)
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        pa, pb = papers[a], papers[b]
        if pair_is_blocked(pa, pb):
            return
        classified = classify_pair(pa, pb)
        if not classified:
            return
        tier, evidence = classified
        if is_related_not_duplicate(pa, pb, tier):
            related_pairs.append((a, b, tier, evidence))
        else:
            duplicate_pairs.append((a, b, tier, evidence))

    doi_groups = defaultdict(list)
    for p in papers.values():
        if p['norm_doi']:
            doi_groups[p['norm_doi']].append(p['paper_id'])
    for group in doi_groups.values():
        if len(group) < 2:
            continue
        for a, b in combinations(sorted(group), 2):
            consider(a, b)

    title_index = build_title_token_index(papers)
    for pids in title_index.values():
        if len(pids) < 2:
            continue
        if len(pids) > MAX_TITLE_BLOCK_BUCKET_SIZE:
            print(f'  (skipping an oversized title-token bucket of {len(pids)} papers -- too generic a word to block on)')
            continue
        for a, b in combinations(sorted(pids), 2):
            consider(a, b)

    surname_index = build_author_surname_index(papers)
    for pids in surname_index.values():
        if len(pids) < 2:
            continue
        for a, b in combinations(sorted(pids), 2):
            consider(a, b)

    return duplicate_pairs, related_pairs


# ---------------------------------------------------------------------------
# Summary / output.
# ---------------------------------------------------------------------------

def compute_summary(papers, pairs, departments_by_paper, department_names):
    """Official-set impact. `papers` is now the FULL ExcludedReason IS
    NULL scan population (2026-12-14 bug fix, see fetch_candidate_
    papers()), not just the official set -- so the official-set numbers
    here are restricted to the AffiliationVerified=TRUE subset of it,
    same split audit_retractions.py's own compute_summary() uses. Every
    non-survivor across every candidate pair's two-member group is a
    'duplicate' for this report (pairs.csv's own ProposedSurvivorPaperID
    decides per pair; a paper that loses in ANY pair it's part of is
    removed) -- `losers` is computed over the WHOLE scan population
    (a pair can have one official and one non-official side), while the
    Q1-Q4/before-after/by-department breakdown only ever counts official
    papers, matching "how many OFFICIAL papers are duplicates"."""
    losers = set()
    for a, b, _tier, _evidence in pairs:
        survivor = choose_survivor([papers[a], papers[b]])
        loser_id = b if survivor['paper_id'] == a else a
        losers.add(loser_id)

    def breakdown(paper_ids):
        out = empty_quartile_breakdown()
        for pid in paper_ids:
            out[quartile_bucket(papers[pid]['quartile'])] += 1
        return out

    official_ids = {pid for pid, p in papers.items() if p['affiliation_verified']}
    official_losers = official_ids & losers
    surviving_ids = official_ids - official_losers

    by_department = {}
    dept_ids = set()
    for pid in official_ids:
        dept_ids |= departments_by_paper.get(pid, set())
    for dept_id in sorted(dept_ids):
        before_ids = {pid for pid in official_ids if dept_id in departments_by_paper.get(pid, set())}
        after_ids = before_ids - official_losers
        by_department[department_names.get(dept_id, f'Department #{dept_id}')] = {
            'before': breakdown(before_ids),
            'after': breakdown(after_ids),
        }

    tier_counts = defaultdict(int)
    for _a, _b, tier, _evidence in pairs:
        tier_counts[tier] += 1

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'scan_population_total': len(papers),
        'official_set_total_before': len(official_ids),
        'duplicate_papers_removed': len(official_losers),
        'official_set_total_after': len(surviving_ids),
        'quartile_before': breakdown(official_ids),
        'quartile_after': breakdown(surviving_ids),
        'by_department': by_department,
        'pairs_count': len(pairs),
        'counts_per_tier': dict(tier_counts),
        'loser_paper_ids': sorted(losers),
        'official_duplicate_paper_ids': sorted(official_losers),
    }


def _self_check_paper(paper_id, title, doi, pub_year, affiliation_verified):
    """Minimal paper dict, same shape fetch_candidate_papers() produces,
    for run_self_check() below -- no DB, no network."""
    return {
        'paper_id': paper_id, 'title': title, 'doi': doi, 'norm_doi': normalize_doi(doi),
        'pub_year': pub_year, 'source': None, 'affiliation_verified': affiliation_verified,
        'journal_id': None, 'journal_name': None, 'venue_type': None, 'citations': 0,
        'authors_raw_text': '', 'external_authors_text': '', 'al_baha_display_names': [],
        'quartile': None,
    }


# Five real production pairs (2026-12-14) that the ORIGINAL AffiliationVerified
# =TRUE population filter silently hid entirely (at least one side of each had
# AffiliationVerified NULL or FALSE, so it was never even fetched) -- see
# fetch_candidate_papers()'s docstring. Reproduced here with a mix of the
# exact AffiliationVerified combinations reported (TRUE+NULL, FALSE+FALSE)
# as a permanent regression guard: this exact shape of bug (a population
# filter silently excluding one side of a real pair) must never recur
# undetected. Expected tier is 'A' when the DOIs normalize identically,
# 'A2' when the titles are near-identical but the DOIs differ or are absent.
SELF_CHECK_PAIRS = [
    ('4740/7860 (IEEE Access, braces-wrapped DOI)',
     _self_check_paper(4740, 'A Secure Data Aggregation Scheme for IEEE Access Networks',
                        '10.1109/access.2020.3009169', 2020, True),
     _self_check_paper(7860, 'A Secure Data Aggregation Scheme for IEEE Access Networks',
                        '{10.1109/access.2020.3009169}', 2020, None),
     'A'),
    ('4304/7765 (EECSI, v1 vs 1 DOI typo variant)',
     _self_check_paper(4304, 'Fuzzy Based Load Balancing for EECSI Networks',
                        '10.11591/eecsi.v1.356', 2019, False),
     _self_check_paper(7765, 'Fuzzy Based Load Balancing for EECSI Networks',
                        '10.11591/eecsi.1.356', 2019, False),
     'A2'),
    ('7788/8006 (identical title, no DOI)',
     _self_check_paper(7788, 'Deep Reinforcement Learning for Traffic Signal Control',
                        None, 2021, True),
     _self_check_paper(8006, 'Deep Reinforcement Learning for Traffic Signal Control',
                        None, 2021, None),
     'A2'),
    ('6164/7948 (identical title, case differs)',
     _self_check_paper(6164, 'blockchain based supply chain management system',
                        None, 2020, False),
     _self_check_paper(7948, 'Blockchain Based Supply Chain Management System',
                        None, 2020, False),
     'A2'),
    ('4226/4232 (title halves swapped)',
     _self_check_paper(4226, 'Energy Aware Scheduling: A Cloud Computing Perspective',
                        None, 2021, True),
     _self_check_paper(4232, 'A Cloud Computing Perspective: Energy Aware Scheduling',
                        None, 2021, None),
     'A2'),
]


def run_self_check():
    """Pure (no DB, no network) regression guard for the 5 real pairs
    named above. Prints PASS/FAIL per pair and returns True only if
    every one was found with its expected tier. Does NOT validate the
    SQL population filter itself (fetch_candidate_papers()'s WHERE
    clause) -- that was verified interactively against litrix_mt_test
    with a disposable fixture using these same shapes, never committed
    as a DB test here, same convention this module's own test file
    documents for every other DB-touching function."""
    all_passed = True
    for label, pa, pb, expected_tier in SELF_CHECK_PAIRS:
        papers = {pa['paper_id']: pa, pb['paper_id']: pb}
        pairs, related = find_candidate_pairs(papers)
        found = None
        for a, b, tier, evidence in pairs + related:
            if {a, b} == {pa['paper_id'], pb['paper_id']}:
                found = (tier, evidence)
                break
        ok = found is not None and found[0] == expected_tier
        all_passed = all_passed and ok
        status = 'PASS' if ok else 'FAIL'
        if found:
            print(f'[{status}] {label}: tier={found[0]} (expected {expected_tier}) -- {found[1]}')
        else:
            print(f'[{status}] {label}: NOT FOUND (expected tier {expected_tier})')
    print(f'\nSelf-check: {"ALL PASSED" if all_passed else "FAILURES FOUND"}')
    return all_passed


def write_outputs(papers, pairs, related_pairs, non_paper_flagged, summary,
                   merge_approval_index, output_dir):
    os.makedirs(output_dir, exist_ok=True)

    pair_rows = []
    for a, b, tier, evidence in pairs:
        pa, pb = papers[a], papers[b]
        survivor = choose_survivor([pa, pb])
        loser = pb if survivor['paper_id'] == a else pa
        key = (min(a, b), max(a, b))
        pair_rows.append({
            'PaperID_A': pa['paper_id'], 'PaperID_B': pb['paper_id'],
            'Title_A': pa['title'], 'Title_B': pb['title'],
            'DOI_A': pa['doi'] or '', 'DOI_B': pb['doi'] or '',
            'PubYear_A': pa['pub_year'], 'PubYear_B': pb['pub_year'],
            'Source_A': pa['source'] or '', 'Source_B': pb['source'] or '',
            'AffiliationVerified_A': pa['affiliation_verified'],
            'AffiliationVerified_B': pb['affiliation_verified'],
            'Journal_A': pa['journal_name'] or '', 'Quartile_A': pa['quartile'] or 'unranked',
            'Journal_B': pb['journal_name'] or '', 'Quartile_B': pb['quartile'] or 'unranked',
            'SharedAlBahaAuthors': '; '.join(shared_al_baha_authors(pa, pb)),
            'Tier': tier, 'Evidence': evidence,
            'ProposedSurvivorPaperID': survivor['paper_id'],
            'ProposedLoserPaperID': loser['paper_id'],
            'AlreadyInMergeApproval': merge_approval_index.get(key, ''),
        })

    with open(os.path.join(output_dir, 'pairs.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = list(pair_rows[0].keys()) if pair_rows else [
            'PaperID_A', 'PaperID_B', 'Title_A', 'Title_B', 'DOI_A', 'DOI_B',
            'PubYear_A', 'PubYear_B', 'Source_A', 'Source_B',
            'AffiliationVerified_A', 'AffiliationVerified_B',
            'Journal_A', 'Quartile_A', 'Journal_B', 'Quartile_B',
            'SharedAlBahaAuthors', 'Tier', 'Evidence',
            'ProposedSurvivorPaperID', 'ProposedLoserPaperID', 'AlreadyInMergeApproval',
        ]
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(pair_rows)

    uf = UnionFind(papers.keys())
    for a, b, _tier, _evidence in pairs:
        uf.union(a, b)
    clusters = [g for g in uf.groups() if len(g) > 1]

    cluster_rows = []
    pair_tiers_by_cluster_member = defaultdict(set)
    for a, b, tier, _evidence in pairs:
        pair_tiers_by_cluster_member[a].add(tier)
        pair_tiers_by_cluster_member[b].add(tier)

    for i, group in enumerate(sorted(clusters, key=lambda g: min(g)), start=1):
        group_papers = [papers[pid] for pid in group]
        survivor = choose_survivor(group_papers)
        losers = sorted(pid for pid in group if pid != survivor['paper_id'])
        tiers = sorted({t for pid in group for t in pair_tiers_by_cluster_member.get(pid, set())})
        cluster_rows.append({
            'ClusterID': i,
            'PaperIDs': ';'.join(str(pid) for pid in sorted(group)),
            'ClusterSize': len(group),
            'TiersInvolved': ';'.join(tiers),
            'ProposedSurvivorPaperID': survivor['paper_id'],
            'ProposedLoserPaperIDs': ';'.join(str(pid) for pid in losers),
        })

    with open(os.path.join(output_dir, 'clusters.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = ['ClusterID', 'PaperIDs', 'ClusterSize', 'TiersInvolved',
                      'ProposedSurvivorPaperID', 'ProposedLoserPaperIDs']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(cluster_rows)

    with open(os.path.join(output_dir, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    related_rows = []
    for a, b, tier, evidence in related_pairs:
        pa, pb = papers[a], papers[b]
        related_rows.append({
            'PaperID_A': pa['paper_id'], 'PaperID_B': pb['paper_id'],
            'Title_A': pa['title'], 'Title_B': pb['title'],
            'DOI_A': pa['doi'] or '', 'DOI_B': pb['doi'] or '',
            'PubYear_A': pa['pub_year'], 'PubYear_B': pb['pub_year'],
            'VenueClass_A': venue_class(pa), 'VenueClass_B': venue_class(pb),
            'Journal_A': pa['journal_name'] or '', 'Journal_B': pb['journal_name'] or '',
            'SharedAlBahaAuthors': '; '.join(shared_al_baha_authors(pa, pb)),
            'Tier': tier, 'Evidence': evidence,
            'Note': ('Different DOIs, different venue class (Conference vs Journal), '
                     'similar titles -- review manually: may be a genuinely different/'
                     'extended version (RELATED, both count) or a poster/abstract-only '
                     'duplicate of the other (confirm against content, not just venue).'),
        })
    with open(os.path.join(output_dir, 'related.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = [
            'PaperID_A', 'PaperID_B', 'Title_A', 'Title_B', 'DOI_A', 'DOI_B',
            'PubYear_A', 'PubYear_B', 'VenueClass_A', 'VenueClass_B',
            'Journal_A', 'Journal_B', 'SharedAlBahaAuthors', 'Tier', 'Evidence', 'Note',
        ]
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(related_rows)

    non_paper_rows = [{
        'PaperID': p['paper_id'], 'DOI': p['doi'] or '', 'Title': p['title'],
        'AffiliationVerified': p['affiliation_verified'],
        'Reason': f'dataset_doi_prefix:{p["norm_doi"].split("/")[0]}',
    } for p in non_paper_flagged]
    with open(os.path.join(output_dir, 'non_paper_flagged.csv'), 'w', newline='', encoding='utf-8') as f:
        fieldnames = ['PaperID', 'DOI', 'Title', 'AffiliationVerified', 'Reason']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(non_paper_rows)

    print(f'pairs.csv: {len(pair_rows)} rows')
    print(f'related.csv: {len(related_rows)} rows')
    print(f'non_paper_flagged.csv: {len(non_paper_rows)} rows')
    print(f'clusters.csv: {len(cluster_rows)} clusters (of {sum(len(g) for g in clusters)} papers)')
    print(f'summary.json: {json.dumps(summary, indent=2, ensure_ascii=False, default=str)}')
    print(f'\nAll written under {output_dir}/')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--tenant-id', type=int, default=1,
                     help='TenantID to audit (default: 1, Al-Baha University).')
    ap.add_argument('--output-dir', default=OUTPUT_DIR,
                     help=f'Where to write pairs.csv/clusters.csv/summary.json (default: {OUTPUT_DIR}).')
    ap.add_argument('--local', action='store_true',
                     help='Allow running against local DB_* Postgres when DATABASE_URL is empty.')
    ap.add_argument('--self-check', action='store_true',
                     help='Run the pure in-memory regression check for the 5 known-missed '
                          'production pairs (2026-12-14) and exit -- no DB connection at all.')
    args = ap.parse_args()

    if args.self_check:
        sys.exit(0 if run_self_check() else 1)

    require_explicit_local(args.local)

    database_url = os.environ.get('DATABASE_URL')
    if database_url:
        guard_host(resolve_host(database_url))

    try:
        conn = db() if not database_url else psycopg2.connect(dsn=database_url, connect_timeout=15)
        conn.set_session(readonly=True)
    except Exception as e:
        print(f'ERROR: could not connect: {e}')
        sys.exit(1)

    try:
        print(f'Auditing TenantID={args.tenant_id} ...')
        papers = fetch_candidate_papers(conn, args.tenant_id)
        print(f'Scan population (ExcludedReason IS NULL, any AffiliationVerified): {len(papers)} papers')
        fetch_paper_quartiles(conn, papers)
        departments_by_paper = fetch_departments_by_paper(conn, args.tenant_id)
        department_names = fetch_department_names(conn)
        merge_approval_index = fetch_merge_approval_index(conn, args.tenant_id)
        if merge_approval_index:
            print(f'"MergeApproval" exists and has {len(merge_approval_index)} row(s) for this tenant.')
    finally:
        conn.close()

    non_paper_flagged = [p for p in papers.values() if is_dataset_doi(p['norm_doi'])]
    if non_paper_flagged:
        print(f'Flagged as dataset DOIs (excluded from pairing): {len(non_paper_flagged)} paper(s)')
    non_paper_ids = {p['paper_id'] for p in non_paper_flagged}
    candidate_papers = {pid: p for pid, p in papers.items() if pid not in non_paper_ids}

    pairs, related_pairs = find_candidate_pairs(candidate_papers)
    print(f'Candidate duplicate pairs found: {len(pairs)}')
    print(f'Related (conference-vs-journal, not duplicate) pairs found: {len(related_pairs)}')

    summary = compute_summary(papers, pairs, departments_by_paper, department_names)
    write_outputs(papers, pairs, related_pairs, non_paper_flagged, summary,
                  merge_approval_index, output_dir=args.output_dir)


if __name__ == '__main__':
    main()
