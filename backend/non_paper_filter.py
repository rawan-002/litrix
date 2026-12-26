"""Shared non-paper-title detection for the two write paths that need it:
the Google Scholar scraper (ingestion-time skip, scrapers/scholar.py and
scrapers/orcid.py) and reports/non_paper_scholar_records_audit_*.sql
(retroactive audit over existing rows).

IMPORTANT: the title-pattern regex here must be kept in sync BY HAND with
the equivalent regex embedded in the audit SQL file -- Postgres regex and
Python's `re` are similar but not identical, and there is no way to share
one literal pattern string across SQL and Python. If you change one,
change the other and re-run both test suites.

Only the two highest-precision signals from the audit are safe to use as
an INGESTION-TIME skip (never writing the row at all, so a false negative
here is unrecoverable without a manual re-scrape -- unlike the audit's
other two signals, no-DOI/no-venue/no-year and short-title, which are
fine for a human-reviewed retroactive CSV but would silently drop a
brand-new real paper that just hasn't been enriched with a DOI/year yet):
  - TITLE_PATTERN_RE: committee/editorial/call-for-papers/front-matter/
    erratum/proceedings-of phrases, plus the tightened "index" rule
    (2026-12-09: only a whole-title "Index" or a "- Index"/"— Index"
    SEPARATE trailing clause -- never a compound word like "H-Index", or
    a space-separated phrase like "GINI Index"/"water quality index").
  - IEEE_FOOTER_RE: the IEEE copyright-footer text ("979-.../$31.00 (c)
    <year> IEEE ... DOI:") scraped in as the title -- high precision
    enough to use here too.

is_known_venue_title() (the audit's signal (b), title-equals-a-known-
Journals-venue-name) is intentionally ALSO safe for ingestion, but needs
a preloaded set of venue names from the caller (a per-run DB query, the
same "load once, not per-row" pattern as affiliation_verifier.py's
load_known_dois()) -- it is not bundled into classify_non_paper_title()
below, since the two scraper scripts already load their own DB state
once per run and should pass the set in explicitly.

2026-12-09 revision: signal (a) was extended to also match titles
STARTING WITH "Correction to"/"Correction:"/"Publisher Correction"/
"Author Correction" -- PaperID 5365 ("Correction to: Blockchain-assisted
...") was missed by the original errata/corrigenda phrases, which say
nothing about "correction". Anchored to the start of the title (not a
bare \ycorrection\y anywhere) so a real paper merely discussing
correction as a topic -- e.g. "Error correction codes for ..." -- never
matches. Deliberately does NOT add a bare "Retraction" variant here --
retractions are a formally distinct record type with their own handling
elsewhere (tools/dedup_papers.py's _DISTINCT_RECORD_PREFIXES), not folded
into this non-paper/erratum signal.
"""
import re

TITLE_PATTERN_RE = re.compile(
    r'\bcommittee\b|\bchairs?\b|editorial\s+board|call\s+for\s+papers|'
    r'acknowledge?ment\s+to\s+reviewers|table\s+of\s+contents|'
    r'front\s+matter|back\s+matter|'
    r'(^\s*index\s*$)|(\s[-–—]\s*index\s*$)|'
    r'\bpreface\b|\bforeword\b|'
    r'errat(a|um)|corrigend(a|um)|proceedings\s+of|'
    r'^\s*(correction\s*(to\b|:)|publisher\s+correction\b|author\s+correction\b)',
    re.IGNORECASE,
)

IEEE_FOOTER_RE = re.compile(
    r'979-[0-9-]+.*\$31\.00.*ieee.*doi:',
    re.IGNORECASE | re.DOTALL,
)

# 2026-12-14: a DOI-PREFIX signal, not a title phrase -- these two
# registrants mint DOIs for general-purpose data/software repositories,
# not publishers, so a row with one of these prefixes is a dataset/code
# artifact rather than a paper (found via PaperID 7934, "Replication
# Package for ..." with a 10.17632 DOI). Kept separate from
# classify_non_paper_title() below, same reasoning as is_known_venue_
# title() -- not audited at Phase 0 for ingestion-time false-positive
# risk, so callers (currently duplicate/retraction audits) use it for
# flagging only, never as an ingestion-time drop.
DATASET_DOI_PREFIXES = ('10.17632', '10.5281')  # Mendeley Data, Zenodo


def is_dataset_doi(doi):
    """True if `doi` starts with a known dataset-repository DOI prefix.
    Callers should pass an already-normalized DOI (e.g. doi_pipeline.
    normalize.normalize_doi()'s output) for a reliable match."""
    if not doi:
        return False
    return doi.strip().lower().startswith(DATASET_DOI_PREFIXES)


# 2026-12-26: OpenAlex's own "type" of a work, for records that describe or
# accompany a paper but are not one. Safe at ingestion: it is a statement about
# this record, not a guess from its title or DOI prefix. A Zenodo DOI alone
# says nothing (real papers have one too), so is_dataset_doi() is not used.
NON_PAPER_OPENALEX_TYPES = frozenset({
    'software', 'dataset', 'paratext', 'supplementary-materials', 'peer-review', 'erratum', 'retraction',
    'study-registration'})


def non_paper_type(work):
    """The OpenAlex type of `work` when it is not a paper, else None. A
    missing or unknown type is None: the work is treated as a paper."""
    kind = str(work.get('type') or '').strip().lower()
    return kind if kind in NON_PAPER_OPENALEX_TYPES else None


SKIP_REASONS = {
    'openalex_type': 'not a paper (OpenAlex type)',
    'title_pattern': 'not a paper (title)',
    'no_title': 'no title',
}


def skipped_line(work, reason, paper_id=None):
    """One skipped OpenAlex work for a run report. paper_id: the stored paper
    it matches, which is left as it is."""
    doi = (work.get('doi') or '').replace('https://doi.org/', '').lower() or None
    return {'title': (work.get('title') or '').strip() or None, 'doi': doi, 'type': work.get('type'),
            'reason': reason, 'paper_id': paper_id}


def print_skipped(lines):
    """The skipped works, for the run's output."""
    if lines:
        print(f"\nSkipped works: {len(lines)}")
    for s in lines:
        stored = f" | PaperID {s['paper_id']} is stored and was not changed" if s['paper_id'] else ''
        print(f"  {(s['title'] or '-')[:90]!r} | DOI {s['doi'] or '-'} | type {s['type'] or '-'} | "
              f"{SKIP_REASONS[s['reason']]}{stored}")


def matches_title_pattern(title):
    """Signal (a) -- returns True if `title` (trimmed) matches the
    committee/editorial/front-matter/tightened-index pattern."""
    if not title:
        return False
    return bool(TITLE_PATTERN_RE.search(title.strip()))


def matches_ieee_footer(title):
    """Signal (e) -- the IEEE copyright-footer text scraped in as the
    title."""
    if not title:
        return False
    return bool(IEEE_FOOTER_RE.search(title.strip()))


def is_known_venue_title(title, known_venue_names):
    """Signal (b) -- `title` (trimmed, case-insensitive) equals one of
    the venue names in `known_venue_names` (a set of already-lowercased,
    already-trimmed Journals.JournalName/NormalizedName values the
    caller preloaded once per run)."""
    if not title or not known_venue_names:
        return False
    return title.strip().lower() in known_venue_names


def classify_non_paper_title(title, known_venue_names=None):
    """Combines the ingestion-safe signals. Returns a short reason tag
    ('title_pattern', 'ieee_footer', 'venue_name_match') or None if the
    title doesn't match any of them -- i.e. None means "looks like a
    real paper, let it through"."""
    if matches_title_pattern(title):
        return 'title_pattern'
    if matches_ieee_footer(title):
        return 'ieee_footer'
    if is_known_venue_title(title, known_venue_names):
        return 'venue_name_match'
    return None
