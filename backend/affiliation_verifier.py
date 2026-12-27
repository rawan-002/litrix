"""Decide whether each ResearchPaper was actually authored under Al-Baha
University affiliation, vs. attributed to an Al-Baha researcher who wrote it
while at another institution.

The Scholar scraper pulls every paper off a researcher's profile, including
work from before they joined Al-Baha (PhD/postdoc elsewhere, visiting
positions). NCAAA reporting needs the dashboard to count only papers truly
authored under Al-Baha, so this labels each one.

Verification cascades through tiers (cheapest/most reliable first), stopping
at the first conclusive answer: OpenAlex by DOI, then Crossref by DOI, then
the publisher's HTML landing page, then (IEEE DOIs only) a real headless
browser render of the IEEE Xplore page, then an Unpaywall OA PDF scan.
Anything left unresolved is marked pending-review for a human. Each tier
looks for "Al-Baha University" (and dash/space/no-dash/Arabic variants) or
the definitive Scopus AF-ID / ROR identifiers.

The browser tier exists because IEEE Xplore's document page is a JS-only
Angular SPA: a plain HTTP GET gets back a bot-challenge stub (empirically:
HTTP 202, ~2KB, zero author data), so the HTML tier can never resolve it.
A real browser isn't blocked the same way, and the rendered page embeds the
full per-author affiliation array as JSON (the same data IEEE's own UI reads
to populate the on-hover author tooltip) — so no hover/click simulation is
needed, just a page load + a JSON extraction. Requires Chrome + the
`selenium` package; degrades to inconclusive (not a false negative) if
either is missing.

Two things are deliberate and easy to break: a network/API failure leaves a
paper NULL rather than marking it not-Al-Baha (a retry picks it up), and a
"not Al-Baha" verdict is only returned when a tier actually had affiliation
data to inspect — never on missing data. Per-paper transactions, polite
per-API rate limiting, and idempotent (re-runs skip verified papers unless
--re-verify). Run with --dry-run / --apply / --report; see argparse --help
for the source/tier/scope flags.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from io import BytesIO
from typing import Any, Optional

import psycopg2
from psycopg2.extras import RealDictCursor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import affiliation_context  # noqa: E402
from analytics.display_name import decode_linked_user_display_names  # noqa: E402
from doi_pipeline.identity_match import doi_identity_match  # noqa: E402
from doi_pipeline.normalize import normalize_doi, title_tokens  # noqa: E402

try:
    import requests
except ImportError:
    print("ERROR: 'requests' library not installed. Run: pip install requests")
    sys.exit(1)


# DB connection priority: env var DATABASE_URL > Django settings.
# Stored as kwargs (cleaner than DSN string — avoids quoting issues with
# passwords containing special chars, and lets us handle empty PORT properly).
DB_KWARGS: dict[str, Any] = {}
DATABASE_URL = os.environ.get('DATABASE_URL')

if DATABASE_URL:
    # psycopg2 accepts a URL string directly via connect(dsn=URL)
    DB_KWARGS = {'dsn': DATABASE_URL}
else:
    # Load from Django settings
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'litrix_backend.settings')
        import django
        django.setup()
        from django.conf import settings
        db = settings.DATABASES['default']
        DB_KWARGS = {
            'host':     db['HOST'],
            'port':     int(db.get('PORT') or 5432),
            'dbname':   db['NAME'],
            'user':     db['USER'],
            'password': db['PASSWORD'],
        }
        # Forward SSL mode if Django config specified it (Neon requires it)
        opts = db.get('OPTIONS', {}) or {}
        if opts.get('sslmode'):
            DB_KWARGS['sslmode'] = opts['sslmode']
    except Exception as e:
        print('ERROR: Could not load DB config. Set DATABASE_URL env var.')
        print(f'Detail: {e}')
        sys.exit(1)

# Contact for OpenAlex/Crossref "polite pool" (faster + more reliable)
CONTACT_EMAIL = os.environ.get('LITRIX_CONTACT_EMAIL', 'ra20awn@gmail.com')
USER_AGENT = f'Litrix-AffiliationVerifier/1.0 (mailto:{CONTACT_EMAIL})'

# Rate limits (seconds between requests per API)
OPENALEX_DELAY = 0.1   # 10 req/sec — well under the 10/sec limit
CROSSREF_DELAY = 0.05  # 20 req/sec — under the 50/sec limit
UNPAYWALL_DELAY = 0.1
PDF_DOWNLOAD_TIMEOUT = 10       # was 30 — a landing page that hasn't started
                               # streaming a PDF in 10s won't in 30 either
API_TIMEOUT = 15
PUBLISHER_HTML_TIMEOUT = 8     # publisher landing pages; short so one slow/
                               # bot-walled host can't stall the batch
IEEE_BROWSER_TIMEOUT = 12      # headless render budget for the IEEE tier

# Al-Baha detection patterns (case-insensitive regex). Expanded synonym set:
# covers spacing (Al Baha / Al-Baha / Albaha), common misspellings (Bahah,
# Bahaa, Baaha), the abbreviated "Univ.", the "University of ..." word order,
# and Arabic ة/ه ending variants. Anchored on "<albaha> + univ" (or the Arabic
# جامعة) so a stray "Baha" alone never matches.
_BAHA = r'(?:baha|bahah|bahaa|baaha)'
ALBAHA_NAME_PATTERNS = [
    rf'al[\s\-]?{_BAHA}\s+univ',            # Al-Baha / Al Baha / Albaha (+typos) University/Univ.
    rf'univ\w*\s+of\s+al[\s\-]?{_BAHA}',    # University of Al-Baha
    rf'al[\s\-]?{_BAHA}\s+(?:college|faculty)',  # Al-Baha College/Faculty (some records name it so)
    # Department Attribution Slice 3 (r3): "AI-Baha"/"AI Baha" -- a capital-I OCR/typo
    # confusion of lowercase "l" in "Al-Baha" (the two glyphs are
    # identical in many fonts/scans). Deliberately NARROWER than the
    # "al[\s\-]?{_BAHA}" patterns above -- only accepted immediately
    # before "univ..." (word-boundaried on "univ", same as the Al- form),
    # never before "college"/"faculty" -- so a bare "AI-Baha" (no
    # following university) and an unrelated "AI ..." string (no "baha"
    # immediately after) never match.
    rf'\bai[\s\-]?{_BAHA}\s+univ',          # AI-Baha / AI Baha University (OCR/typo variant)
    r'جامع[ةه]\s*الباح[ةه]',                # جامعة الباحة (+ ة/ه variants)
    r'كلي[ةه].{0,40}الباح[ةه]',             # كلية ... الباحة
]
# Exact institutional identifiers (substring match) — the most decisive signal.
# Phase 3.4 Slice 2: '0270eb240' was removed -- it does NOT resolve to Al-Baha
# University in OpenAlex (verified empirically: OpenAlex's actual Al-Baha
# institution is I52207611 / ror.org/0403jak37, ~8,384 works). `git log -S`
# traced '0270eb240' to its introduction in d405c5e (2026-06-09, the original
# verifier commit) with no source citation and no later verification against
# live OpenAlex/ROR data across the two subsequent rewrites (1e2c2e4, 95c40e8)
# that carried it forward unchanged -- it appears to have been an unverified
# placeholder that was never actually correct.
ALBAHA_IDENTIFIERS = [
    '60104698',    # Scopus Affiliation ID
    '0403jak37',   # ROR ID (ror.org/0403jak37) -- verified against OpenAlex
    'I52207611',   # OpenAlex Institution ID -- verified against OpenAlex
    'grid.449644', # GRID ID (legacy, maps to the ROR)
]

# Verification-algorithm version, stamped into every result's details as
# `verifier_version`. Bump it whenever the decision logic changes so we can tell
# which papers were verified by an OLDER algorithm and re-verify only those (the
# resume path re-picks any paper whose stored version != this). History:
#   1.x  linear cascade, OpenAlex-first, DOI required
#   2.x  (unreleased) venue work
#   3.0.0  authority model (official decisive / supporting = evidence only),
#          no-DOI title resolution, decision_basis + evidence_trail, Strict/Perf.
VERIFIER_VERSION = '3.0.0'

# Phase 3.4 Slice 1: a SEPARATE, non-resume audit marker, bumped whenever the
# DECISION LOGIC changes without bumping VERIFIER_VERSION itself. Deliberately
# NEVER read by fetch_pending_papers()'s resume clause (that stays keyed on
# verifier_version only) — bumping this must never retrigger the sync chain's
# automatic resume-based mass re-verify (accounts/sync_views.py's two
# `--apply --source {Scholar,OpenAlex}` steps, 1800s timeout each, no
# --limit/--years, so "version mismatch" there would re-pick the ENTIRE
# historical backlog, not just the new rows a scrape just inserted). Lets an
# operator find exactly which rows were decided by this fix via
# `VerificationDetails->>'logic_revision'`, independent of the resume
# mechanism.
# r2 (Phase 3.4 Slice 2): ALBAHA_IDENTIFIERS fix -- removed the never-
# verified '0270eb240', added the OpenAlex-verified ROR/institution-ID
# pair ('0403jak37' / 'I52207611'). Changes what detect_albaha_in_text()
# matches, so it's a decision-logic change like r1 -- bumped for the same
# audit reason, still never read by fetch_pending_papers()'s resume clause.
# r3 (Department Attribution Slice 3): added the "AI-Baha"/"AI Baha"
# OCR/typo pattern (capital-I confusion of lowercase "l") to
# ALBAHA_NAME_PATTERNS, accepted only immediately before "univ...".
# Another detect_albaha_in_text() matching change, same audit treatment
# as r1/r2.
# r4 (author identity check, 2026-12-23): a TRUE verdict is also checked
# against the paper's linked members (see apply_identity_check()). When the
# Al-Baha author is a namesake, the paper goes to pending-review instead.
# r5 (2026-12-28): in the publisher full text and the PDF, Al-Baha inside a
# thank-you or funding sentence is not an address (affiliation_context.py). A
# paper with only such matches goes to pending-review (acknowledgement_only),
# never TRUE on that text and never FALSE.
# r6 (2026-12-28): JSON-LD counts only an author's, creator's or contributor's
# affiliation. Al-Baha as funder, publisher or in any other field does not.
LOGIC_REVISION = '3.0.0-r6'

# Logging
# Security fix (2026-12-07): basicConfig() configures the ROOT logger, not
# just this module's -- calling it here, at import time, used to mean that
# merely IMPORTING this module (researcher_views.py's in-process
# `from affiliation_verifier import ...`, or scrapers/manual.py's lazy
# import) silently turned on INFO-level logging for every third-party
# library's logger in that same process, for the rest of its lifetime --
# including httpx, whose default INFO request log line embeds the full
# request URL (and citations/openalex_client.py puts api_key/mailto in the
# query string). Deferred into main()'s own CLI entry point below, so only
# a real `python affiliation_verifier.py ...` invocation enables it --
# importing this module now has no logging side effect at all.
log = logging.getLogger('verifier')

# Phase 3.4 Slice 2: quiet pypdf/PyPDF2's own INFO-level chatter (e.g.
# "Ignoring wrong pointing object", "Multiple definitions in dictionary at
# byte ... for key /ProcSet") without touching our own 'verifier' logger's
# level -- these libraries log through their own named loggers, which a
# CLI run's main()-time `logging.basicConfig()` would otherwise leave at
# the root level. Safe to pin at import time (unlike basicConfig itself):
# this only sets these two loggers' OWN level, never the root's.
logging.getLogger('pypdf').setLevel(logging.ERROR)
logging.getLogger('PyPDF2').setLevel(logging.ERROR)


# Phase 3.4 Slice 1: real OpenAlex/Crossref records sometimes spell
# "Al-Baha" with a Unicode dash variant (U+2010 HYPHEN, U+2011 NON-BREAKING
# HYPHEN, U+2012 FIGURE DASH, U+2013 EN DASH, U+2014 EM DASH, U+2015
# HORIZONTAL BAR, U+2212 MINUS SIGN) or a non-ASCII space (NBSP and the
# various fixed-width Unicode spaces) instead of a plain ASCII '-' or ' ' --
# the existing `[\s\-]?` pattern class only recognizes the ASCII forms, so
# those records were silently missed. Normalize both to their ASCII
# equivalents, then apply NFKC (handles remaining compatibility variants --
# accents, ligatures, fullwidth forms) before matching.
# Built from explicit codepoints (never a literal Unicode character typed
# directly into this source file) -- precisely so no lookalike character
# can hide in this file the same way one hid in the affiliation records
# this fix targets.
_DASH_CODEPOINTS = [0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212]
_DASH_TO_HYPHEN = str.maketrans({chr(c): '-' for c in _DASH_CODEPOINTS})
_SPACE_CODEPOINTS = [
    0x00a0, 0x1680, 0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006,
    0x2007, 0x2008, 0x2009, 0x200a, 0x202f, 0x205f, 0x3000,
]
_SPACE_TO_ASCII_SPACE = str.maketrans({chr(c): ' ' for c in _SPACE_CODEPOINTS})


def _normalize_for_albaha_match(text: str) -> str:
    """Dash/space Unicode-variant normalization + NFKC, applied before
    Al-Baha pattern matching. Order matters: NFKC alone does NOT fold the
    dash variants (U+2010-U+2015, U+2212) to ASCII '-' -- Unicode treats
    them as canonically distinct from U+002D -- so they need an explicit
    translation first; most Unicode spaces DO have an NFKC compatibility
    decomposition to U+0020, but the explicit translation is kept too so
    this doesn't silently depend on that decomposition staying as-is."""
    text = text.translate(_DASH_TO_HYPHEN).translate(_SPACE_TO_ASCII_SPACE)
    return unicodedata.normalize('NFKC', text)


def detect_albaha_in_text(text: Optional[str]) -> Optional[str]:
    """Return the matched substring if Al-Baha is detected, else None.
    Short-circuits on the first match to stay cheap."""
    if not text:
        return None
    text_lower = _normalize_for_albaha_match(text).lower()
    for pat in ALBAHA_NAME_PATTERNS:
        m = re.search(pat, text_lower)
        if m:
            return m.group(0)
    for ident in ALBAHA_IDENTIFIERS:
        if ident.lower() in text_lower:
            return ident
    return None


def _find_printed_address(text: str) -> tuple[Optional[bool], dict[str, Any]]:
    """Al-Baha in running text (publisher full text, PDF): every match is
    looked at, because the first one can be a thank-you or funding sentence.

    (True, evidence)   at least one match is an address
    (None, evidence)   only thank-you/funding matches, reason acknowledgement_only
    (False, {})        Al-Baha is not in the text"""
    text = _normalize_for_albaha_match(text)
    patterns = ALBAHA_NAME_PATTERNS + [re.escape(i) for i in ALBAHA_IDENTIFIERS]
    spans = sorted({m.span() for p in patterns for m in re.finditer(p, text, re.IGNORECASE)})
    if not spans:
        return False, {}
    address, thanked = affiliation_context.first_address(text, spans)
    start, end = address or spans[0]
    evidence = {
        'matched_substring': text[start:end].lower(),
        'matched_context': text[max(0, start - 80):end + 80][:300],
    }
    if thanked:
        evidence['acknowledgement_matches'] = thanked
    if address:
        return True, evidence
    return None, {'reason': 'acknowledgement_only', **evidence}


# Tier 1: OpenAlex by DOI.

def verify_via_openalex(doi: str) -> tuple[Optional[bool], dict[str, Any]]:
    """Look up the DOI in OpenAlex and inspect authorships[].institutions[].
    Returns (verified, evidence) where verified is True (Al-Baha confirmed),
    False (checked, no Al-Baha — exclude), or None (API failed, retry later
    without marking)."""
    if not doi:
        return None, {'reason': 'no_doi'}

    clean_doi = doi.strip()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if clean_doi.lower().startswith(prefix):
            clean_doi = clean_doi[len(prefix):]

    url = f'https://api.openalex.org/works/doi:{clean_doi}'
    try:
        r = requests.get(url, headers={'User-Agent': USER_AGENT}, timeout=API_TIMEOUT)
        if r.status_code == 404:
            return None, {'reason': 'openalex_not_found', 'http_code': 404}
        if r.status_code != 200:
            return None, {'reason': f'openalex_http_{r.status_code}'}
        data = r.json()
    except requests.RequestException as e:
        return None, {'reason': 'openalex_network', 'detail': str(e)[:200]}
    except ValueError as e:  # JSON decode
        return None, {'reason': 'openalex_invalid_json', 'detail': str(e)[:200]}

    authorships = data.get('authorships') or []
    if not authorships:
        return None, {'tier': 'openalex', 'reason': 'openalex_no_authorships'}

    # Tier B may DECIDE "not Al-Baha" only when the affiliation data is COMPLETE
    # — every author carries SOME affiliation data, either a resolved
    # institutions[] entry or a raw_affiliation_strings[] entry (Phase 3.4
    # Slice 1: OpenAlex sometimes fails to resolve an author's raw string to
    # a known institution — e.g. "Faculty of Computing and Information,
    # Al-Baha University" never got linked to institutions[] for PaperID
    # 7960/6099's OpenAlex records — so institutions[] alone understates
    # completeness and, worse, understates evidence: the raw string itself
    # may already name Al-Baha even though institutions[] doesn't). OpenAlex
    # copies affiliations from Crossref/publishers (it doesn't invent them),
    # so a complete author×affiliation-data list with no Al-Baha is a strong
    # signal. If ANY author has neither, the data is partial -> inconclusive
    # (None), never a verdict.
    n_authors = len(authorships)
    n_with_data = 0
    for auth in authorships:
        insts = auth.get('institutions') or []
        raw_strings = [s for s in (auth.get('raw_affiliation_strings') or []) if s and s.strip()]
        if insts or raw_strings:
            n_with_data += 1
        author_name = (auth.get('author') or {}).get('display_name', '')
        for inst in insts:
            inst_name = inst.get('display_name', '') or ''
            ror = inst.get('ror', '') or ''
            country = inst.get('country_code', '') or ''
            match = detect_albaha_in_text(inst_name) or detect_albaha_in_text(ror)
            if match:
                return True, {
                    'tier': 'openalex',
                    'matched_author':      author_name,
                    'matched_institution': inst_name,
                    'ror':                 ror,
                    'country':             country,
                    'matched_substring':   match,
                }
        for raw in raw_strings:
            match = detect_albaha_in_text(raw)
            if match:
                return True, {
                    'tier': 'openalex',
                    'matched_author':          author_name,
                    'matched_raw_affiliation': raw,
                    'matched_substring':       match,
                }

    if not (n_authors > 0 and n_with_data == n_authors):
        return None, {'tier': 'openalex', 'reason': 'openalex_incomplete_affiliations',
                      'authors': n_authors, 'authors_with_institution': n_with_data}
    return False, {
        'tier': 'openalex',
        'reason': 'no_albaha_complete_affiliations',
        'authors': n_authors,
        'authors_with_institution': n_with_data,
    }


# Tier 2: Crossref by DOI (fallback).

def verify_via_crossref(doi: str) -> tuple[Optional[bool], dict[str, Any]]:
    """Same contract as verify_via_openalex but uses Crossref's metadata."""
    if not doi:
        return None, {'reason': 'no_doi'}

    clean_doi = doi.strip()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if clean_doi.lower().startswith(prefix):
            clean_doi = clean_doi[len(prefix):]

    url = f'https://api.crossref.org/works/{clean_doi}'
    try:
        r = requests.get(url, headers={'User-Agent': USER_AGENT}, timeout=API_TIMEOUT)
        if r.status_code == 404:
            return None, {'reason': 'crossref_not_found'}
        if r.status_code != 200:
            return None, {'reason': f'crossref_http_{r.status_code}'}
        msg = (r.json() or {}).get('message', {})
    except requests.RequestException as e:
        return None, {'reason': 'crossref_network', 'detail': str(e)[:200]}
    except ValueError as e:
        return None, {'reason': 'crossref_invalid_json', 'detail': str(e)[:200]}

    authors = msg.get('author') or []
    if not authors:
        return None, {'tier': 'crossref', 'reason': 'crossref_no_authors'}

    # Tier B decides "not Al-Baha" only when COMPLETE — every author carries an
    # affiliation string. Crossref very often omits affiliations, so a partial
    # list stays inconclusive (None); only a full author×affiliation list with
    # no Al-Baha is a verdict.
    n_authors = len(authors)
    n_with_aff = 0
    for auth in authors:
        author_name = f"{auth.get('given', '')} {auth.get('family', '')}".strip()
        affs = [a.get('name', '') or '' for a in (auth.get('affiliation') or [])]
        if any(a.strip() for a in affs):
            n_with_aff += 1
        for aff_name in affs:
            match = detect_albaha_in_text(aff_name)
            if match:
                return True, {
                    'tier': 'crossref',
                    'matched_author':      author_name,
                    'matched_affiliation': aff_name,
                    'matched_substring':   match,
                }

    if not (n_authors > 0 and n_with_aff == n_authors):
        return None, {'tier': 'crossref', 'reason': 'crossref_incomplete_affiliations',
                      'authors': n_authors, 'authors_with_affiliation': n_with_aff}
    return False, {
        'tier': 'crossref',
        'reason': 'no_albaha_complete_affiliations',
        'authors': n_authors,
        'authors_with_affiliation': n_with_aff,
    }


# Tier 5 (PDF) helpers — see verify_via_pdf below. Last resort: only reached
# if openalex/crossref/publisher_html/ieee_browser were all inconclusive.

def _import_pdf_lib():
    """Lazy-import the PDF library so the verifier still runs Tier 1+2 even
    if pypdf isn't installed."""
    try:
        import pypdf  # modern fork of PyPDF2
        return pypdf
    except ImportError:
        try:
            import PyPDF2 as pypdf
            return pypdf
        except ImportError:
            return None


def verify_via_pdf(doi: str) -> tuple[Optional[bool], dict[str, Any]]:
    """Find the OA PDF via Unpaywall, download it (capped ~10MB), read the
    first two pages (affiliations live on page 1) and look for Al-Baha."""
    if not doi:
        return None, {'reason': 'no_doi'}

    pypdf = _import_pdf_lib()
    if pypdf is None:
        return None, {'reason': 'pypdf_not_installed'}

    clean_doi = doi.strip()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if clean_doi.lower().startswith(prefix):
            clean_doi = clean_doi[len(prefix):]

    # Step 1: ask Unpaywall for the OA PDF URL
    try:
        unpw_url = f'https://api.unpaywall.org/v2/{clean_doi}?email={CONTACT_EMAIL}'
        r = requests.get(unpw_url, timeout=API_TIMEOUT)
        if r.status_code != 200:
            return None, {'reason': f'unpaywall_http_{r.status_code}'}
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        return None, {'reason': 'unpaywall_failed', 'detail': str(e)[:200]}

    best_oa = data.get('best_oa_location') or {}
    pdf_url = best_oa.get('url_for_pdf') or best_oa.get('url')
    if not pdf_url:
        return None, {'reason': 'no_oa_pdf_available'}

    # Step 2: download (streamed, abort if too big)
    try:
        pdf_resp = requests.get(
            pdf_url,
            timeout=PDF_DOWNLOAD_TIMEOUT,
            stream=True,
            headers={'User-Agent': USER_AGENT},
            allow_redirects=True,
        )
        if pdf_resp.status_code != 200:
            return None, {'reason': f'pdf_http_{pdf_resp.status_code}', 'url': pdf_url[:200]}

        # Guard #1: Content-Type. Many "OA PDF" URLs actually serve an HTML
        # landing/paywall/interstitial page. Feeding that to pypdf throws
        # "invalid pdf header b'<!DOC'" — a noisy false failure. Bail early
        # when the server clearly says it's HTML.
        content_type = (pdf_resp.headers.get('Content-Type') or '').lower()
        if 'text/html' in content_type:
            return None, {'reason': 'pdf_url_served_html',
                          'content_type': content_type[:60], 'url': pdf_url[:200]}

        # Cap at 10 MB to protect memory
        MAX_BYTES = 10 * 1024 * 1024
        chunks = []
        downloaded = 0
        for chunk in pdf_resp.iter_content(8192):
            chunks.append(chunk)
            downloaded += len(chunk)
            if downloaded > MAX_BYTES:
                return None, {'reason': 'pdf_too_large', 'bytes': downloaded}
        pdf_bytes = b''.join(chunks)
    except requests.RequestException as e:
        return None, {'reason': 'pdf_download_failed', 'detail': str(e)[:200]}

    # Guard #2: magic bytes. Content-Type can lie (or be absent); the only
    # reliable signal is the file itself. A real PDF starts with "%PDF".
    # Anything else (HTML, an error page, a redirect body) is not parseable.
    if not pdf_bytes.startswith(b'%PDF'):
        return None, {'reason': 'not_a_pdf',
                      'first_bytes': pdf_bytes[:8].decode('latin-1', 'replace'),
                      'url': pdf_url[:200]}

    # Step 3: extract text from first 2 pages
    try:
        reader = pypdf.PdfReader(BytesIO(pdf_bytes))
        text = ''
        for page in reader.pages[:2]:
            try:
                text += (page.extract_text() or '') + '\n'
            except Exception:
                continue
    except Exception as e:
        return None, {'reason': 'pdf_parse_failed', 'detail': str(e)[:200]}

    # Step 4: detection
    found, evidence = _find_printed_address(text)
    if evidence:
        return found, {
            'tier': 'pdf',
            'pdf_url': pdf_url[:300],
            **evidence,
            'text_length': len(text),
        }

    return False, {
        'tier': 'pdf',
        'pdf_url': pdf_url[:300],
        'reason': 'pdf_no_albaha',
        'text_length': len(text),
    }


# Tier 4: a real (headless) browser render for JS-only publishers. IEEE
# Xplore's document page is an Angular SPA -- a plain `requests.get()` (used
# by Tier 3 below) gets back a bot-challenge stub (HTTP 202, ~2KB, no author
# data at all; verified empirically against a live DOI). A real browser
# executing the page's JS is not detected the same way and gets the full
# page -- and the author affiliations are sitting there as a clean JSON
# array (`"authors":[{"name":...,"affiliation":[...]}]`) that IEEE's own UI
# reads to populate the on-hover author tooltip. So no hover/click
# simulation is needed: load the page, pull that JSON straight out of the
# rendered HTML.
#
# Scoped to IEEE DOI prefixes only -- other blocked-by-scraping publishers
# would need their own JSON/selector research before being added here.

IEEE_DOI_PREFIXES = ('10.1109/', '10.1049/')  # IEEE + IET (co-published via Xplore)

_selenium_driver = None  # lazy singleton -- one browser reused across the whole run


def _get_selenium_driver():
    """Start (once) a headless Chrome for the IEEE render tier. Returns None
    if selenium/Chrome isn't available -- callers must degrade gracefully,
    same as the pypdf/bs4 lazy imports elsewhere in this file."""
    global _selenium_driver
    if _selenium_driver is not None:
        return _selenium_driver
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
    except ImportError:
        return None

    opts = Options()
    opts.add_argument('--headless=new')
    opts.add_argument('--disable-blink-features=AutomationControlled')
    opts.add_argument('--window-size=1400,1000')
    opts.add_argument(
        'user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36')
    try:
        _selenium_driver = webdriver.Chrome(options=opts)
    except Exception:
        return None

    import atexit
    atexit.register(lambda: _selenium_driver.quit())
    return _selenium_driver


def _extract_ieee_authors_json(html: str) -> Optional[list]:
    """Pull the `"authors":[{"name":...,"affiliation":[...]}, ...]` array out
    of IEEE's rendered page HTML via bracket-matching (it's embedded inside a
    larger JS object literal, not standalone JSON, so a full-document
    json.loads() won't work)."""
    idx = html.find('"authors":[{"name"')
    if idx < 0:
        return None
    start = html.find('[', idx)
    depth, end = 0, None
    for i in range(start, min(start + 20000, len(html))):
        if html[i] == '[':
            depth += 1
        elif html[i] == ']':
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end is None:
        return None
    try:
        return json.loads(html[start:end])
    except json.JSONDecodeError:
        return None


def verify_via_ieee_browser(doi: str) -> tuple[Optional[bool], dict[str, Any]]:
    """Render the IEEE Xplore page in a real headless browser and inspect the
    embedded per-author affiliation JSON. Same (verified, evidence) contract
    as the other tiers."""
    if not doi:
        return None, {'reason': 'no_doi'}
    clean_doi = doi.strip()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if clean_doi.lower().startswith(prefix):
            clean_doi = clean_doi[len(prefix):]
    if not clean_doi.lower().startswith(IEEE_DOI_PREFIXES):
        return None, {'reason': 'not_ieee_doi'}

    driver = _get_selenium_driver()
    if driver is None:
        return None, {'reason': 'selenium_unavailable'}

    try:
        from selenium.webdriver.support.ui import WebDriverWait
        driver.get(f'https://doi.org/{clean_doi}')
        try:
            WebDriverWait(driver, IEEE_BROWSER_TIMEOUT).until(
                lambda d: '"authors":[' in d.page_source
                or 'ieeexplore.ieee.org' not in d.current_url
            )
        except Exception:
            pass  # fall through -- we still try to read whatever loaded
        current_url = driver.current_url
        if 'ieeexplore.ieee.org' not in current_url:
            return None, {'reason': 'not_ieee_after_redirect', 'url': current_url[:200]}
        html = driver.page_source
    except Exception as e:
        return None, {'reason': 'browser_failed', 'detail': str(e)[:200]}

    authors = _extract_ieee_authors_json(html)
    if authors is None:
        return None, {'reason': 'no_authors_json_found', 'url': current_url[:200]}

    affiliations_seen = 0
    for a in authors:
        name = a.get('name', '') if isinstance(a, dict) else ''
        for aff in (a.get('affiliation') or []) if isinstance(a, dict) else []:
            if aff:
                affiliations_seen += 1
            match = detect_albaha_in_text(aff)
            if match:
                return True, {
                    'tier': 'ieee_browser',
                    'matched_author': name,
                    'matched_affiliation': aff,
                    'matched_substring': match,
                    'url': current_url[:300],
                }

    if affiliations_seen == 0:
        return None, {'tier': 'ieee_browser', 'reason': 'no_affiliations_in_json',
                       'url': current_url[:200]}
    return False, {
        'tier': 'ieee_browser',
        'reason': 'no_albaha_in_affiliations',
        'authors_count': len(authors),
        'affiliations_seen': affiliations_seen,
        'url': current_url[:300],
    }


# Tier 3: the publisher's HTML landing page. Unlike the PDF tier it sees the
# page's structured metadata — citation/Dublin Core meta tags, JSON-LD, and
# publisher-specific affiliation selectors — falling back to a full-text
# scan. This also catches affiliations hidden behind a "show more authors"
# toggle: they're in the raw HTML, just not rendered until JS unhides them.

_JSONLD_AUTHOR_KEYS = {'author', 'creator', 'contributor'}
# Never an author of this paper: who paid for it or published it, and other works.
_JSONLD_SKIPPED_KEYS = {
    'funder', 'funding', 'sponsor', 'publisher', 'sourceOrganization', 'provider', 'editor',
    'citation', 'isBasedOn', 'isPartOf', 'hasPart', 'isRelatedTo', 'itemListElement',
    'mentions', 'about', 'subjectOf', 'review', 'reviews', 'comment',
}


def _search_jsonld_for_albaha(data: Any) -> Optional[dict]:
    """Al-Baha in the `affiliation` of an author, creator or contributor.
    Anywhere else in the JSON-LD (funder, publisher, abstract, ...) the name is
    not an address. MDPI-style pages list people in @graph and point to them
    with {"@id": ...}; those pointers are followed."""
    nodes: dict[str, list] = {}
    stack = [data]
    while stack:
        obj = stack.pop()
        if isinstance(obj, dict):
            if isinstance(obj.get('@id'), str) and len(obj) > 1:
                nodes.setdefault(obj['@id'], []).append(obj)
            stack.extend(obj.values())
        elif isinstance(obj, list):
            stack.extend(obj)
    followed = set()

    def walk(obj, path, in_author, in_affiliation):
        if isinstance(obj, str):
            match = detect_albaha_in_text(obj) if in_affiliation else None
            return {'path': path, 'matched': match, 'text': obj[:200]} if match else None
        if isinstance(obj, list):
            children = [(item, f'{path}[{i}]', in_author, in_affiliation) for i, item in enumerate(obj)]
        elif isinstance(obj, dict):
            children = [(v, f'{path}.{k}', in_author or k in _JSONLD_AUTHOR_KEYS,
                         in_affiliation or (in_author and k == 'affiliation'))
                        for k, v in obj.items() if k not in _JSONLD_SKIPPED_KEYS]
            ref = obj.get('@id')
            if in_author and isinstance(ref, str) and (ref, in_affiliation) not in followed:
                followed.add((ref, in_affiliation))
                children += [(node, f'{path}->{ref}', in_author, in_affiliation)
                             for node in nodes.get(ref, []) if node is not obj]
        else:
            return None
        return next((found for child in children if (found := walk(*child))), None)

    return walk(data, '$', False, False)


def _looks_like_xml(html: str, content_type: str = '') -> bool:
    """Phase 3.4 Slice 2: True if the fetched page is actually XML, not
    HTML -- an XML Content-Type (but NOT (X)HTML — 'application/xhtml+xml'
    stays HTML, its XHTML tag soup parses fine with bs4's html parsers) or
    a literal `<?xml` prolog at the very start of the body. Some publisher
    platforms (JATS/PMC-style) serve pure XML at the doi.org redirect
    target; parsing that with an HTML parser works but triggers bs4's
    XMLParsedAsHTMLWarning, and 'xml' is the actually-correct feature for
    it anyway."""
    ct = (content_type or '').lower()
    if 'xml' in ct and 'html' not in ct:
        return True
    return (html or '').lstrip()[:100].lower().startswith('<?xml')


def verify_via_publisher_html(doi: str) -> tuple[Optional[bool], dict[str, Any]]:
    """Resolve the DOI to the publisher's page and check affiliation info,
    most reliable strategy first (meta tags, JSON-LD, selectors, full text)."""
    if not doi:
        return None, {'reason': 'no_doi'}

    # bs4 is the parser we need — lazy import so the verifier can still run
    # the other tiers if bs4 isn't installed.
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return None, {'reason': 'bs4_not_installed'}

    clean_doi = doi.strip()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if clean_doi.lower().startswith(prefix):
            clean_doi = clean_doi[len(prefix):]

    # doi.org follows redirects to the publisher's landing page
    url = f'https://doi.org/{clean_doi}'
    try:
        r = requests.get(
            url,
            allow_redirects=True,
            timeout=PUBLISHER_HTML_TIMEOUT,
            headers={
                'User-Agent': USER_AGENT,
                # Some publishers gate-keep on Accept; pretend to be a normal browser
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
            },
        )
        if r.status_code != 200:
            return None, {'reason': f'html_http_{r.status_code}', 'url': r.url[:200]}
        html = r.text
        final_url = r.url
        content_type = (r.headers.get('Content-Type') or '').lower()
    except requests.RequestException as e:
        return None, {'reason': 'html_network', 'detail': str(e)[:200]}

    # Catch obvious dead-ends early (Cloudflare challenge, captcha, etc.)
    if len(html) < 500:
        return None, {'reason': 'html_too_short', 'url': final_url[:200], 'length': len(html)}

    try:
        if _looks_like_xml(html, content_type):
            # Some publisher platforms (JATS/PMC-style) serve pure XML at
            # the doi.org landing redirect. Parsing that as HTML works but
            # emits bs4's XMLParsedAsHTMLWarning; detecting it and using the
            # 'xml' feature is both quieter and the actually-correct parser.
            soup = BeautifulSoup(html, 'xml')
        else:
            # lxml is faster than html.parser but falls back gracefully
            try:
                soup = BeautifulSoup(html, 'lxml')
            except Exception:
                soup = BeautifulSoup(html, 'html.parser')
    except Exception as e:
        return None, {'reason': 'html_parse_failed', 'detail': str(e)[:200]}

    # Strategy 1: citation / Dublin Core meta tags (highest confidence).
    meta_patterns = [
        'citation_author_institution',
        'citation_institution',
        'citation_author_affiliation',
        'citation_affiliation',
        'dc.contributor.affiliation',
        'dc.creator.affiliation',
        'prism.affiliation',
        'eprints.affiliation',
    ]
    for meta in soup.find_all('meta'):
        name = (meta.get('name', '') or meta.get('property', '') or '').lower()
        content = meta.get('content', '') or ''
        if not name or not content:
            continue
        if any(p in name for p in meta_patterns):
            match = detect_albaha_in_text(content)
            if match:
                return True, {
                    'tier': 'publisher_html',
                    'strategy': 'meta_tag',
                    'meta_name': name,
                    'matched_content': content[:200],
                    'matched_substring': match,
                    'url': final_url[:300],
                }

    # Strategy 2: JSON-LD structured data.
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            raw = script.string or script.get_text() or ''
            if not raw.strip():
                continue
            data = json.loads(raw)
        except (json.JSONDecodeError, AttributeError):
            continue
        result = _search_jsonld_for_albaha(data)
        if result:
            return True, {
                'tier': 'publisher_html',
                'strategy': 'jsonld',
                'matched_path': result['path'],
                'matched_substring': result['matched'],
                'matched_text': result['text'],
                'url': final_url[:300],
            }

    # Strategy 3: publisher-specific CSS selectors.
    publisher_selectors = [
        # Springer / Nature / BMC family
        '.c-article-author-affiliation__address',
        '.c-article-author-affiliation__name',
        '.AffiliationDetailsName',
        '.AffiliationDetailsAddress',
        # IEEE Xplore
        '.author-affiliation',
        '.authors-info .author .affiliation',
        # ScienceDirect / Elsevier
        '.author .affiliation',
        '.affiliation',
        'dl.author-group dd',
        # Wiley Online
        '.loa-wrapper .article-author-info .article-author-info__affiliation',
        '.author-affiliation-info',
        # ACM Digital Library
        '.loa__author-info .author-affiliation',
        '.author-info__affiliation',
        # Frontiers
        '.affiliation-info',
        '.AuthorList--listElement .affiliation',
        # MDPI
        '.affiliation-item',
        '.art-affiliation',
        # Taylor & Francis
        '.entryAuthor .affiliation',
        # Hindawi (now Wiley)
        '.articleHeader-AuthorAffiliations',
        # Cambridge / Oxford
        '.author-info-affiliation',
        # PLOS
        '.address-line',
        # PubMed / NCBI
        '.affiliations',
        '.affil',
        # SAGE
        '.author-institution',
        '.authorLayer .aff',
        # Emerald
        '.intent_author_affiliation',
        '.rlist--inline .aff',
        # IOP Publishing
        '.wd-jnl-art-author-affiliations',
        '.affiliations-list',
        # RSC (Royal Society of Chemistry)
        '.article__author-affiliation',
        # ACS (American Chemical Society)
        '.affiliations div',
        '.loa-info-affiliations',
        # De Gruyter
        '.contributorAffiliation',
        # Karger
        '.affiliation-list',
        # ASCE / AIP / AIP-style Atypon
        '.NLM_aff',
        '.affil-text',
        # Generic schema.org / Atypon platforms (covers many hosted journals)
        '[class*="affiliation"]',
        '[id*="aff"]',
    ]
    for selector in publisher_selectors:
        try:
            elements = soup.select(selector)
        except Exception:
            continue
        for elem in elements:
            text = elem.get_text(' ', strip=True)
            if not text:
                continue
            match = detect_albaha_in_text(text)
            if match:
                return True, {
                    'tier': 'publisher_html',
                    'strategy': 'publisher_selector',
                    'selector': selector,
                    'matched_text': text[:200],
                    'matched_substring': match,
                    'url': final_url[:300],
                }

    # Strategy 4: full HTML text search (last resort). Strip nav/ads/footers
    # first, and crucially drop the references / bibliography / acknowledgement
    # / cited-by blocks — a paper that merely cites or thanks an Al-Baha author
    # would otherwise be mislabelled as Al-Baha.
    for tag in soup(['script', 'style', 'nav', 'footer', 'header', 'iframe']):
        tag.decompose()

    # Drop reference/bibliography/acknowledgement/cited-by containers by id,
    # class, or section role — matched loosely since publishers name them
    # inconsistently (references, ref-list, bibliography, citedby, …).
    _NOISE_RE = re.compile(
        r'(reference|bibliograph|ref[-_]?list|citedby|cited-by|'
        r'acknowledg|backmatter|back-matter|footnote)',
        re.IGNORECASE,
    )
    for tag in soup.find_all(['section', 'div', 'ol', 'ul', 'aside']):
        # A matching ancestor may have already decomposed this tag (find_all
        # returns nested matches); a decomposed tag has attrs == None.
        if getattr(tag, 'attrs', None) is None:
            continue
        cls = tag.get('class') or []
        ident = ' '.join([
            tag.get('id', '') or '',
            ' '.join(cls) if isinstance(cls, list) else str(cls),
            tag.get('role', '') or '',
            tag.get('aria-label', '') or '',
        ])
        if _NOISE_RE.search(ident):
            tag.decompose()

    plain_text = soup.get_text(' ', strip=True)
    found, evidence = _find_printed_address(plain_text)
    if evidence:
        return found, {
            'tier': 'publisher_html',
            'strategy': 'fulltext',
            **evidence,
            'url': final_url[:300],
        }

    # An authoritative FALSE requires the page to actually CARRY structured
    # affiliation data (meta tags / affiliation elements) that simply didn't
    # include Al-Baha. A bare full-text miss is inconclusive (the page may render
    # affiliations via JS, or our parser missed them) -> None, so it never
    # excludes a paper on absence alone.
    has_structured = False
    for meta in soup.find_all('meta'):
        nm = (meta.get('name', '') or meta.get('property', '') or '').lower()
        if any(p in nm for p in meta_patterns) and (meta.get('content') or '').strip():
            has_structured = True
            break
    if not has_structured:
        try:
            has_structured = bool(soup.select_one(
                '[class*="affiliation"], [id*="aff"], .aff, .NLM_aff'))
        except Exception:
            has_structured = False

    if has_structured:
        return False, {
            'tier': 'publisher_html',
            'reason': 'structured_affiliation_no_albaha',
            'url': final_url[:300],
            'html_length': len(html),
        }
    return None, {
        'tier': 'publisher_html',
        'reason': 'no_structured_affiliation_data',
        'url': final_url[:300],
        'html_length': len(html),
    }


TIERS = {
    'openalex':        verify_via_openalex,
    'crossref':        verify_via_crossref,
    'publisher_html':  verify_via_publisher_html,
    'ieee_browser':    verify_via_ieee_browser,
    'pdf':             verify_via_pdf,
}
# AUTHORITY MODEL (accuracy > speed — this is a batch verifier, not a fast one):
# the OFFICIAL record is decisive; mediated databases only support it.
#   Authoritative (may return a final TRUE or FALSE): the publisher's own
#     landing page, IEEE's rendered page, and the article PDF.
#   Supporting  (evidence only — a TRUE is accepted at LOWER confidence, a
#     negative is NEVER a final FALSE): OpenAlex, Crossref. They frequently ship
#     empty/partial affiliations, so their "no Al-Baha" means "not enough data",
#     not "not Al-Baha". Only an official source may exclude a paper.
AUTHORITATIVE_TIERS = ['publisher_html', 'ieee_browser', 'pdf']
SUPPORTING_TIERS    = ['openalex', 'crossref']
# Back-compat for --tier <name> (single forced tier is run standalone).
DEFAULT_TIER_ORDER = AUTHORITATIVE_TIERS + SUPPORTING_TIERS

TIER_DELAYS = {
    'openalex':       OPENALEX_DELAY,
    'crossref':       CROSSREF_DELAY,
    'publisher_html': 0.2,  # be polite — many publishers rate-limit aggressively
    'ieee_browser':   1.0,  # be extra polite — real page loads, not an API
    'pdf':            UNPAYWALL_DELAY,
}


def _run_tier(tier_name: str, doi: Optional[str]):
    """Run one tier, never letting an exception abort the pipeline."""
    time.sleep(TIER_DELAYS[tier_name])
    try:
        v, ev = TIERS[tier_name](doi or '')
    except Exception as e:
        v, ev = None, {'reason': 'tier_exception', 'detail': str(e)[:200]}
    if isinstance(ev, dict):
        ev.setdefault('tier', tier_name)
    return v, ev


def _result(verified, source, confidence, detail, trail,
            decision_basis=None, official=False):
    """Assemble the DB-ready dict, keeping the VERDICT separate from the
    EVIDENCE. Details always carry: `decision_basis` (the tier the final verdict
    rests on) + `official_source` (was it an authoritative source?) so the
    decision is self-explaining; `confidence` (authoritative/supporting/none);
    and the full `evidence_trail` (every source consulted, positive OR negative)
    so an audit never needs to re-run the paper."""
    return {
        'verified': verified,
        'verification_source': source,
        'details': {
            **(detail or {}),
            'decision_basis':  decision_basis or (source if verified is not None else None),
            'official_source': official,
            'confidence':      confidence,
            'verifier_version': VERIFIER_VERSION,
            'logic_revision':   LOGIC_REVISION,
            'evidence_trail':  trail,
        },
    }


def resolve_doi_by_title(title: Optional[str], year=None, authors_raw: Optional[str] = None,
                          known_dois: Optional[dict] = None):
    """P1: recover a DOI for a no-DOI paper by TITLE search — Crossref first,
    then OpenAlex. Conservative: accepts a candidate only when
    doi_pipeline.identity_match.doi_identity_match() confirms it (title
    token Jaccard >= 0.9 AND a genuine year match AND genuine whole-
    author-list overlap by surname+first-initial -- the ONE shared rule
    also used by paper_submission_service.detect_doi_identity_conflict()
    and audit_doi_identity_network.py, per the 2026-12-07 decision) AND a
    DOI not already owned by another ResearchPaper (`known_dois`,
    preloaded once per run by the caller -- see load_known_dois()). Google
    Scholar is deliberately NOT used (no official API, unstable/limited).

    SAFETY (2026-12-07 hardening -- see PaperID 5973, Source=Scholar,
    PubYear=2024, which received the DOI of an unrelated 2022 paper):
    absent evidence on ANY of the three legs must mean NO MATCH, never
    agreement -- see doi_identity_match()'s own docstring for the gaps
    this closed. This function never checked for a DOI already owned by a
    different paper at all before; `known_dois` closes that third gap.

    Returns (doi, via, skip_reason). `skip_reason` is None exactly when
    `doi` is not None; otherwise one of:
      'no_candidate_found'                 -- neither source returned a
                                               candidate with a usable DOI
      'insufficient_evidence'               -- a candidate existed but
                                               failed the title/year/author
                                               gate
      'duplicate_doi_owned_by_paper_<id>'   -- every gate-passing
                                               candidate's DOI already
                                               belongs to another paper
    The caller must persist `skip_reason` (e.g. into
    ResearchPaper.VerificationDetails as doi_by_title_skipped) and must
    NEVER write a DOI when one is returned as None."""
    if not title_tokens(title):
        return None, None, 'no_candidate_found'
    known_dois = known_dois or {}

    saw_any_candidate = False
    dup_owner = None

    def _accept_doi(doi_raw):
        nonlocal dup_owner
        nd = normalize_doi(doi_raw)
        if nd is None:
            return None
        owner = known_dois.get(nd)
        if owner is not None:
            dup_owner = owner
            return None
        return doi_raw

    # Crossref (free, no budget) first.
    try:
        r = requests.get('https://api.crossref.org/works',
                         params={'query.bibliographic': (title or '')[:300], 'rows': 5,
                                 'select': 'DOI,title,issued,author'},
                         headers={'User-Agent': USER_AGENT}, timeout=API_TIMEOUT)
        if r.status_code == 200:
            for it in (((r.json() or {}).get('message') or {}).get('items') or []):
                if not it.get('DOI'):
                    continue
                saw_any_candidate = True
                ct = (it.get('title') or [''])[0]
                try:
                    cy = (it.get('issued', {}).get('date-parts') or [[None]])[0][0]
                except (IndexError, TypeError):
                    cy = None
                cand_names = [f"{a.get('given', '')} {a.get('family', '')}".strip()
                              for a in (it.get('author') or [])]
                if doi_identity_match(title, year, authors_raw, ct, cy, cand_names):
                    doi = _accept_doi(it['DOI'])
                    if doi:
                        return doi, 'crossref-title', None
    except (requests.RequestException, ValueError):
        pass
    time.sleep(CROSSREF_DELAY)
    # OpenAlex fallback.
    try:
        r = requests.get('https://api.openalex.org/works',
                         params={'search': (title or '')[:300], 'per-page': 5,
                                 'select': 'doi,title,publication_year,authorships'},
                         headers={'User-Agent': USER_AGENT}, timeout=API_TIMEOUT)
        if r.status_code == 200:
            for w in ((r.json() or {}).get('results') or []):
                if not w.get('doi'):
                    continue
                saw_any_candidate = True
                names = [((a.get('author') or {}).get('display_name') or '')
                         for a in (w.get('authorships') or [])]
                if doi_identity_match(title, year, authors_raw,
                                       w.get('title'), w.get('publication_year'), names):
                    raw_doi = (w['doi'] or '').replace('https://doi.org/', '')
                    doi = _accept_doi(raw_doi)
                    if doi:
                        return doi, 'openalex-title', None
    except (requests.RequestException, ValueError):
        pass
    time.sleep(OPENALEX_DELAY)

    if dup_owner is not None:
        return None, None, f'duplicate_doi_owned_by_paper_{dup_owner}'
    if saw_any_candidate:
        return None, None, 'insufficient_evidence'
    return None, None, 'no_candidate_found'


def load_known_dois(conn) -> dict:
    """Bulk-preload every DOI already in the database, normalized, for
    resolve_doi_by_title()'s duplicate-DOI protection -- one query for the
    whole run (never one query per candidate). Mirrors
    find_missing_dois.py's own helper of the same name/shape."""
    known: dict = {}
    with conn.cursor() as cur:
        cur.execute('SELECT "PaperID", "DOI" FROM "ResearchPaper" '
                    'WHERE "DOI" IS NOT NULL AND "DOI" <> \'\'')
        for pid, doi in cur.fetchall():
            nd = normalize_doi(doi)
            if nd:
                known[nd] = pid
    return known


def verify_paper(
    paper_id: int,
    doi: Optional[str],
    source: str,
    tiers_to_run: Optional[list[str]] = None,
    mode: str = 'strict',
) -> dict[str, Any]:
    """Authority-weighted verification.

    Phase A — AUTHORITATIVE (publisher page / IEEE render / PDF): decisive.
      first TRUE -> TRUE; a structured-OR-full-text-miss negative -> FALSE,
      UNLESS Phase B finds an explicit override (see below).
    Phase B — SUPPORTING (OpenAlex / Crossref): consulted whenever Phase A
      did not produce a positive — i.e. both when Phase A was silent AND
      when Phase A produced a negative (Phase 3.4 Slice 1). An explicit
      supporting Al-Baha match (an OpenAlex raw_affiliation_strings/
      institution match, or a Crossref affiliation match):
        - overrides an authoritative negative -> TRUE, confidence
          'supporting_override', details.conflict=True,
          details.overridden_negative={tier, reason};
        - otherwise (no authoritative verdict at all) -> TRUE at the lower
          'fallback' confidence, same as before.
      A supporting negative or "incomplete" (None) NEVER overrides an
      authoritative FALSE, and never becomes a final FALSE on its own
      unless Phase A was silent (same "mediated DB being incomplete must
      never exclude a paper" rule as before).
    ACKNOWLEDGEMENT ONLY — an official text names Al-Baha only in a thank-you
      or funding sentence, and no tier is positive: pending-review, whatever
      the negatives of the other tiers say.

    A single forced tier (--tier X) is run standalone (native verdict) for
    debugging one source.
    """
    if tiers_to_run and len(tiers_to_run) == 1:
        t = tiers_to_run[0]
        v, ev = _run_tier(t, doi)
        conf = 'authoritative' if t in AUTHORITATIVE_TIERS else 'supporting'
        return _result(v, t if v is not None else 'pending-review', conf, ev, [ev],
                       decision_basis=t, official=(t in AUTHORITATIVE_TIERS))

    trail: list = []

    # Authoritative sources for THIS paper. IEEE render only for IEEE DOIs
    # (skip it entirely otherwise — it can't help a non-IEEE paper). Publisher
    # HTML + PDF apply to everything.
    clean_doi = (doi or '').strip().lower()
    for _pfx in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if clean_doi.startswith(_pfx):
            clean_doi = clean_doi[len(_pfx):]
    auth_tiers = ['publisher_html']
    if clean_doi.startswith(IEEE_DOI_PREFIXES):
        auth_tiers.append('ieee_browser')
    auth_tiers.append('pdf')

    # --- Phase A: authoritative. STRICT (default) runs EVERY official source and
    # keeps ALL evidence (Publisher+PDF double-confirm recorded, fully auditable
    # without re-processing). PERFORMANCE stops at the first decisive official
    # answer (tiny coverage loss for a big speed win on large batches). The
    # verdict rests on the first positive (or, absent any, the first structured
    # negative).
    auth_positive: list = []
    auth_negative: list = []
    for t in auth_tiers:
        v, ev = _run_tier(t, doi)
        trail.append(ev)
        if v is True:
            auth_positive.append((t, ev))
            if mode == 'performance':
                break
        elif v is False:                    # official record, structured data, no Al-Baha
            auth_negative.append((t, ev))
            if mode == 'performance':
                break
    if auth_positive:
        t0, ev0 = auth_positive[0]
        return _result(True, t0, 'authoritative', ev0, trail, decision_basis=t0, official=True)

    # --- Phase B: SUPPORTING — OpenAlex / Crossref. Now ALWAYS consulted
    # whenever no authoritative POSITIVE exists, not only when Phase A was
    # entirely silent (Phase 3.4 Slice 1 fix: root cause #1 — an
    # authoritative negative used to `return` immediately, right above,
    # before this loop ever ran, so a structured-but-wrong or full-text-miss
    # authoritative FALSE could never be caught even when OpenAlex/Crossref
    # plainly carried the Al-Baha affiliation — see PaperID 7960/6099).
    # COMPLETE affiliation data is still required to DECIDE a fallback
    # negative (the tier functions already return False only when every
    # author carries affiliation data; partial -> None).
    fb_positive: list = []
    fb_negative: list = []
    for t in SUPPORTING_TIERS:
        v, ev = _run_tier(t, doi)
        trail.append(ev)
        if v is True:
            fb_positive.append((t, ev))
        elif v is False:                    # complete affiliations, no Al-Baha
            fb_negative.append((t, ev))

    # Al-Baha is printed, but only in a thank-you or funding sentence, and no
    # source shows it as an address: a person decides. A FALSE from any other
    # tier does not exclude the paper; it is listed for the reviewer.
    thanked = next((ev for ev in trail if ev.get('reason') == 'acknowledgement_only'), None)
    if thanked and not fb_positive:
        return _result(None, 'pending-review', 'none', {
            **thanked,
            'negative_evidence': [{'tier': t, 'reason': ev.get('reason')}
                                  for t, ev in auth_negative + fb_negative],
        }, trail)

    if auth_negative:
        t0, ev0 = auth_negative[0]
        if fb_positive:
            # OVERRIDE: an authoritative tier said "no Al-Baha" (structured
            # or full-text-miss — this applies to both) but a supporting
            # tier found an EXPLICIT Al-Baha match (an OpenAlex
            # raw_affiliation_strings/institution match, or a Crossref
            # affiliation match). Only an explicit match may override —
            # "incomplete" or None from a supporting tier never does (that
            # case falls through to the unchanged `return` below).
            ft0, fev0 = fb_positive[0]
            override_detail = {
                **fev0,
                'conflict': True,
                'overridden_negative': {'tier': t0, 'reason': ev0.get('reason')},
            }
            return _result(
                True, ft0, 'supporting_override', override_detail, trail,
                decision_basis=f'{ft0}_albaha_match_overrides_{t0}', official=False,
            )
        # No explicit supporting override — the authoritative FALSE stands,
        # exactly as before. `trail` still carries the supporting tiers'
        # own evidence (consulted above) for a fully auditable record.
        return _result(False, t0, 'authoritative', ev0, trail, decision_basis=t0, official=True)

    # Phase A was entirely silent (no positive, no negative) — original
    # fallback behavior, unchanged. Confidence is 'fallback' (below
    # authoritative, well above NULL).
    if fb_positive:
        t0, ev0 = fb_positive[0]
        return _result(True, t0, 'fallback', ev0, trail,
                       decision_basis=f'{t0}_albaha_match', official=False)
    if fb_negative:
        t0, ev0 = fb_negative[0]
        # e.g. "openalex_complete_affiliations" — self-explaining WHY it's a
        # verdict (complete author×affiliation list, no Al-Baha).
        return _result(False, t0, 'fallback', ev0, trail,
                       decision_basis=f'{t0}_complete_affiliations', official=False)

    # No official verdict + no complete fallback data -> NULL (pending-review).
    # Enrich the reason with a per-tier breakdown of WHY each source failed
    # (e.g. publisher_html=html_http_403, pdf=not_a_pdf, openalex=
    # openalex_incomplete_affiliations) so a human reviewing the NULL knows
    # what was actually tried, without re-running anything.
    per_tier = {}
    for ev in trail:
        if not isinstance(ev, dict):
            continue
        t = ev.get('tier') or ev.get('source')
        why = ev.get('reason')
        if t and why and t not in per_tier:
            per_tier[t] = why
    # A single flat summary string, e.g.
    # "publisher_html:html_http_403 | pdf:not_a_pdf | openalex:no_doi".
    summary = ' | '.join(f'{t}:{w}' for t, w in per_tier.items()) or 'no_sources_ran'
    return _result(None, 'pending-review', 'none',
                   {'reason': 'no_conclusive_data',
                    'tier_reasons': per_tier,
                    'summary': summary}, trail,
                   decision_basis=None, official=False)


def fetch_pending_papers(
    conn,
    source_filter: Optional[str],
    limit: Optional[int],
    resume: bool,
    re_verify: bool,
    retry_pending: bool = False,
    years: Optional[list[int]] = None,
    user_id: Optional[int] = None,
    department_id: Optional[int] = None,
    attributed_only: bool = False,
    all_years: bool = False,
    only_status: Optional[str] = None,
    include_manual_review: bool = False,
    skip_current_revision: bool = False,
    import_run_id: Optional[int] = None,
    paper_ids: Optional[list[int]] = None,
) -> list[dict]:
    """
    Selects papers needing verification.
      - source_filter: 'Scholar' (most common), 'Manual', etc.
      - resume: skip already-verified rows (default True)
      - re_verify: include ALL papers regardless of current state
      - retry_pending: only re-process papers previously marked pending-review
      - years: explicit PubYear scope; default (None) = ALL years + NULL-year
      - all_years: force ALL years even if `years` is given
      - user_id: restrict to papers authored by this Users.UserID (testing
        a single researcher's profile)
      - department_id: restrict to papers authored by a researcher whose
        CURRENT position is in this DepartmentID (department-level run —
        matches the dashboard's department scoping exactly)
      - only_status: 'false' | 'null' | 'pending' (Phase 3.4 Slice 1) — an
        INDEPENDENT, orthogonal filter on the paper's CURRENT verification
        status, ANDed with every other clause including resume/re_verify.
        Lets an operator target exactly today's known-bad backlog (e.g.
        `--re-verify --only-status false`) without touching the resume
        mechanism or VERIFIER_VERSION. None (the default — never passed by
        the sync chain, accounts/sync_views.py) leaves the WHERE clause
        completely unchanged from before this slice.
      - include_manual_review: Phase 3.4 Slice 1b — default False ALWAYS
        excludes rows whose VerificationSource = 'manual-review' (a human
        reviewer's decision), ANDed with every other clause. This is the
        only new clause added to the default selection used by the sync
        chain (accounts/sync_views.py never sets VerificationSource to
        'manual-review', so this exclusion never changes its effective
        behavior). Pass True only for a deliberate, explicit re-run over
        human-reviewed rows.
      - skip_current_revision: Phase 3.4 Slice 1b — when True, also
        excludes rows already stamped with the CURRENT LOGIC_REVISION
        (VerificationDetails->>'logic_revision' = LOGIC_REVISION), so an
        interrupted targeted run (e.g. `--re-verify --only-status false`)
        can be restarted without reprocessing rows the new logic already
        handled. Independent of resume/VERIFIER_VERSION. Default False
        leaves the WHERE clause unchanged.
      - import_run_id: Phase 3.6 Slice 1 — restrict to papers with a
        PaperImportRecord in this ImportRunID whose OperationType is
        CREATED or UPDATED (i.e. the papers a single ingestion run
        actually touched), for precise post-ingestion verification
        rather than a tenant/source-wide sweep. Independent of every
        other clause (ANDed in, same as user_id/department_id above).
        None (the default) leaves the WHERE clause unchanged.
      - paper_ids: Phase 3.6 Slice 1 — restrict to this explicit list of
        PaperID values (e.g. one paper just created by Manual Entry or a
        DOI-submission approval). Independent of every other clause.
        None/empty (the default) leaves the WHERE clause unchanged.
    """
    where = ['1=1']
    params: list[Any] = []

    # 2026-12-09: never pick up a row a human already excluded as a
    # non-paper record (committee listing, editorial-board notice,
    # call-for-papers, etc. -- see
    # reports/non_paper_scholar_records_audit_2026-12-09.sql). Without
    # this, the verifier would burn OpenAlex/Scopus calls on junk forever
    # -- it can never resolve to AffiliationVerified = TRUE/FALSE, so
    # resume's AffiliationVerified IS NULL clause keeps re-selecting it
    # on every run. Unconditional, like the manual-review guard below.
    where.append('rp."ExcludedReason" IS NULL')

    # Phase 3.4 Slice 1b: protect human decisions. A row a human reviewer
    # already classified (VerificationSource = 'manual-review') must never
    # be silently reprocessed/overwritten by an automated run. This is
    # ANDed in unconditionally (unless explicitly opted out), so it is the
    # ONLY change to the sync chain's default selection — see
    # include_manual_review above for why that's a no-op for the chain.
    if not include_manual_review:
        where.append('''COALESCE(rp."VerificationSource", '') <> %s''')
        params.append('manual-review')

    if source_filter:
        where.append('rp."Source" = %s')
        params.append(source_filter)

    if user_id is not None:
        where.append(
            'EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID" '
            'AND a."UserID" = %s)'
        )
        params.append(user_id)

    if department_id is not None:
        # TODO: NOT year-aware (department-attribution scope change,
        # 2026-12-05) -- filters on the author's CURRENT department, unlike
        # v_department_stats/v_publication_trends/v_paper_details, which now
        # redirect a pre-EstablishedYear paper to its PredecessorDepartmentID
        # via department_for_paper(). Deliberately deferred: this is an
        # operational/admin review filter, not a displayed statistic.
        where.append(
            'EXISTS (SELECT 1 FROM "Authors" a '
            'JOIN "Works_In" w ON w."UserID" = a."UserID" '
            '                 AND w."IsCurrentPosition" = TRUE '
            'WHERE a."PaperID" = rp."PaperID" AND w."DepartmentID" = %s)'
        )
        params.append(department_id)

    if attributed_only:
        # Only papers linked to at least one Litrix author — these are the
        # ones that actually surface on the dashboards. Skips orphan papers.
        where.append(
            'EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID")'
        )

    if import_run_id is not None:
        # Phase 3.6 Slice 1: the papers a single ingestion run actually
        # touched (CREATED or UPDATED), not every pending paper from that
        # source/tenant. The manual-review exclusion above still applies
        # unconditionally (it's ANDed in before this clause, not skipped).
        where.append(
            'EXISTS (SELECT 1 FROM "PaperImportRecord" pir '
            'WHERE pir."PaperID" = rp."PaperID" AND pir."ImportRunID" = %s '
            'AND pir."OperationType" IN (\'CREATED\', \'UPDATED\'))'
        )
        params.append(import_run_id)

    if paper_ids:
        # Phase 3.6 Slice 1: an explicit, caller-supplied set of papers
        # (e.g. the single paper Manual Entry or a DOI-submission approval
        # just created). Same manual-review exclusion applies.
        where.append('rp."PaperID" = ANY(%s)')
        params.append(paper_ids)

    if only_status == 'false':
        where.append('rp."AffiliationVerified" = FALSE')
    elif only_status == 'null':
        where.append('rp."AffiliationVerified" IS NULL')
    elif only_status == 'pending':
        where.append('rp."VerificationSource" = %s')
        params.append('pending-review')

    if retry_pending:
        # Special path: pick up only the papers Tier 3 (PDF) couldn't resolve.
        # We override resume so the loop sees them again.
        where.append('rp."VerificationSource" = %s')
        params.append('pending-review')
    elif not re_verify and resume:
        # Version-aware resume: pick papers not yet verified (NULL) AND papers
        # verified by an OLDER algorithm version. This makes a full migration to
        # a new VERIFIER_VERSION resumable — a killed/re-started run just skips
        # what the current version already did, and re-verifies stale results.
        where.append(
            '(rp."AffiliationVerified" IS NULL '
            'OR COALESCE(rp."VerificationDetails"->>%s, %s) <> %s)'
        )
        params.extend(['verifier_version', '', VERIFIER_VERSION])

    if skip_current_revision:
        # Phase 3.4 Slice 1b: makes a targeted run resumable without
        # touching VERIFIER_VERSION/resume above — independent of
        # --re-verify (which deliberately ignores resume/version).
        where.append('''COALESCE(rp."VerificationDetails"->>%s, %s) <> %s''')
        params.extend(['logic_revision', '', LOGIC_REVISION])

    # Year scope. This is a MAINTENANCE tool, so the default is EVERY paper
    # (all years + NULL-PubYear) — the whole DB is kept on one verifier version.
    # Narrowing happens ONLY when the user explicitly passes --years (which is
    # mutually exclusive with --all-years at the CLI). A `PubYear = ANY(list)`
    # clause silently drops the ~60 NULL-PubYear rows, so it's added ONLY when a
    # scope was actually requested. `all_years` is accepted for explicitness but
    # is equivalent to the default here.
    if years and not all_years:
        where.append('rp."PubYear" = ANY(%s)')
        params.append(years)

    sql = f'''
        SELECT
            rp."PaperID",
            rp."Title",
            rp."DOI",
            rp."Source",
            rp."AffiliationVerified",
            rp."VerificationSource",
            rp."PubYear",
            -- Combined raw-author evidence for resolve_doi_by_title()'s
            -- author-overlap gate (2026-12-07 hardening): the Scholar
            -- scraper's own raw string, PLUS Authors.AuthorNameRaw (often
            -- the same unsplit string -- see PaperID 5973). Any linked
            -- Users' real display names are added separately in Python
            -- below (2026-12-08 hotfix) -- never a raw FirstName/LastName
            -- concatenation; see decode_linked_user_display_names()'s own
            -- docstring for why that fed evidence-free noise into the
            -- author-overlap leg. Either source being empty/absent is
            -- fine; doi_identity_match()'s split_author_list() tolerates
            -- stray separators from an empty piece.
            TRIM(
                COALESCE(rp."RawData_Log"->>'authors', '') || ' | ' ||
                COALESCE((SELECT string_agg(DISTINCT a."AuthorNameRaw", ' | ')
                          FROM "Authors" a WHERE a."PaperID" = rp."PaperID"
                          AND a."AuthorNameRaw" IS NOT NULL AND a."AuthorNameRaw" <> ''), '')
            ) AS authors_raw_text,
            COALESCE((SELECT string_agg(
                          DISTINCT COALESCE(u."ScholarDisplayName", '') || chr(31) ||
                                   COALESCE(u."FirstName", '') || chr(31) ||
                                   COALESCE(u."LastName", ''),
                          chr(30))
                      FROM "Authors" a2 JOIN "Users" u ON u."UserID" = a2."UserID"
                      WHERE a2."PaperID" = rp."PaperID"), '') AS linked_users_encoded
        FROM "ResearchPaper" rp
        WHERE {' AND '.join(where)}
        ORDER BY
            CASE WHEN rp."DOI" IS NOT NULL AND rp."DOI" <> '' THEN 0 ELSE 1 END,
            rp."PaperID"
    '''
    if limit:
        sql += f' LIMIT {int(limit)}'

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        rows = list(cur.fetchall())
    for row in rows:
        linked_names = decode_linked_user_display_names(row.pop('linked_users_encoded'))
        row['authors_raw'] = (row.pop('authors_raw_text') or '') + ' | ' + ' | '.join(linked_names)
    return rows


def update_paper_verification(
    conn,
    paper_id: int,
    result: dict[str, Any],
    existing_verified: Optional[bool] = None,
    include_manual_review: bool = False,
):
    """Writes the verification decision. MANDATORY guard: an inconclusive re-run
    (verified is None) must NEVER overwrite an existing True/False verdict — that
    would silently destroy good data (and undo manual fixes) whenever the
    official source is temporarily blocked. In that case we keep the verdict and
    only stamp `verifier_version` (so version-aware resume won't re-process it
    forever). Run inside a transaction.

    Phase 3.4 Slice 1b — defense in depth: fetch_pending_papers() already
    excludes VerificationSource = 'manual-review' rows by default, but a
    caller might still reach this function with a stale in-memory row (e.g.
    a human relabeled it as manual-review after it was fetched, while this
    run was still in flight). Re-read the CURRENT VerificationSource under
    FOR UPDATE, in THIS SAME transaction/connection (the caller commits right
    after this call returns), so a concurrent relabel can never race past
    this guard. Skipped entirely when include_manual_review=True."""
    if not include_manual_review:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT "VerificationSource" FROM "ResearchPaper" '
                'WHERE "PaperID" = %s FOR UPDATE',
                [paper_id],
            )
            row = cur.fetchone()
        current_source = row[0] if row else None
        if current_source == 'manual-review':
            log.warning(f'Paper #{paper_id}: VerificationSource=manual-review — '
                        f'skipping write (pass --include-manual-review to override)')
            return

    if result['verified'] is None and existing_verified is not None:
        with conn.cursor() as cur:
            cur.execute(
                '''
                UPDATE "ResearchPaper"
                SET "VerificationDetails" =
                        COALESCE("VerificationDetails", '{}'::jsonb) || %s::jsonb
                WHERE "PaperID" = %s
                ''',
                [json.dumps({'verifier_version': VERIFIER_VERSION,
                             'logic_revision': LOGIC_REVISION,
                             'reverify': 'inconclusive_kept_existing',
                             **{k: v for k, v in result['details'].items() if k == 'identity_check'}},
                            ensure_ascii=False),
                 paper_id],
            )
        return
    with conn.cursor() as cur:
        cur.execute(
            '''
            UPDATE "ResearchPaper"
            SET "AffiliationVerified"  = %s,
                "VerificationSource"   = %s,
                "VerifiedAt"           = NOW(),
                "VerificationDetails"  = %s::jsonb
            WHERE "PaperID" = %s
            ''',
            [
                result['verified'],
                result['verification_source'],
                json.dumps(result['details'], ensure_ascii=False, default=str),
                paper_id,
            ],
        )


def cmd_report(conn, years: Optional[list[int]] = None, all_years: bool = False):
    """Prints per-source verification stats. No API calls. Defaults to the
    WHOLE database; scopes to specific years only when `years` is given (and
    --all-years wasn't)."""
    scoped = bool(years) and not all_years
    print()
    print('═' * 80)
    print(' VERIFICATION REPORT'.center(80))
    scope_label = ', '.join(map(str, years)) if scoped else 'ALL YEARS'
    print(f' (PubYear scope: {scope_label})'.center(80))
    print('═' * 80)
    # 2026-12-10: the report must count only the OFFICIAL set -- a human-
    # excluded record (preprint, erratum, committee page, ...) was never
    # research output in the first place, and was silently inflating
    # every column here (observed: this report's "Al-Baha" showed 1091,
    # the real official total was 1065 -- the 26-row gap is exactly the
    # AffiliationVerified=TRUE rows among the preprint/erratum exclusions
    # applied the same day). ExcludedReason IS NULL is ANDed in
    # unconditionally, same as fetch_pending_papers()'s own unconditional
    # exclusion guard above -- this report must never again disagree with
    # what the verifier itself would select.
    where_parts = ['rp."ExcludedReason" IS NULL']
    params: list[Any] = []
    if scoped:
        where_parts.append('rp."PubYear" = ANY(%s)')
        params.append(years)
    where_clause = 'WHERE ' + ' AND '.join(where_parts)
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(f'''
            SELECT
                rp."Source"                                              AS source,
                COUNT(DISTINCT rp."PaperID")                             AS total,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."AffiliationVerified" = TRUE)  AS verified_yes,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."AffiliationVerified" = FALSE) AS verified_no,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."AffiliationVerified" IS NULL) AS pending,
                COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."DOI" IS NULL OR rp."DOI" = '') AS no_doi
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            {where_clause}
            GROUP BY rp."Source"
            ORDER BY total DESC
        ''', params)
        rows = cur.fetchall()

    print(f'\n{"Source":<15} {"Total":>7} {"Al-Baha":>10} {"Not Al-Baha":>13} {"Pending":>9} {"No DOI":>8}')
    print('-' * 80)
    totals = {'total': 0, 'verified_yes': 0, 'verified_no': 0, 'pending': 0, 'no_doi': 0}
    for r in rows:
        print(f'{r["source"]:<15} {r["total"]:>7} {r["verified_yes"]:>10} '
              f'{r["verified_no"]:>13} {r["pending"]:>9} {r["no_doi"]:>8}')
        for k in totals:
            totals[k] += r[k]
    print('-' * 80)
    print(f'{"TOTAL":<15} {totals["total"]:>7} {totals["verified_yes"]:>10} '
          f'{totals["verified_no"]:>13} {totals["pending"]:>9} {totals["no_doi"]:>8}')

    # 2026-12-10: excluded rows are deliberately reported SEPARATELY, never
    # folded back into the table above -- same join (Authors) and year
    # scope as the official-set query, so the two numbers are always
    # directly comparable.
    excluded_where = ['rp."ExcludedReason" IS NOT NULL']
    excluded_params: list[Any] = []
    if scoped:
        excluded_where.append('rp."PubYear" = ANY(%s)')
        excluded_params.append(years)
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(f'''
            SELECT rp."ExcludedReason" AS reason, COUNT(DISTINCT rp."PaperID") AS n
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            WHERE {' AND '.join(excluded_where)}
            GROUP BY rp."ExcludedReason"
            ORDER BY n DESC
        ''', excluded_params)
        excluded_rows = cur.fetchall()
    total_excluded = sum(r['n'] for r in excluded_rows)
    by_reason = ', '.join(f'{r["reason"]}={r["n"]}' for r in excluded_rows)
    print(f'Excluded (not counted): {total_excluded}' + (f' by reason: {by_reason}' if by_reason else ''))

    # Tier breakdown
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute('''
            SELECT
                "VerificationSource" AS src,
                COUNT(*)             AS n
            FROM "ResearchPaper"
            WHERE "VerificationSource" IS NOT NULL
            GROUP BY "VerificationSource"
            ORDER BY n DESC
        ''')
        tier_rows = cur.fetchall()
    if tier_rows:
        print(f'\n{"Verification Source":<25} {"Count":>8}')
        print('-' * 40)
        for r in tier_rows:
            print(f'{r["src"]:<25} {r["n"]:>8}')
    print()


def apply_identity_check(conn, paper_id: int, doi: Optional[str], result: dict[str, Any]) -> dict[str, Any]:
    """After a TRUE verdict: is the Al-Baha author really the member this
    paper is linked to? Returns `result` with details.identity_check added.

    When no linked member can be confirmed and at least one is contradicted
    (other_unit / not_albaha / no_match), the verdict becomes pending-review
    -- never FALSE, because OpenAlex sometimes shifts affiliations between
    authors. With no_data, or when the check itself fails, the TRUE verdict
    stands and that is recorded. Papers without linked members are untouched.
    Reads only; the caller writes."""
    if result['verified'] is not True:
        return result
    # Imported here: author_affiliation imports book_part_exclusion and the
    # matcher, which only this step needs.
    import author_affiliation
    import author_identity_check
    try:
        author_affiliation.ensure_albaha_detector()  # without it every affiliation looks foreign
        with conn.cursor() as cur:
            cur.execute('SELECT DISTINCT "UserID" FROM "Authors" WHERE "PaperID" = %s AND "UserID" IS NOT NULL',
                        [paper_id])
            user_ids = [r[0] for r in cur.fetchall()]
        if not user_ids:
            return result
        users = author_affiliation.fetch_users(conn, user_ids=user_ids)
        patterns = {t: author_affiliation.fetch_department_patterns(conn, t)
                    for t in {u['TenantID'] for u in users}}
        with conn.cursor() as cur:
            cur.execute('SELECT "OpenAlexWorkID", "RawData_Log"->\'authorships\' FROM "ResearchPaper" '
                        'WHERE "PaperID" = %s', [paper_id])
            work_id, authorships = cur.fetchone()
        conn.rollback()  # nothing to keep; do not hold a transaction open during the lookups
        entries = author_affiliation.resolve_authors(
            {'DOI': doi, 'OpenAlexWorkID': work_id, 'authorships': authorships},
            {}, author_affiliation.SingleWorkClient())
        check = author_identity_check.check_paper(entries, users, patterns)
    except (Exception, SystemExit) as e:
        conn.rollback()
        log.error(f'  ! Identity check failed: {type(e).__name__}')
        check = {'status': 'no_data', 'reason': 'check_failed', 'possible_shift': False, 'members': []}

    details = {**result['details'], 'identity_check': check}
    if check['status'] not in author_identity_check.NEEDS_REVIEW:
        return {**result, 'details': details}
    return {
        'verified': None,
        'verification_source': 'pending-review',
        'details': {
            **details,
            'reason': f'author_identity_{check["status"]}',
            'decision_basis': None,
            'official_source': False,
            'confidence': 'none',
            # What the verdict would have been without this check.
            'withheld_verdict': {k: result['details'].get(k)
                                 for k in ('decision_basis', 'official_source', 'confidence', 'reason')},
        },
    }


def cmd_verify(conn, args):
    """The main verification loop."""
    # Determine tiers to run
    if args.tier:
        tiers_to_run = [args.tier]
    else:
        tiers_to_run = list(DEFAULT_TIER_ORDER)
    log.info(f'Tier(s) to run: {tiers_to_run}')

    # Pull pending papers
    years = None
    if getattr(args, 'years', None):
        years = [int(y.strip()) for y in args.years.split(',') if y.strip()]
    papers = fetch_pending_papers(
        conn,
        source_filter=args.source,
        limit=args.limit,
        resume=args.resume,
        re_verify=args.re_verify,
        retry_pending=args.retry_pending,
        years=years,
        user_id=getattr(args, 'user', None),
        department_id=getattr(args, 'department', None),
        attributed_only=getattr(args, 'attributed', False),
        all_years=getattr(args, 'all_years', False),
        only_status=getattr(args, 'only_status', None),
        include_manual_review=getattr(args, 'include_manual_review', False),
        skip_current_revision=getattr(args, 'skip_current_revision', False),
        import_run_id=getattr(args, 'import_run', None),
        paper_ids=getattr(args, 'paper_id', None),
    )
    log.info(f'Fetched {len(papers)} pending papers')
    if not papers:
        log.info('Nothing to do. Run with --report to see current state.')
        return

    # Preloaded once per run for resolve_doi_by_title()'s duplicate-DOI gate
    # (2026-12-07 hardening) -- never one query per candidate.
    known_dois = load_known_dois(conn)

    # Counters
    stats = {
        'processed': 0,
        'verified_yes': 0,
        'verified_no':  0,
        'pending':      0,
        'resolved_doi': 0,
        'unresolvable_no_doi': 0,
    }

    for idx, paper in enumerate(papers, 1):
        title_preview = (paper['Title'] or '')[:60]
        doi = paper['DOI']

        # P1: no stored DOI -> recover one by TITLE (Crossref -> OpenAlex) so
        # book chapters / old conferences / local journals get verified too,
        # instead of being skipped. Only a near-exact title match is accepted.
        if not doi or doi.strip() == '':
            doi, via, skip_reason = resolve_doi_by_title(
                paper['Title'], paper.get('PubYear'), paper.get('authors_raw'), known_dois)
            if not doi:
                log.warning(f'[{idx}/{len(papers)}] Paper #{paper["PaperID"]} — '
                            f'no DOI, none found by title ({skip_reason}). '
                            f'Title: {title_preview}')
                stats['unresolvable_no_doi'] += 1
                # Record WHY nothing was assigned -- no DOI written either way.
                if args.apply:
                    try:
                        with conn.cursor() as c:
                            c.execute(
                                'UPDATE "ResearchPaper" SET "VerificationDetails" = '
                                'COALESCE("VerificationDetails", \'{}\'::jsonb) || %s::jsonb '
                                'WHERE "PaperID" = %s',
                                [json.dumps({'doi_by_title_skipped': skip_reason},
                                             ensure_ascii=False),
                                 paper['PaperID']])
                        conn.commit()
                    except Exception:
                        conn.rollback()
                continue
            stats['resolved_doi'] += 1
            log.info(f'[{idx}/{len(papers)}] Paper #{paper["PaperID"]} — DOI recovered '
                     f'via {via}: {doi[:50]}')
            # Persist the recovered DOI + its provenance (DoiResolvedBy/At) so we
            # always know this DOI was inferred, not original. Guarded; a
            # duplicate-DOI collision just rolls back (still verify in-memory).
            if args.apply:
                try:
                    with conn.cursor() as c:
                        c.execute('UPDATE "ResearchPaper" SET "DOI"=%s, '
                                  '"DoiResolvedBy"=%s, "DoiResolvedAt"=NOW() '
                                  'WHERE "PaperID"=%s AND ("DOI" IS NULL OR "DOI"=\'\')',
                                  [doi, via, paper['PaperID']])
                    conn.commit()
                    nd = normalize_doi(doi)
                    if nd:
                        known_dois[nd] = paper['PaperID']
                except Exception:
                    conn.rollback()
        else:
            log.info(f'[{idx}/{len(papers)}] Paper #{paper["PaperID"]} (DOI={doi[:50]})')

        result = verify_paper(
            paper_id=paper['PaperID'],
            doi=doi,
            source=paper['Source'],
            tiers_to_run=tiers_to_run,
            mode=getattr(args, 'mode', 'strict'),
        )
        result = apply_identity_check(conn, paper['PaperID'], doi, result)

        # Update stats
        if result['verified'] is True:
            stats['verified_yes'] += 1
            log.info(f'  ✓ VERIFIED Al-Baha via {result["verification_source"]}')
        elif result['verified'] is False:
            stats['verified_no'] += 1
            log.info(f'  ✗ NOT Al-Baha via {result["verification_source"]}')
        else:
            stats['pending'] += 1
            log.warning(f'  ? PENDING ({result["details"].get("reason", "unknown")})')

        stats['processed'] += 1

        # Apply (or dry-run) the result
        if args.apply:
            try:
                update_paper_verification(conn, paper['PaperID'], result,
                                          existing_verified=paper.get('AffiliationVerified'),
                                          include_manual_review=getattr(args, 'include_manual_review', False))
                conn.commit()
            except Exception as e:
                conn.rollback()
                log.error(f'  ! DB update failed: {e}')

    # Final summary
    print()
    print('═' * 80)
    print(' RUN SUMMARY'.center(80))
    print('═' * 80)
    print(f'  Processed:            {stats["processed"]}')
    print(f'  Al-Baha verified:     {stats["verified_yes"]}')
    print(f'  NOT Al-Baha:          {stats["verified_no"]}')
    print(f'  Pending (retry):      {stats["pending"]}')
    print(f'  DOI recovered by title:{stats["resolved_doi"]}')
    print(f'  No DOI (unresolvable): {stats["unresolvable_no_doi"]}')
    print(f'  Mode:                 {"APPLY (writes to DB)" if args.apply else "DRY-RUN (no writes)"}')
    print()


def main():
    # CLI-only (see the module-level `log = logging.getLogger('verifier')`
    # comment above for why this isn't at import time): configures the
    # root logger so this script's own `log.info`/`log.warning` lines
    # print when run directly.
    logging.basicConfig(
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%H:%M:%S',
        level=logging.INFO,
    )

    # Windows consoles default to cp1252 — wrap stdout/stderr in UTF-8 so the
    # box-drawing run summary and Arabic paper titles don't crash the run
    # (matches the repo's other pipeline scripts).
    for _stream in ('stdout', 'stderr'):
        s = getattr(sys, _stream)
        if getattr(s, 'encoding', '') and s.encoding.lower() != 'utf-8' and hasattr(s, 'buffer'):
            import io
            setattr(sys, _stream,
                    io.TextIOWrapper(s.buffer, encoding='utf-8', errors='replace'))

    parser = argparse.ArgumentParser(
        description='Litrix multi-tier affiliation verifier',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Modes: --dry-run / --apply / --report. See flags below for source, tier and scope.',
    )
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument('--dry-run', action='store_true', help='Walk through, do not write to DB')
    g.add_argument('--apply',   action='store_true', help='Write verification results to DB')
    g.add_argument('--report',  action='store_true', help='Print current verification stats only')

    parser.add_argument('--source', choices=['Scholar', 'Scopus', 'OpenAlex', 'Manual', 'Manual_EBSCO'],
                        help='Restrict to one source (default: all)')
    parser.add_argument('--tier', choices=list(TIERS.keys()),
                        help='Run a single tier only (default: all in order)')
    parser.add_argument('--mode', choices=['strict', 'performance'], default='strict',
                        help='strict (default): run every authoritative source and '
                             'keep all evidence. performance: stop at the first '
                             'decisive official answer (faster, tiny coverage loss).')
    parser.add_argument('--limit', type=int, help='Process at most N papers (testing)')
    parser.add_argument('--user', type=int,
                        help='Restrict to papers authored by this Users.UserID')
    parser.add_argument('--department', type=int,
                        help='Restrict to papers by current researchers in this DepartmentID')
    parser.add_argument('--attributed', action='store_true',
                        help='Only papers linked to at least one Litrix author (dashboard-visible)')
    parser.add_argument('--import-run', dest='import_run', type=int, default=None,
                        help='Phase 3.6: restrict to papers with a PaperImportRecord in this '
                             'ImportRunID (OperationType CREATED or UPDATED) -- the papers a '
                             'single ingestion run actually touched, e.g. '
                             '`--apply --import-run 4`. Independent of --source/--user/etc. '
                             '(ANDed with them). Default (omitted) leaves selection unchanged.')
    parser.add_argument('--paper-id', dest='paper_id', type=int, action='append', default=None,
                        help='Phase 3.6: restrict to this PaperID. Repeatable '
                             '(`--paper-id 101 --paper-id 102`). Independent of every other '
                             'filter (ANDed with them). Default (omitted) leaves selection '
                             'unchanged.')
    parser.add_argument('--resume',    dest='resume', action='store_true',  default=True,
                        help='Skip already-verified papers (default)')
    parser.add_argument('--no-resume', dest='resume', action='store_false',
                        help='Re-process even verified papers')
    parser.add_argument('--re-verify', action='store_true',
                        help='Re-run on ALL papers (overrides --resume)')
    parser.add_argument('--retry-pending', action='store_true',
                        help='Only retry papers that were previously marked pending-review')
    parser.add_argument('--only-status', choices=['false', 'null', 'pending'], default=None,
                        help='Restrict to papers currently in this verification status: '
                             '"false" = AffiliationVerified = FALSE, "null" = '
                             'AffiliationVerified IS NULL, "pending" = VerificationSource '
                             '= pending-review. Independent of --resume/--re-verify (ANDed '
                             'with them) — e.g. `--re-verify --only-status false` targets '
                             'exactly today\'s known-bad backlog without touching resume. '
                             'Default (omitted) leaves selection unchanged — the sync chain '
                             '(accounts/sync_views.py) never passes this flag.')
    parser.add_argument('--include-manual-review', action='store_true', default=False,
                        help='Phase 3.4 Slice 1b: allow this run to select/overwrite '
                             'papers whose VerificationSource is "manual-review" (a '
                             'human reviewer\'s decision). Default OFF — those rows are '
                             'always excluded (fetch) and their writes always skipped '
                             '(defense in depth), unless this flag is passed.')
    parser.add_argument('--skip-current-revision', action='store_true', default=False,
                        help='Phase 3.4 Slice 1b: exclude papers already stamped with '
                             'the CURRENT logic_revision '
                             '(VerificationDetails->>\'logic_revision\' = LOGIC_REVISION). '
                             'Lets an interrupted targeted run (e.g. --re-verify '
                             '--only-status false) resume without reprocessing rows the '
                             'new logic already handled. Independent of --resume (keyed '
                             'only on verifier_version). Default OFF leaves the WHERE '
                             'clause unchanged.')
    # Year scope: --years and --all-years are mutually exclusive so a
    # contradictory `--all-years --years 2025` FAILS LOUDLY instead of one
    # silently winning. Omitting BOTH = the maintenance default (every paper).
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--years', type=str, default=None,
                       help='Comma-separated PubYear scope, e.g. "2025,2026,2027". '
                            'DEFAULT (omitted) = EVERY paper, all years + NULL-year '
                            '(this is a maintenance tool). Pass this only to narrow. '
                            'Mutually exclusive with --all-years.')
    scope.add_argument('--all-years', dest='all_years', action='store_true',
                       help='Explicit "every paper" (all years + NULL-year) — same as '
                            'the default; kept for self-documentation. Mutually '
                            'exclusive with --years.')

    args = parser.parse_args()

    # Open connection (kwargs avoid DSN string parsing pitfalls)
    log.info('Connecting to database...')
    try:
        conn = psycopg2.connect(connect_timeout=15, **DB_KWARGS)
    except psycopg2.Error as e:
        log.error(f'DB connection failed: {e}')
        sys.exit(1)
    log.info('Connected.')

    # Parse the optional year scope once so the report and the run agree.
    report_years = None
    if getattr(args, 'years', None):
        report_years = [int(y.strip()) for y in args.years.split(',') if y.strip()]

    all_years = getattr(args, 'all_years', False)
    try:
        if args.report:
            cmd_report(conn, report_years, all_years=all_years)
        else:
            cmd_verify(conn, args)
            if args.apply:
                # cmd_verify can run for a long time on a large backlog
                # (many slow external HTTP calls per paper) - the single
                # connection opened at the top of main() can go stale/get
                # dropped by the DB provider by the time we get here
                # (observed live: "SSL connection has been closed
                # unexpectedly" from cmd_report right after a long verify
                # run, 2026-08-10). Reconnect rather than reuse a
                # connection that's been open the whole time cmd_verify
                # was running - same fix as sync_views.py's
                # _run_project_script for the identical failure mode.
                try:
                    conn.close()
                except Exception:
                    pass
                conn = psycopg2.connect(connect_timeout=15, **DB_KWARGS)
                cmd_report(conn, report_years, all_years=all_years)
    finally:
        conn.close()


if __name__ == '__main__':
    main()
