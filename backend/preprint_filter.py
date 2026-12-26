"""Shared preprint-DOI detection for the two write paths that need it: the
Google Scholar scraper (ingestion-time auto-exclude, scrapers/scholar.py)
and the ORCID/OpenAlex scraper (scrapers/orcid.py), plus
reports/preprint_records_audit_2026-12-09.sql (retroactive audit over
existing rows).

IMPORTANT: the DOI-prefix list here must be kept in sync BY HAND with the
equivalent list embedded in the audit SQL file -- there is no way to share
one literal list across SQL and Python (same reasoning as
non_paper_filter.py's module docstring).

Only signal (a) below -- DOI prefix of a known preprint server -- is usable
as an ingestion-time auto-exclude. Signal (b) (ResearchPaper/Journals
"VenueType" = 'Preprint') is NOT available at scrape time: "VenueType" is
set by a LATER, separate classification pass (classification/dblp_venue.py,
verify_venue_authoritative.py, ...), never by the scrapers themselves -- so
it only exists as a retroactive-audit signal, same reasoning
non_paper_filter.py's docstring gives for its own two retroactive-only
signals.

2026-12-09 revision (second round, after the re-audit review): a preprint-
prefixed DOI is NOT, on its own, proof the paper itself was never
published -- PaperID 4742 carries a 10.48550 (arXiv) DOI but is actually
published in CMC (Computers, Materials & Continua); the DOI is simply an
earlier preprint version's identifier that stuck. Auto-stamping on the DOI
prefix alone would wrongly exclude a published, counted paper. Use
should_auto_exclude_preprint()/preprint_doi_needs_review() below, not
is_preprint_doi() directly, for the ingestion-time decision:
  - should_auto_exclude_preprint(doi, venue_name): stamp only when the DOI
    is on a preprint prefix AND the scraped venue is empty/missing OR
    itself names a preprint server (arXiv, ResearchGate, ...) -- never when
    the venue names a real journal/conference (4742's shape).
  - Zenodo (10.5281) is treated as review-only and NEVER auto-stamped,
    regardless of venue: a Zenodo DOI commonly archives a dataset/preprint
    copy ALONGSIDE a genuinely published paper, so it's weaker evidence
    than the other prefixes.
  - preprint_doi_needs_review(doi, venue_name): True exactly when a DOI on
    any preprint-related prefix (including Zenodo) was NOT auto-stamped --
    the ingestion-time "log for review" case.
"""
import re

from doi_pipeline.normalize import normalize_doi

# Registrant prefixes of known preprint servers. Each entry is a DOI
# registrant prefix only (no trailing slash) -- normalize_doi() already
# lowercases and strips wrappers/trailing punctuation before comparison.
PREPRINT_DOI_PREFIXES = (
    '10.21203',  # Research Square
    '10.20944',  # Preprints.org
    '10.48550',  # arXiv
    '10.1101',   # bioRxiv / medRxiv
    '10.2139',   # SSRN
    '10.31219',  # OSF Preprints
    '10.31234',  # PsyArXiv
    '10.31235',  # SocArXiv
    '10.31222',  # OSF (socarxiv alt / osf.io family)
    '10.36227',  # TechRxiv
    '10.22541',  # Authorea
    '10.13140',  # ResearchGate
    '10.7287',   # PeerJ Preprints (the journal PeerJ is 10.7717)
)
_PREPRINT_DOI_PREFIX_SLASH = tuple(p + '/' for p in PREPRINT_DOI_PREFIXES)

# Never auto-stamped -- always review-only, regardless of venue. See the
# module docstring's 2026-12-09 revision note.
REVIEW_ONLY_DOI_PREFIXES = (
    '10.5281',  # Zenodo
)
_REVIEW_ONLY_DOI_PREFIX_SLASH = tuple(p + '/' for p in REVIEW_ONLY_DOI_PREFIXES)

# Venue-name check re-using signal (c)'s pattern (see
# reports/preprint_records_audit_2026-12-09.sql) -- a scraped venue string
# that ITSELF names a preprint server is ingestion-time-computable evidence
# the paper really is a preprint, as opposed to an empty venue (also
# treated as preprint-like, since there's nothing contradicting the DOI) or
# a real journal/conference name (contradicting evidence -- PaperID 4742's
# shape).
_PREPRINT_VENUE_NAME_RE = re.compile(
    r'arxiv|biorxiv|medrxiv|ssrn|research\s+square|preprints\.org|'
    r'techrxiv|authorea|researchgate|zenodo|peerj\s+preprints',
    re.IGNORECASE,
)


def is_preprint_doi(doi):
    """Signal (a) -- True if `doi` normalizes to a DOI whose registrant
    prefix belongs to a known (auto-stampable) preprint server. Does NOT
    include the review-only prefixes (is_review_only_preprint_doi())."""
    normalized = normalize_doi(doi)
    if not normalized:
        return False
    return normalized.startswith(_PREPRINT_DOI_PREFIX_SLASH)


def is_review_only_preprint_doi(doi):
    """True if `doi` is on a prefix that must never be auto-stamped (e.g.
    Zenodo) -- always surfaced for human review instead."""
    normalized = normalize_doi(doi)
    if not normalized:
        return False
    return normalized.startswith(_REVIEW_ONLY_DOI_PREFIX_SLASH)


def should_auto_exclude_preprint(doi, venue_name):
    """Ingestion-time auto-exclude decision. True only when BOTH:
      1. `doi` is on an auto-stampable preprint prefix (is_preprint_doi()
         -- never a review-only prefix like Zenodo), AND
      2. the scraped `venue_name` is empty/missing, or itself names a
         preprint server.
    False whenever the venue names an actual journal/conference (PaperID
    4742's shape) -- that combination is a published, counted paper that
    merely carries a preprint-server DOI for an earlier version."""
    if not is_preprint_doi(doi):
        return False
    if not venue_name or not venue_name.strip():
        return True
    return bool(_PREPRINT_VENUE_NAME_RE.search(venue_name))


def preprint_doi_needs_review(doi, venue_name):
    """True exactly when `doi` is on ANY preprint-related prefix (including
    review-only ones) but should_auto_exclude_preprint() did not stamp it
    -- the ingestion-time "flag for human review, do not stamp" case."""
    on_any_preprint_prefix = is_preprint_doi(doi) or is_review_only_preprint_doi(doi)
    if not on_any_preprint_prefix:
        return False
    return not should_auto_exclude_preprint(doi, venue_name)
