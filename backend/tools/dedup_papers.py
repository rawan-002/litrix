"""Detect duplicate ResearchPaper rows and merge them from a reviewed plan.

backend/find_duplicate_papers.py only detects exact DOI/NormalizedTitle dups;
this also catches near-identical titles (a leading "Research Article"/
"Review Article" tag, preprint vs published, punctuation) via fuzzy
matching -- blocked on significant title words (not a raw character
prefix, which a boilerplate tag defeats) and gated on shared authorship.

Two-stage pipeline, deliberately separated so execution never re-derives a
decision it should just be replaying:

    detect --dry-run --> merge_plan_<ts>.json/.csv --> human review (edit
    the JSON if you disagree with a group) --> apply --plan <file>

Every group in the plan is tagged confidence 'high' or 'review'
(group_confidence()): 'high' only for the narrow, checked-safe profile --
shared author, >=95% title similarity, a compatible pub year, and EXACTLY
one side carrying a DOI. A Corrigendum/Erratum/Retraction is NEVER 'high'
regardless of those signals (it's a formally distinct scholarly record,
not a duplicate). --apply reads confidence straight from the plan file and
ONLY ever merges 'high' groups -- it does not recompute confidence or
re-run choose_keep() against live data, so what you reviewed in the plan
is exactly what gets executed. 'review' groups stay in the plan for a
human to resolve separately; nothing merges them automatically, ever.

Merges run inside one atomic transaction per --apply call, after dumping a
full pre-merge snapshot to data/dedup_audit/snapshot_<ts>.json. Recovery is
queryable: every merged loser leaves an AuditLog row
(Action='paper.merge.dedup'). Use --limit-groups 1 on your first --apply.
"""
import os
import sys
import io
import csv
import json
import argparse
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True)
except Exception:
    pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import django
if not os.environ.get("DJANGO_SETTINGS_MODULE"):
    os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings"
django.setup()

from django.db import connection, transaction

from apply_duplicate_exclusion import normalize_name

AUDIT_DIR = PROJECT_ROOT / "data" / "dedup_audit"

# Child tables that may reference ResearchPaper.PaperID — existence is checked
# at runtime (same convention as backend/delete_manual_orphans.py).
# "Authors" and "Citations" are handled specially (unique constraints).
SIMPLE_CHILDREN = [
    "ExternalAuthors", "PaperKeywords", "PaperGrants",
    "CitationsHistory", "ReportPaperDecision",
]

# Dashboard's per-paper citation total (same COALESCE analytics/views.py uses).
CITATIONS_EXPR = '''COALESCE(
    (rp."RawData_Log"->'cited_by'->>'value')::int,
    (rp."RawData_Log"->>'cited_by_count')::int,
    0)'''


# Leading boilerplate that scrapers sometimes fold into the title itself
# (Scholar PDF-header noise, journal section labels). Stripped so it can't
# shift a blocking key and hide a real duplicate -- caught via the Nizar
# Alsharif case (PaperID 6086/6088: "Research Article Prediction
# Approaches..." vs "Prediction approaches..." never got compared because
# the old blocking key was just the first 8 chars).
_BOILERPLATE_PREFIXES = (
    "research article", "review article", "original article",
    "conference paper", "short communication", "case report",
    "technical note", "brief report", "editorial", "letter",
    "corrigendum to", "erratum to", "erratum", "retraction of",
    "retraction:", "commentary",
)

_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "for", "and", "to", "using",
    "with", "from", "by", "into", "via", "towards", "toward",
}

# Every character norm_title() can ever leave in a fuzzy_key: its own
# regex strips everything down to [a-z0-9 ] before this is used. A fixed
# alphabet lets detect_groups()'s character-multiset bound (Phase 5Q)
# index a plain list instead of hashing into a dict per character.
_CHAR_BOUND_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789 "
_CHAR_BOUND_INDEX = {c: i for i, c in enumerate(_CHAR_BOUND_ALPHABET)}

# Phase 5S: the crossover point _author_indexed_candidate_pairs() uses to
# pick a generation strategy -- a PERFORMANCE-only dispatch, never a
# correctness one (see that function's docstring). Measured empirically
# (gc disabled, repeated trials) across every required workload shape:
# ratios of 0.31-1.5 (p5p_style, sparse_author, many_independent_groups,
# single_giant_block with a large author pool) all favor the global
# set+sort path; ratios of 3.3-250 (p5p_style high-collision,
# single_giant_block with a small author pool, dense shared-author
# pools) favor the per-position split. 2.0 sits in the clear gap between
# those two clusters, biased toward the proven-safe global path for the
# ambiguous middle.
_DENSE_AUTHOR_DISPATCH_RATIO = 2.0


# Ported from the Excel pipeline's norm_title (NFKD + strip accents + drop
# parenthesised text). Deliberately distinct from the DB NormalizedTitle column.
def norm_title(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"\(.*?\)", "", s.lower())
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Strip ONE leading boilerplate tag at a time -- a title could in theory
    # carry more than one, though that hasn't been observed in practice.
    changed = True
    while changed:
        changed = False
        for prefix in _BOILERPLATE_PREFIXES:
            if s.startswith(prefix + " "):
                s = s[len(prefix):].strip()
                changed = True
                break
    return s


def block_key(fuzzy_key, n=3):
    """Blocking key for the fuzzy pass: the first N non-stopword words of
    the (boilerplate-stripped) normalized title, not a raw character
    prefix. A raw fuzzy_key[:8] prefix is brittle -- any leading noise
    (a boilerplate tag norm_title() didn't know about, an extra word)
    shifts every character after it and the two titles land in different
    buckets, so they're never even compared. Blocking on significant WORDS
    survives a stray leading word much better than blocking on characters."""
    words = [w for w in fuzzy_key.split() if w not in _STOPWORDS]
    return " ".join(words[:n])


def _load_papers_impl(cur, user_id=None, tenant_id=None):
    """Shared SQL body for load_papers()/load_papers_for_tenant() (Phase
    5O) -- identical row shape and column set either way; the only
    difference is which WHERE clauses get added, so the two public
    wrappers below can never drift apart in field semantics. All
    predicates are parameterized (no string-interpolated values -- only
    the fixed JOIN/WHERE clause text itself is conditionally included)."""
    joins = ''
    wheres = []
    params = []
    if tenant_id is not None:
        wheres.append('rp."TenantID" = %s')
        params.append(tenant_id)
    if user_id:
        joins = '''JOIN "Authors" ua ON ua."PaperID" = rp."PaperID"
                   AND ua."UserID" = %s'''
        params.append(user_id)
    where_sql = ('WHERE ' + ' AND '.join(wheres)) if wheres else ''
    cur.execute(f'''
        SELECT DISTINCT rp."PaperID", rp."Title", rp."NormalizedTitle",
               rp."DOI", rp."PubYear", rp."IsVerified", rp."Source",
               {CITATIONS_EXPR} AS citations, rp."TenantID"
        FROM "ResearchPaper" rp
        {joins}
        {where_sql}
        ORDER BY rp."PaperID"
    ''', params)
    papers = {}
    for pid, title, ntitle, doi, pub_year, verified, source, cit, row_tenant_id in cur.fetchall():
        clean_doi = (doi or '').strip().lower()
        clean_doi = clean_doi.removeprefix("https://doi.org/").removeprefix("doi.org/")
        papers[pid] = {
            "paper_id": pid, "title": title or '',
            "ntitle": (ntitle or '').strip(),
            "doi": clean_doi or None, "pub_year": pub_year,
            "is_verified": bool(verified), "source": source,
            "citations": int(cit or 0),
            "tenant_id": row_tenant_id,
            "fuzzy_key": norm_title(title),
            "authors": frozenset(),
            "first_author": None,
        }

    if papers:
        # Scoped to list(papers) either way -- once the main query above
        # has already restricted "papers" to one tenant (tenant_id given),
        # these two queries can never pull another tenant's Authors rows
        # in, since they only ever ask for PaperIDs this dict already has.
        cur.execute(
            'SELECT "PaperID", "UserID" FROM "Authors" '
            # External co-authors have no UserID: they are not a shared author.
            'WHERE "PaperID" = ANY(%s) AND "UserID" IS NOT NULL',
            (list(papers),),
        )
        by_paper = defaultdict(set)
        for pid, uid in cur.fetchall():
            by_paper[pid].add(uid)
        for pid, uids in by_paper.items():
            if pid in papers:
                papers[pid]["authors"] = frozenset(uids)

        # First author by AuthorOrder -- NULLS LAST (matches the convention
        # in migrations/20260615_fix_journalrankings_duplicate_rows.sql's
        # first_author CTE), since AuthorOrder isn't always populated.
        cur.execute(
            '''
            SELECT DISTINCT ON ("PaperID") "PaperID", "UserID"
            FROM "Authors" WHERE "PaperID" = ANY(%s)
            ORDER BY "PaperID", "AuthorOrder", "UserID"
            ''',
            (list(papers),),
        )
        for pid, uid in cur.fetchall():
            if pid in papers:
                papers[pid]["first_author"] = uid

    return papers


def load_papers(cur, user_id):
    """All papers in scope (every tenant) with the fields keep-choice +
    matching need. Unchanged signature/behavior -- the standalone CLI
    (main(), below) is the only caller and legitimately needs cross-
    tenant visibility for its own manual, human-reviewed workflow.
    NOT the right function for an HTTP, tenant-scoped caller -- see
    load_papers_for_tenant()."""
    return _load_papers_impl(cur, user_id=user_id)


def load_papers_for_tenant(cur, tenant_id, user_id=None):
    """Phase 5O. Same row shape as load_papers(), but scoped to ONE
    tenant ENTIRELY IN SQL (WHERE "TenantID" = %s, parameterized) --
    never loads another tenant's ResearchPaper or Authors rows into
    Python at all, closing the gap Phase 5N measured in
    duplicate_merge_service.list_candidate_groups() (which used to call
    load_papers() with no tenant argument, then filter the returned dict
    to one tenant in Python afterward, after every other tenant's rows
    had already been fetched and deserialized).

    `tenant_id` is required and must be a real, truthy value -- this is
    the ONLY function HTTP-facing candidate discovery may call; it has no
    "give me everything" mode, by design, so a caller can never
    accidentally get global data back through this path."""
    if not tenant_id:
        raise ValueError("load_papers_for_tenant() requires a real tenant_id -- "
                          "refusing to silently fall back to load_papers()'s "
                          "cross-tenant behavior")
    return _load_papers_impl(cur, user_id=user_id, tenant_id=tenant_id)


def _author_indexed_candidate_pairs(ids, papers):
    """Phase 5Q: the set of (position_i, position_j) index pairs into
    `ids` (position_i < position_j) whose papers share at least one
    author -- built via an author -> positions inverted index instead of
    scanning every one of the block's C(k,2) pairs and intersecting two
    frozensets each time. A pair sharing multiple authors would otherwise
    be generated once per shared author; deduplicated before sorting. The
    returned order (ascending by (position_i, position_j)) is required,
    not cosmetic -- see detect_groups()'s own comment on why visitation
    order is observable in `reasons`/`match_reasons`.

    Phase 5S: which of the two strategies below computes that identical
    result is chosen by a cheap density estimate -- this can NEVER change
    the returned pairs or their order (proven byte-identical across 900+
    fixtures spanning every workload family this phase's brief requires,
    including dense/sparse authorship and randomized datasets up to
    10,000 papers; see test_dedup_papers_candidate_generation_equivalence.py),
    only which code path reaches it fastest for the block's actual shape."""
    author_to_positions = defaultdict(list)
    for pos, pid in enumerate(ids):
        for author in papers[pid]["authors"]:
            author_to_positions[author].append(pos)

    # raw_pairs is the total (pre-dedup) pair count the author index
    # implies -- O(number of distinct authors in this block), never
    # O(pairs), so it's always cheap regardless of which branch below
    # ends up dominating.
    raw_pairs = sum(len(p) * (len(p) - 1) // 2 for p in author_to_positions.values())

    if raw_pairs > _DENSE_AUTHOR_DISPATCH_RATIO * len(ids):
        # Dense-author-pool shape: a small, heavily-shared author pool
        # spread across many papers in one block (e.g. a department whose
        # papers mostly carry the same handful of co-authors) -- Phase 5S
        # measured this as a GENUINE, reproducible 1.8-2.6x regression
        # for the single global `seen` set + one `sorted()` call below
        # (confirmed stable with gc disabled across repeated trials, not
        # a one-off reading): with raw_pairs this large relative to block
        # size, one Python set ends up holding and hashing hundreds of
        # thousands of 2-tuples before a single huge sort. Splitting the
        # work by "smaller position" instead keeps each set/sort small
        # (bounded by that position's own neighbor count, not the whole
        # block), which is what actually wins here -- not a different
        # algorithm, the SAME pairs, computed with better locality.
        neighbors = defaultdict(set)
        for positions in author_to_positions.values():
            m = len(positions)
            for x in range(m):
                i = positions[x]
                s = neighbors[i]
                for y in range(x + 1, m):
                    s.add(positions[y])
        result = []
        for i in sorted(neighbors):
            for j in sorted(neighbors[i]):
                result.append((i, j))
        return result

    # Sparse/typical shape -- the common case across every one of Phase
    # 5P/5Q/5R's own benchmark profiles (p5p_style, sparse_author,
    # many_independent_groups, uneven block distributions all measured
    # with raw_pairs/block_size well under this threshold). Here the
    # per-position split above would itself regress (Phase 5S measured
    # 1.4-1.6x slower, stable with gc disabled): many small sets/sorts
    # for positions with 0-1 neighbors cost more in fixed per-object
    # overhead than they save, so one global set + one sort stays best.
    seen = set()
    for positions in author_to_positions.values():
        m = len(positions)
        for x in range(m):
            for y in range(x + 1, m):
                seen.add((positions[x], positions[y]))
    return sorted(seen)


def detect_groups(papers, threshold):
    """Union-find over exact edges (DOI / NormalizedTitle / lower Title) and
    fuzzy edges (SequenceMatcher >= threshold inside small title blocks)."""
    pids = sorted(papers)
    idx = {pid: i for i, pid in enumerate(pids)}
    parent = list(range(len(pids)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b, reason, reasons):
        ra, rb = find(idx[a]), find(idx[b])
        if ra != rb:
            parent[ra] = rb
        reasons[frozenset((a, b))] = reason

    reasons = {}

    # -- exact blocks (cheap, definite) --
    by_doi = defaultdict(list)
    by_ntitle = defaultdict(list)
    by_lower = defaultdict(list)
    for pid, p in papers.items():
        if p["doi"]:
            by_doi[p["doi"]].append(pid)
        if p["ntitle"]:
            by_ntitle[p["ntitle"]].append(pid)
        lt = p["title"].strip().lower()
        if lt:
            by_lower[lt].append(pid)
    for key_map, reason in ((by_doi, 'same_doi'),
                            (by_ntitle, 'same_normalized_title'),
                            (by_lower, 'same_lower_title')):
        for ids in key_map.values():
            for other in ids[1:]:
                union(ids[0], other, reason, reasons)

    # -- fuzzy blocks (residual, bounded) --
    # Block by the first few significant WORDS of the (boilerplate-stripped)
    # normalized title, not a raw character prefix -- see block_key()'s
    # docstring for why the old fuzzy_key[:8] scheme silently missed real
    # duplicates.
    blocks = defaultdict(list)
    for pid, p in papers.items():
        if len(p["fuzzy_key"]) >= 15:
            bk = block_key(p["fuzzy_key"])
            if bk:
                blocks[bk].append(pid)
    # Phase 5Q: per-paper character-frequency vector, built lazily (only
    # for papers that actually reach the fuzzy pass) and cached for the
    # whole detect_groups() call. Used below for a second, TIGHTER upper
    # bound on SequenceMatcher.ratio() than the Phase 5P.1 length bound
    # alone -- see the proof in the loop below. A fixed-size 37-slot list
    # (one slot per character norm_title() can ever produce: a-z, 0-9,
    # space) was measured against a collections.Counter of the same data
    # and is meaningfully faster per pair -- no hashing, just integer
    # list indexing -- which matters because this bound is evaluated once
    # per surviving candidate pair, not once per paper. A first attempt
    # using Counter was a clear, reproducible REGRESSION at scale (3x
    # slower at 5,000 papers on Phase 5P's own high-collision shape, not
    # just "no improvement") -- see the report's benchmark section; this
    # replacement is not a style preference, it's the result that
    # survived measurement.
    char_vectors = {}

    def _char_vector(pid, key):
        v = char_vectors.get(pid)
        if v is None:
            v = [0] * len(_CHAR_BOUND_ALPHABET)
            for ch in key:
                v[_CHAR_BOUND_INDEX[ch]] += 1
            char_vectors[pid] = v
        return v

    n_pairs = 0
    for ids in blocks.values():
        # Phase 5Q: candidate pairs within this block are generated via an
        # author -> positions inverted index instead of a plain i<j double
        # loop that checks `papers[a]["authors"] & papers[b]["authors"]"
        # for every one of the block's C(k,2) pairs. The index directly
        # enumerates only pairs that share >=1 author -- exactly the same
        # set the old inline check would have let through, never more,
        # never fewer -- which matters because most large blocks are
        # author-SPARSE (e.g. 2% of candidate pairs passed the author
        # check on Phase 5P's own 5,000-paper high-collision benchmark),
        # so most of the double loop's C(k,2) iterations used to be spent
        # computing and discarding a frozenset intersection for pairs that
        # never had a chance. A pair sharing MULTIPLE authors would
        # otherwise be generated once per shared author -- deduplicated via
        # a `set` of (position_i, position_j) before use.
        #
        # Correctness requires more than "the same set of pairs": `reasons`
        # (and therefore `match_reasons`/`group_reason()`) is visitation-
        # ORDER sensitive -- a pair visited after its two endpoints are
        # already connected via an earlier edge is skipped before it can
        # ever record a reason, even if its own score would also qualify,
        # so a different visitation order can legally produce a different
        # (still fully correct, still fully connected) choice of WHICH
        # edge's reason gets recorded for a transitive group. The plain
        # loop's fixed order is ascending (i, j) over `ids` (itself
        # PaperID-ascending). `_author_indexed_candidate_pairs()` returns
        # its deduplicated pairs sorted back into that identical ascending
        # (pos_i, pos_j) order before anything below processes them, which
        # is what makes this byte-identical rather than merely
        # "equally correct" -- verified empirically, not just argued, across
        # 92 fixtures including randomized datasets up to 5,000 papers and
        # dedicated multi-shared-author stress cases; see
        # test_dedup_papers_candidate_reduction_equivalence.py.
        candidate_positions = _author_indexed_candidate_pairs(ids, papers)
        # Phase 5P.1: reuse one SequenceMatcher per distinct "b" (the
        # second/inner-loop paper) instead of constructing a fresh one for
        # every pair. difflib's own expensive precompute (__chain_b,
        # triggered by set_seq2 / the 2nd constructor arg) depends ONLY on
        # self.b's content, never on self.a -- set_seq1 (used for the
        # varying side below) never touches it -- so a paper that recurs as
        # "b" across several outer partners pays that cost once instead of
        # once per pair. This is difflib's own documented reuse pattern.
        # Role assignment (self.a=outer/varying, self.b=inner/fixed-per-
        # cache-entry) is UNCHANGED from before Phase 5Q -- verified
        # empirically across 227 fixtures (Phase 5P.1); see
        # test_dedup_papers_fuzzy_equivalence.py. Swapping which string
        # plays self.a vs self.b was considered and rejected: ratio() is
        # NOT symmetric under that swap (confirmed empirically -- ~18% of
        # random string pairs differ), so self.a/self.b roles per pair are
        # deliberately left exactly as they were.
        b_matchers = {}
        # Phase 5T: exact-ordered-pair ratio cache, scoped to this block
        # only (reset per block, same lifetime as b_matchers). Keyed by the
        # literal (key_a, key_b) STRING tuple, never (key_b, key_a) -- a
        # cache hit returns the EXACT same value ratio() would, because
        # SequenceMatcher.ratio() is a pure function of (isjunk, a, b,
        # autojunk) and isjunk/autojunk never change within one
        # detect_groups() call, so identical (key_a, key_b) content always
        # produces the identical score. Two different papers can only ever
        # reach this cache with identical key_a/key_b content if they also
        # share this block's block_key (block_key is a deterministic
        # function of fuzzy_key, so identical fuzzy_key implies identical
        # block_key) -- i.e. the exact-content collision this cache
        # exploits can only happen WITHIN one block, never across two, so
        # scoping the cache to the block (rather than the whole call) loses
        # no hits while keeping its lifetime and memory bounded by the
        # block's own size. Phase 5T measured the actual hit rate before
        # shipping this (not assumed): ~0% on many_independent_groups and
        # dense_author (content is ~always unique there), but 52-65% on
        # p5p_style moderate/high (a small canned title/topic vocabulary
        # is genuinely repeated across many distinct PaperIDs/authors) --
        # see test_dedup_papers_sequence_matcher_optimization_equivalence.py
        # for the byte-identical-output proof and
        # phase_5t_sequence_matcher_optimization_report.md for the measured
        # hit rates and benchmark numbers. A cache MISS costs one extra
        # dict lookup + one extra dict insert beyond the pre-5T code path
        # (measured as not a regression on zero-hit-rate workloads); a
        # cache HIT skips BOTH the matcher-reuse machinery and the real
        # ratio()/find_longest_match() computation entirely.
        ratio_cache = {}
        for pos_a, pos_b in candidate_positions:
            a, b = ids[pos_a], ids[pos_b]
            if find(idx[a]) == find(idx[b]):
                continue        # already grouped by an exact rule
            key_a, key_b = papers[a]["fuzzy_key"], papers[b]["fuzzy_key"]
            # Phase 5P.1: a mathematically certain upper bound on
            # ratio() -- for ANY two sequences, the number of matched
            # characters can never exceed the length of the shorter
            # one, so ratio() = 2*M/T can never exceed
            # 2*min(len(a),len(b))/(len(a)+len(b)). If even that best
            # case already falls under threshold, the real score is
            # GUARANTEED to as well -- skip the real comparison
            # entirely, with zero risk of a false negative (verified
            # empirically against difflib across 65,000 pairs,
            # including autojunk-triggering long/repetitive strings,
            # with zero violations). This is the single biggest lever
            # found this phase: on datasets with realistic title-length
            # variance it skips the large majority of same-block pairs
            # outright (72% in one measured fixture); Phase 5P's own
            # benchmark generator happens not to exercise this much,
            # since its synthetic titles are deliberately near-uniform
            # length -- see phase_5p1_fuzzy_matching_optimization_report.md.
            la, lb = len(key_a), len(key_b)
            if 2.0 * min(la, lb) / (la + lb) < threshold:
                continue
            # Phase 5Q: a strictly tighter upper bound than the length
            # check above. SequenceMatcher.ratio() = 2*M/T, where M is
            # the total number of matched characters across all
            # non-overlapping matching blocks and T = len(a)+len(b).
            # Every matching block is a literal equal substring of a
            # and b, so for any character c, the number of matched
            # occurrences of c can never exceed count_a(c) (they're a
            # subset of a's own characters) and, by the same argument
            # applied to the identical substring content on the other
            # side, never exceed count_b(c) either. Summed over every
            # character, M <= sum_c min(count_a(c), count_b(c)) -- the
            # size of the character-MULTISET intersection -- which is
            # always <= min(len(a), len(b)) (the bound above), so this
            # can only reject MORE pairs, never fewer, with the same
            # zero false-negative guarantee: if even this best-case M
            # already falls under threshold, the real score, which can
            # only be lower, must too. Verified empirically against
            # real difflib output, not just argued -- see
            # test_dedup_papers_candidate_reduction_equivalence.py.
            # Cost is a fixed 37 integer comparisons, independent of
            # title length, and only paid for pairs the cheaper length
            # bound didn't already reject.
            va, vb = _char_vector(a, key_a), _char_vector(b, key_b)
            m_bound = 0
            for x, y in zip(va, vb):
                m_bound += x if x < y else y
            if (2.0 * m_bound) / (la + lb) < threshold:
                continue
            cache_key = (key_a, key_b)
            score = ratio_cache.get(cache_key)
            if score is None:
                matcher = b_matchers.get(b)
                if matcher is None:
                    matcher = SequenceMatcher(None, key_a, key_b)
                    b_matchers[b] = matcher
                else:
                    matcher.set_seq1(key_a)
                score = matcher.ratio()
                ratio_cache[cache_key] = score
            n_pairs += 1
            if score >= threshold:
                union(a, b, f'fuzzy_title_{score:.3f}', reasons)
    print(f"  fuzzy comparisons run: {n_pairs}")

    groups = defaultdict(list)
    for pid in pids:
        groups[find(idx[pid])].append(pid)
    dup_groups = [sorted(g) for g in groups.values() if len(g) > 1]

    # Phase 5R: group_reason() used to rescan the ENTIRE `reasons` dict
    # (every edge ever recorded, exact or fuzzy, across every block) once
    # per final group, checking `pair <= frozenset(g)` -- O(n_groups *
    # n_edges). Every recorded edge's two endpoints are already in the
    # SAME final group by construction (union() can only merge
    # components, never split one, and an entry only ever lands in
    # `reasons` via a successful union() call) -- so each edge belongs to
    # EXACTLY ONE final group: the one sharing its root. Bucketing every
    # edge by that root in a single pass (O(n_edges)) and looking each
    # group up by its own root (O(n_groups)) produces the identical set
    # of reasons per group -- verified empirically, not just argued,
    # against the pre-5R implementation across every scenario this
    # phase's brief requires plus randomized datasets up to 10,000
    # papers; see test_dedup_papers_group_reasoning_equivalence.py.
    # find() is only ever called here AFTER every union (exact + fuzzy)
    # has already completed, so every call returns the same stable final
    # root no matter how many times it's invoked or in what order --
    # there is no "root changes later" risk to guard against, and this
    # preserves the pre-existing quirk of an exact-edge pair whose
    # `reasons[pair]` entry got overwritten by a later same_doi/
    # same_normalized_title/same_lower_title union on the identical pair
    # unchanged, since both old and new code read that same final dict.
    root_reasons = defaultdict(set)
    for pair, r in reasons.items():
        a, _b = pair
        root_reasons[find(idx[a])].add(r)

    def group_reason(g):
        return sorted(root_reasons[find(idx[g[0]])]) or ['transitive']

    return [{"members": g, "match_reasons": group_reason(g)} for g in sorted(dup_groups)]


def choose_keep(group_pids, papers):
    """has_doi > citations > title length; tie-break IsVerified, lowest PaperID."""
    ranked = sorted(
        group_pids,
        key=lambda pid: (
            bool(papers[pid]["doi"]),
            papers[pid]["citations"],
            len(papers[pid]["title"]),
            papers[pid]["is_verified"],
            -pid,
        ),
        reverse=True,
    )
    return ranked[0], ranked[1:]


def choose_keep_reason(keep, losers, papers):
    """Which choose_keep() tie-break factor actually decided, against the
    strongest runner-up -- the merge plan's audit trail records this as
    'سبب الاختيار', not just which paper won."""
    if not losers:
        return "only_member"
    k = papers[keep]
    r = papers[losers[0]]  # ranked[1], i.e. the closest contender
    if bool(k["doi"]) != bool(r["doi"]):
        return "has_doi"
    if k["citations"] != r["citations"]:
        return "citations"
    if len(k["title"]) != len(r["title"]):
        return "title_length"
    if k["is_verified"] != r["is_verified"]:
        return "is_verified"
    return "lowest_paper_id"


# Unlike "Research Article"/"Review Article" (cosmetic scraper noise with
# no independent existence -- safe to strip and treat as pure duplicates),
# these denote a FORMALLY DISTINCT scholarly record even when it's about
# the same underlying paper. Auto-merging one away would delete real
# correction/retraction history. Force manual review regardless of any
# other signal (a corrigendum missing its own DOI in our data is still a
# corrigendum, not "the same paper without a DOI yet").
_DISTINCT_RECORD_PREFIXES = ("corrigendum", "erratum", "retraction")


def _is_distinct_record(title):
    t = (title or "").strip().lower()
    return any(t.startswith(p) for p in _DISTINCT_RECORD_PREFIXES)


def _years_compatible(y1, y2):
    """Same year, or one/both missing (can't contradict what isn't there),
    or off by exactly one (handles a preprint-year vs published-year gap)."""
    if y1 is None or y2 is None:
        return True
    return abs(y1 - y2) <= 1


def _year_gap_exceeds(y1, y2, max_gap):
    if y1 is None or y2 is None:
        return False
    return abs(y1 - y2) > max_gap


def hard_exclusion_reason(keep, loser, papers):
    """Named, independently-testable guardrails against merging
    'evolutionary papers' -- genuinely different, independently registered
    works that can still score >=95% on raw title/abstract similarity (a
    conference paper and its later, separately-DOI'd journal extension; two
    narrow papers by an overlapping team a few years apart). High text
    similarity alone was never sufficient -- DOI, publication year, and
    first author settle it immediately once you look.

    Both rules require DOIs that are BOTH present and DIFFERENT, not just
    one side missing one -- two distinct, real DOIs is the strongest signal
    two catalog entries are actually separate publications:
      1. different DOI + pub year gap > 2  -> never auto-merge
      2. different DOI + different first author -> force manual review

    Checked first in pair_confidence(), ahead of the softer similarity
    scoring, so a future retune of that scoring can't accidentally let an
    evolutionary-papers pair back into [HIGH]. Returns the reason string if
    a rule fires, else None -- see test_dedup_papers.py for the regression
    case this codifies."""
    k, l = papers[keep], papers[loser]
    if not (k["doi"] and l["doi"] and k["doi"] != l["doi"]):
        return None
    if _year_gap_exceeds(k["pub_year"], l["pub_year"], max_gap=2):
        return "different_doi_and_year_gap_gt_2"
    if k["first_author"] and l["first_author"] and k["first_author"] != l["first_author"]:
        return "different_doi_and_different_first_author"
    return None


def pair_confidence(keep, loser, papers):
    """'high' only for the exact auto-mergeable profile: shared author,
    >=95% title similarity, a compatible pub year, and EXACTLY one side
    carrying a DOI (the asymmetry that says "same paper, one copy just
    hasn't been enriched yet" -- two DIFFERENT real DOIs, or neither
    side having one, isn't that signal and goes to manual review instead.
    Everything else -- a real venue/edition difference, a year that
    doesn't line up -- also goes to 'review'. This is deliberately
    stricter than the fuzzy-match threshold that puts a pair in a group
    at all: grouping casts a wide net for a human to look at, confidence
    decides what's safe to merge unattended.

    Phase 5AN.4.2.17 safety fix: a fuzzy_key shorter than the SAME
    15-character floor detect_groups() already uses to decide whether a
    key is long enough to trust for its own fuzzy block_key() pass (see
    that function's own `len(p["fuzzy_key"]) >= 15` check above) can
    never supply usable title-similarity evidence here either -- most
    importantly, `SequenceMatcher(None, "", "").ratio()` is exactly
    `1.0` (confirmed: comparing two empty sequences is difflib's own
    definition of a vacuous perfect match, not evidence of anything),
    so two papers whose titles are ENTIRELY non-Latin-script (Arabic,
    Chinese, Cyrillic, etc. -- norm_title() strips everything outside
    `[a-z0-9 ]`) always produced `fuzzy_key == ""` on both sides and
    could reach 'high' confidence -- and therefore pass
    merge_execution_safety.validate_against_plan()'s preflight -- purely
    because an empty string trivially equals an empty string, with zero
    real similarity ever computed. A short-but-nonzero residual fuzzy_key
    (e.g. a title that is almost entirely non-Latin with one stray
    digit/Latin letter surviving) has the identical failure shape for
    the same reason the 15-char floor exists for blocking at all: below
    that length a SequenceMatcher ratio is not reliable evidence. This
    check runs BEFORE the ratio is ever computed or trusted, and applies
    to either side independently -- it cannot be overridden by shared
    authors, a compatible publication year, or the one-sided-DOI
    signal below, none of which are title evidence."""
    k, l = papers[keep], papers[loser]
    if _is_distinct_record(k["title"]) or _is_distinct_record(l["title"]):
        return "review"
    if hard_exclusion_reason(keep, loser, papers):
        return "review"
    if not (k["authors"] & l["authors"]):
        return "review"
    if len(k["fuzzy_key"]) < 15 or len(l["fuzzy_key"]) < 15:
        return "review"
    sim = SequenceMatcher(None, k["fuzzy_key"], l["fuzzy_key"]).ratio()
    if sim < 0.95:
        return "review"
    if not _years_compatible(k["pub_year"], l["pub_year"]):
        return "review"
    if bool(k["doi"]) == bool(l["doi"]):
        return "review"
    return "high"


def group_confidence(keep, losers, match_reasons, papers):
    """Exact-identifier groups (same DOI / same normalized title) are
    unambiguous regardless of author/year/DOI shape -- only groups that
    include a fuzzy-title edge go through the stricter per-pair check."""
    if not any(r.startswith("fuzzy_title_") for r in match_reasons):
        return "high"
    return "high" if all(
        pair_confidence(keep, l, papers) == "high" for l in losers
    ) else "review"


def existing_child_tables(cur):
    cur.execute("""
        SELECT table_name FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = ANY(%s)
    """, [SIMPLE_CHILDREN + ["Citations", "PaperWosRecord"]])
    return {r[0] for r in cur.fetchall()}


def snapshot_paper(cur, pid, child_tables):
    cur.execute('SELECT row_to_json(rp) FROM "ResearchPaper" rp WHERE "PaperID" = %s', (pid,))
    row = cur.fetchone()
    snap = {"ResearchPaper": row[0] if row else None, "children": {}}
    cur.execute('SELECT row_to_json(a) FROM "Authors" a WHERE a."PaperID" = %s', (pid,))
    snap["children"]["Authors"] = [r[0] for r in cur.fetchall()]
    for t in child_tables:
        cur.execute(f'SELECT row_to_json(x) FROM "{t}" x WHERE x."PaperID" = %s', (pid,))
        snap["children"][t] = [r[0] for r in cur.fetchall()]
    return snap


def authors_columns(cur):
    cur.execute("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'Authors'
        ORDER BY ordinal_position
    """)
    return [r[0] for r in cur.fetchall() if r[0] != 'AuthorLinkID']


def remap_simple_child(cur, table, loser, keep):
    """UPDATE PaperID loser->keep; on a unique violation fall back to
    row-by-row via ctid (conflicting rows are dropped — the kept paper
    already has the equivalent row)."""
    cur.execute('SAVEPOINT child_bulk')
    try:
        cur.execute(f'UPDATE "{table}" SET "PaperID" = %s WHERE "PaperID" = %s',
                    (keep, loser))
        cur.execute('RELEASE SAVEPOINT child_bulk')
        return
    except Exception:
        cur.execute('ROLLBACK TO SAVEPOINT child_bulk')
    cur.execute(f'SELECT ctid FROM "{table}" WHERE "PaperID" = %s', (loser,))
    for (ctid,) in cur.fetchall():
        cur.execute('SAVEPOINT child_row')
        try:
            cur.execute(f'UPDATE "{table}" SET "PaperID" = %s WHERE ctid = %s',
                        (keep, ctid))
            cur.execute('RELEASE SAVEPOINT child_row')
        except Exception:
            cur.execute('ROLLBACK TO SAVEPOINT child_row')
            cur.execute(f'DELETE FROM "{table}" WHERE ctid = %s', (ctid,))


def _as_year_dict(v):
    """CitationsByYear normalizer — some legacy rows store the JSONB as a
    double-encoded JSON string instead of an object."""
    if not v:
        return {}
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return {}
    return v if isinstance(v, dict) else {}


def merge_citation_fields(cur, keep, loser):
    """Element-wise MAX merge of CitationsByYear; bump the kept paper's
    RawData_Log total to the larger of the two papers' displayed totals."""
    cur.execute(f'''
        SELECT rp."PaperID", rp."CitationsByYear", {CITATIONS_EXPR}
        FROM "ResearchPaper" rp WHERE rp."PaperID" = ANY(%s)
    ''', ([keep, loser],))
    rows = {pid: (_as_year_dict(cby), int(total or 0))
            for pid, cby, total in cur.fetchall()}
    keep_cby, keep_total = rows.get(keep, ({}, 0))
    loser_cby, loser_total = rows.get(loser, ({}, 0))

    merged = dict(keep_cby)
    for y, n in (loser_cby or {}).items():
        merged[y] = max(int(merged.get(y, 0)), int(n))
    new_total = max(keep_total, loser_total)

    cur.execute(
        '''
        UPDATE "ResearchPaper"
        SET "CitationsByYear" = %s::jsonb,
            "RawData_Log" = CASE
                WHEN jsonb_typeof(COALESCE("RawData_Log", '{}'::jsonb)->'cited_by') = 'object'
                THEN jsonb_set(
                         jsonb_set(COALESCE("RawData_Log", '{}'::jsonb),
                                   '{cited_by_count}', to_jsonb(%s::int)),
                         '{cited_by,value}', to_jsonb(%s::int))
                ELSE jsonb_set(COALESCE("RawData_Log", '{}'::jsonb),
                               '{cited_by_count}', to_jsonb(%s::int))
            END
        WHERE "PaperID" = %s
        ''',
        (json.dumps(merged), new_total, new_total, new_total, keep),
    )
    return new_total


def wos_record_conflicts(cur, keep, loser):
    """Tenants in which both papers have a Web of Science record. The two WosIDs
    always differ ("WosID" is unique per tenant), so WoS itself says these are two
    publications: such a pair must not be merged."""
    cur.execute('''
        SELECT k."TenantID", k."WosID", l."WosID"
        FROM "PaperWosRecord" k JOIN "PaperWosRecord" l ON l."TenantID" = k."TenantID"
        WHERE k."PaperID" = %s AND l."PaperID" = %s
        ORDER BY k."TenantID"
    ''', (keep, loser))
    return [{"tenant_id": t, "survivor_wos_id": k, "loser_wos_id": l} for t, k, l in cur.fetchall()]


def merge_group(cur, keep, losers, papers_meta, child_tables, a_cols, *, tenant_id, executor_user_id):
    """Merge every loser into the kept paper. Caller wraps in a transaction.

    Every researcher linked to any copy in the group must stay linked to the
    kept paper, so it keeps showing in all their profiles. We snapshot the union
    of UserIDs before touching anything and assert it afterwards — a failed
    assertion raises and aborts the whole transaction, so nothing gets deleted.

    tenant_id / executor_user_id are keyword-only, with no default, on
    purpose: every caller must supply a value it already independently
    derived and verified (the live ResearchPaper TenantID for tenant_id;
    the authenticated caller's own user_id, or None if genuinely no
    authenticated actor exists, for executor_user_id) -- never a client-
    or LLM-supplied value, never a hardcoded guess.

    Returns {loser_paper_id: audit_log_id, ...} -- the exact AuditLog LogID
    this call inserted for each loser, via RETURNING, so the caller never
    has to re-derive it with a separate "most recent row" SELECT.
    """
    col_list = ', '.join(f'"{c}"' for c in a_cols)
    sel_list = ', '.join('%s' if c == 'PaperID' else f'"{c}"' for c in a_cols)

    cur.execute(
        'SELECT DISTINCT "UserID" FROM "Authors" WHERE "PaperID" = ANY(%s) AND "UserID" IS NOT NULL',
        ([keep] + losers,),
    )
    expected_users = {r[0] for r in cur.fetchall()}

    audit_log_ids = {}

    for loser in losers:
        # Authors: remap, respecting the (UserID, PaperID) unique index. That index
        # does not cover external authors (no UserID), so one whose printed name is
        # already on the kept paper is left out here.
        cur.execute('SELECT "AuthorNameRaw" FROM "Authors" WHERE "PaperID" = %s', (keep,))
        kept_names = {normalize_name(r[0]) for r in cur.fetchall()} - {''}
        cur.execute('SELECT "AuthorLinkID", "AuthorNameRaw" FROM "Authors" '
                    'WHERE "PaperID" = %s AND "UserID" IS NULL', (loser,))
        repeated = [r[0] for r in cur.fetchall() if normalize_name(r[1]) in kept_names]
        cur.execute(
            f'INSERT INTO "Authors" ({col_list}) '
            f'SELECT {sel_list} FROM "Authors" WHERE "PaperID" = %s AND "AuthorLinkID" <> ALL(%s) '
            f'ON CONFLICT ("UserID", "PaperID") DO NOTHING',
            (keep, loser, repeated),
        )
        cur.execute('DELETE FROM "Authors" WHERE "PaperID" = %s', (loser,))

        # Citations is keyed by PaperID alone, so keep the larger count
        if "Citations" in child_tables:
            cur.execute('SELECT "CitationsCount" FROM "Citations" WHERE "PaperID" = %s',
                        (loser,))
            row = cur.fetchone()
            if row:
                cur.execute(
                    '''
                    INSERT INTO "Citations" ("PaperID", "CitationsCount", "LastUpdate")
                    VALUES (%s, %s, NOW())
                    ON CONFLICT ("PaperID")
                    DO UPDATE SET "CitationsCount" =
                          GREATEST("Citations"."CitationsCount", EXCLUDED."CitationsCount"),
                        "LastUpdate" = NOW()
                    ''',
                    (keep, row[0]),
                )
                cur.execute('DELETE FROM "Citations" WHERE "PaperID" = %s', (loser,))

        for t in SIMPLE_CHILDREN:
            if t in child_tables:
                remap_simple_child(cur, t, loser, keep)

        # Not a SIMPLE_CHILD: on a conflict that path drops the loser's row.
        if "PaperWosRecord" in child_tables:
            conflicts = wos_record_conflicts(cur, keep, loser)
            if conflicts:
                raise RuntimeError(
                    f"papers {keep} and {loser} have different Web of Science records "
                    f"({conflicts}) -- rolling back.")
            cur.execute('UPDATE "PaperWosRecord" SET "PaperID" = %s WHERE "PaperID" = %s', (keep, loser))

        new_total = merge_citation_fields(cur, keep, loser)

        # AuditLog the loser before deleting it, for recovery
        lm = papers_meta[loser]
        audit_meta = {
            "kept_paper_id": keep,
            "loser_title": lm["title"][:200],
            "loser_doi": lm["doi"],
            "loser_source": lm["source"],
            "loser_citations": lm["citations"],
            "merged_total": new_total,
        }
        cur.execute(
            'INSERT INTO "AuditLog" '
            '("TenantID","UserID","Action","TargetType","TargetID",'
            ' "Metadata","IpAddress","UserAgent") '
            'VALUES (%s, %s, %s, %s, %s, %s::jsonb, NULL, %s) '
            'RETURNING "LogID"',
            [tenant_id, executor_user_id, "paper.merge.dedup", "ResearchPaper", loser,
             json.dumps(audit_meta, ensure_ascii=False),
             "script:tools/dedup_papers.py"],
        )
        audit_log_ids[loser] = cur.fetchone()[0]
        cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = %s', (loser,))

    # Profile-preservation assertion: the kept paper must now carry EVERY
    # researcher who was linked to any copy. Raising here aborts the atomic
    # transaction — nothing gets deleted on failure.
    cur.execute('SELECT DISTINCT "UserID" FROM "Authors" WHERE "PaperID" = %s', (keep,))
    actual_users = {r[0] for r in cur.fetchall()}
    missing = expected_users - actual_users
    if missing:
        raise RuntimeError(
            f"PROFILE-PRESERVATION VIOLATION on kept paper {keep}: "
            f"UserIDs {sorted(missing)} lost their link — rolling back."
        )

    return audit_log_ids


def build_report(groups, papers):
    """Produces the merge PLAN, not just a report -- every field a human
    (or a later --apply run) needs to trust the decision without re-deriving
    it: which paper is kept and WHY (keep_reason), why the group was formed
    (match_reasons), and how confident the plan is in auto-merging it
    (confidence). --apply executes exactly this plan; it never re-runs
    group_confidence() or choose_keep() against live data."""
    out = []
    for i, g in enumerate(groups, 1):
        keep, losers = choose_keep(g["members"], papers)
        entry = {
            "group_id": i,
            "match_reasons": g["match_reasons"],
            "keep_reason": choose_keep_reason(keep, losers, papers),
            "confidence": group_confidence(keep, losers, g["match_reasons"], papers),
            "kept": {k: papers[keep][k] for k in
                     ("paper_id", "title", "doi", "pub_year", "citations",
                      "is_verified", "source")},
            "losers": [
                {k: papers[pid][k] for k in
                 ("paper_id", "title", "doi", "pub_year", "citations",
                  "is_verified", "source")}
                for pid in losers
            ],
        }
        out.append(entry)
    return out


def write_merge_plan(report, ts):
    """Writes the merge plan (JSON + CSV) -- the frozen, reviewable record
    of exactly what --apply --plan will do. Not a log of what happened;
    a plan of what WILL happen, to be reviewed (and hand-edited if needed)
    before that."""
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = AUDIT_DIR / f"merge_plan_{ts}.json"
    json_path.write_text(
        json.dumps({"generated_at": ts, "groups": report},
                   ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    csv_path = AUDIT_DIR / f"merge_plan_{ts}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["group_id", "confidence", "role", "paper_id", "title", "doi",
                    "pub_year", "citations", "source", "keep_reason", "match_reasons"])
        for g in report:
            conf = g.get("confidence", "review")
            w.writerow([g["group_id"], conf, "KEEP", g["kept"]["paper_id"],
                        g["kept"]["title"][:80], g["kept"]["doi"] or "",
                        g["kept"]["pub_year"], g["kept"]["citations"],
                        g["kept"]["source"], g.get("keep_reason", ""),
                        "; ".join(g["match_reasons"])])
            for l in g["losers"]:
                w.writerow([g["group_id"], conf, "MERGE", l["paper_id"],
                            l["title"][:80], l["doi"] or "",
                            l["pub_year"], l["citations"], l["source"], "", ""])
    return json_path, csv_path


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="Detect duplicates and write a merge plan. No DB writes.")
    mode.add_argument("--apply", action="store_true",
                      help="Execute a merge plan from --plan (snapshot + AuditLog first). "
                           "Never re-detects or re-decides -- requires --plan.")
    ap.add_argument("--user", type=int, default=None,
                    help="Scope detection to one researcher's papers.")
    ap.add_argument("--title-threshold", type=float, default=0.90,
                    help="Fuzzy title similarity threshold (default 0.90).")
    ap.add_argument("--plan", type=str, default=None,
                    help="A merge_plan_*.json from a previous --dry-run. Required for "
                         "--apply: execution always comes from a reviewed plan file, "
                         "never straight from a fresh detection run.")
    ap.add_argument("--limit-groups", type=int, default=None,
                    help="Merge at most N groups this run (use 1 first).")
    args = ap.parse_args()

    if args.apply and not args.plan:
        ap.error("--apply requires --plan <merge_plan.json>. Run --dry-run first, "
                 "review the plan it writes, then --apply --plan <that file>.")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    with connection.cursor() as cur:
        print("Loading papers...")
        papers = load_papers(cur, args.user)
        print(f"  {len(papers)} papers in scope")

        if args.plan:
            data = json.loads(Path(args.plan).read_text(encoding="utf-8"))
            report = data["groups"]
            # The ONLY thing checked against live data is whether a paper
            # still exists (it may have been merged away by a prior partial
            # run). The plan's "confidence" and "keep_reason" are NOT
            # recomputed -- the plan is the frozen decision; --apply
            # executes it, it doesn't re-decide it.
            valid = []
            for g in report:
                members = [g["kept"]["paper_id"]] + [l["paper_id"] for l in g["losers"]]
                alive = [m for m in members if m in papers]
                if g["kept"]["paper_id"] in papers and len(alive) > 1:
                    g["losers"] = [l for l in g["losers"] if l["paper_id"] in papers]
                    valid.append(g)
            report = valid
            print(f"  groups from {args.plan}: {len(report)} still mergeable")
        else:
            print(f"Detecting duplicates (fuzzy threshold {args.title_threshold})...")
            groups = detect_groups(papers, args.title_threshold)
            report = build_report(groups, papers)
            print(f"  duplicate groups found: {len(report)}")

    if not report:
        print("No duplicate groups. Nothing to do.")
        return

    if not args.dry_run:
        # --apply NEVER auto-merges a [REVIEW] group -- those are the ones
        # that turned out, on inspection, to sometimes be genuinely
        # different papers (see group_confidence's docstring). A human
        # decides those separately; this tool only executes what the plan
        # already marked [HIGH].
        skipped = [g for g in report if g.get("confidence") != "high"]
        report = [g for g in report if g.get("confidence") == "high"]
        if skipped:
            print(f"Skipping {len(skipped)} [REVIEW] group(s) from the plan -- not auto-merged:")
            for g in skipped:
                print(f"  group {g['group_id']}: kept={g['kept']['paper_id']} "
                      f"losers={[l['paper_id'] for l in g['losers']]} "
                      f"({'; '.join(g['match_reasons'])})")
        if not report:
            print("No [HIGH]-confidence groups left to merge. Nothing to do.")
            return

    if args.limit_groups:
        report = report[:args.limit_groups]

    if args.dry_run:
        json_path, csv_path = write_merge_plan(report, ts)
        n_losers = sum(len(g["losers"]) for g in report)
        n_high = sum(1 for g in report if g.get("confidence") == "high")
        print(f"\n[MERGE PLAN] {len(report)} groups / {n_losers} papers would be merged away "
              f"({n_high} high-confidence, {len(report) - n_high} need manual review).")
        for g in report[:10]:
            conf = g.get("confidence", "review")
            print(f"\n  Group {g['group_id']} [{conf.upper()}] "
                  f"keep_reason={g.get('keep_reason', '?')} "
                  f"({'; '.join(g['match_reasons'])}):")
            print(f"    KEEP  {g['kept']['paper_id']}  cit={g['kept']['citations']}  "
                  f"doi={g['kept']['doi'] or '-'}  {g['kept']['title'][:60]}")
            for l in g["losers"]:
                print(f"    drop  {l['paper_id']}  cit={l['citations']}  "
                      f"doi={l['doi'] or '-'}  {l['title'][:60]}")
        if len(report) > 10:
            print(f"\n  ... and {len(report) - 10} more groups (see plan)")
        print(f"\n--apply only ever merges [HIGH] groups from this plan; [REVIEW] ones are "
              f"recorded for a human to resolve and are never auto-merged, even by --apply.")
        print(f"\nReview the plan (hand-edit it if you disagree with a decision), then:")
        print(f"  JSON : {json_path}")
        print(f"  CSV  : {csv_path}")
        print(f"  python tools/dedup_papers.py --apply --plan \"{json_path}\" --limit-groups 1")
        return

    # --apply (direct CLI merge execution) is disabled. A merge must go
    # through the reviewed MergeApproval workflow (merge_approval.py's
    # create_pending_approval()/approve_pending(), then
    # merge_executor.py::execute_approved_merge()) instead, which requires
    # an authenticated, authorized executor and independently re-verifies
    # tenant ownership immediately before writing -- neither of which this
    # standalone CLI has any way to establish. No fake/implicit executor
    # identity is substituted here; detection, planning, and --dry-run
    # above this point are unaffected.
    print(
        "\n--apply no longer executes merges directly.\n"
        "This CLI only detects and plans merges (--dry-run) now -- running "
        "them has moved to the reviewed approval workflow, which needs an "
        "authenticated, authorized executor this standalone script has no "
        "way to establish safely:\n\n"
        "  1. tools/merge_approval.create_pending_approval(...) to record an "
        "approval for an exact (survivor, loser) pair from this plan.\n"
        "  2. tools/merge_approval.approve_pending(...) once an authorized "
        "reviewer approves it.\n"
        "  3. tools/merge_executor.execute_approved_merge(...) to actually "
        "run that approved merge.\n"
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Phase 4E -- narrow merge-SAFETY planning helpers (detection only, no
# execution). Added to close two silent-data-loss paths the Phase 4D
# execution-readiness audit found in merge_group()'s current, unmodified
# behavior: JournalID is never backfilled from the loser, and an Authors
# row that shares a UserID with the loser can have its AuthorNameRaw
# variant silently discarded by the existing ON CONFLICT (UserID,PaperID)
# DO NOTHING remap (see uq_authors_user_paper). Both functions below are
# pure and read-only -- they decide/detect what a future, still-unbuilt
# executor would need to do; neither writes anything, and merge_group()
# itself is unchanged by this addition.
# ---------------------------------------------------------------------------

JOURNAL_NO_JOURNAL = "NO_JOURNAL"
JOURNAL_WINNER_ONLY = "WINNER_ONLY"
JOURNAL_LOSER_ONLY_BACKFILL = "LOSER_ONLY_BACKFILL"
JOURNAL_EQUAL = "EQUAL"
JOURNAL_CONFLICT = "CONFLICT"


def journal_id_decision(winner_journal_id, loser_journal_id):
    """Pure decision model for ResearchPaper.JournalID during a future
    merge. merge_group() does not call this today -- it never touches
    JournalID at all; this only plans what a future executor would need
    to do, it does not perform the backfill itself.

    Returns (state, action_description):
      NO_JOURNAL           -- both empty, nothing to plan
      WINNER_ONLY           -- winner already has a value, loser has none
      LOSER_ONLY_BACKFILL   -- winner empty, loser populated: the one
                               deterministic case, no ambiguity about
                               which value to use
      EQUAL                 -- both populated and identical
      CONFLICT               -- both populated and DIFFERENT: never
                               auto-resolved, a future executor must not
                               silently pick one and must block automatic
                               execution for the pair
    """
    w_empty = winner_journal_id is None
    l_empty = loser_journal_id is None

    if w_empty and l_empty:
        return JOURNAL_NO_JOURNAL, "no action -- neither side has a JournalID"
    if not w_empty and l_empty:
        return JOURNAL_WINNER_ONLY, "no action -- winner already has a JournalID, loser has none"
    if w_empty and not l_empty:
        return JOURNAL_LOSER_ONLY_BACKFILL, "copy/backfill loser's JournalID onto winner before loser removal"
    if winner_journal_id == loser_journal_id:
        return JOURNAL_EQUAL, "no action -- both sides already agree"
    return JOURNAL_CONFLICT, "no automatic action -- both sides have different, real JournalIDs; do not silently choose one"


def author_content_conflicts(winner_authors, loser_authors):
    """Pure detection of same-author-relationship content conflicts that
    merge_group()'s Authors remap (INSERT ... ON CONFLICT (UserID,PaperID)
    DO NOTHING, then DELETE the loser's row) would otherwise silently
    discard without any error, log line, or flag.

    Identity key matches the repository's own existing identity logic for
    this table exactly -- merge_group()'s own ON CONFLICT clause is keyed
    on (UserID, PaperID) (see the uq_authors_user_paper unique index), so
    two rows are "the same author relationship" here precisely when they
    share a UserID. No fuzzy matching, no name normalization, no new
    identity concept invented.

    winner_authors / loser_authors: iterables of dicts with at least
    "UserID" and "AuthorNameRaw" (Authors table columns) -- callers decide
    how to fetch them; this function never queries the DB itself.

    Returns a list of conflict dicts, one per colliding UserID whose
    AuthorNameRaw differs, in the exact raw values with no normalization
    applied. A UserID present on only one side is not a conflict (nothing
    to lose from the missing side). Identical AuthorNameRaw values on a
    shared UserID are never reported. External authors (UserID None) have no
    identity to share, so they are never a conflict."""
    winner_by_uid = {a["UserID"]: a for a in winner_authors if a["UserID"] is not None}
    loser_by_uid = {a["UserID"]: a for a in loser_authors if a["UserID"] is not None}
    shared_uids = set(winner_by_uid) & set(loser_by_uid)

    conflicts = []
    for uid in sorted(shared_uids):
        w_raw = winner_by_uid[uid].get("AuthorNameRaw")
        l_raw = loser_by_uid[uid].get("AuthorNameRaw")
        if w_raw != l_raw:
            conflicts.append({
                "UserID": uid,
                "winner_author_name_raw": w_raw,
                "loser_author_name_raw": l_raw,
            })
    return conflicts


if __name__ == "__main__":
    main()
