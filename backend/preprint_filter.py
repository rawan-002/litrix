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
"""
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
)
_PREPRINT_DOI_PREFIX_SLASH = tuple(p + '/' for p in PREPRINT_DOI_PREFIXES)


def is_preprint_doi(doi):
    """Signal (a) -- True if `doi` normalizes to a DOI whose registrant
    prefix belongs to a known preprint server."""
    normalized = normalize_doi(doi)
    if not normalized:
        return False
    return normalized.startswith(_PREPRINT_DOI_PREFIX_SLASH)
