"""
Litrix lookup core - shared library for journal/paper metadata.

DESIGN NOTES
------------
1. Single shared requests.Session across all API calls -> connection
   reuse + lower TLS handshake overhead.
2. Configurable rate limit between requests (default 0.5s) so we don't
   trip CrossRef/OpenAlex rate limiters when running batches of 1000+.
3. Scimago CSV loaded lazily, once, into a module-level cache. Subsequent
   calls reuse it (~30K journals, fits in memory easily).
4. DuckDuckGo fallback is OPT-IN only. The base library never scrapes
   HTML - that's reserved for situations where the caller passes
   `try_web_fallback=True`.
5. Every external call is wrapped in try/except. A network failure for
   one paper never blows up the calling batch job.
6. Idempotent: same input -> same output (deterministic, except network).

USAGE
-----
    from analytics.lookups import paper_by_doi, journal_by_issn, lookup
    paper = paper_by_doi("10.1038/s41598-025-91911-2")
    journal = journal_by_issn(paper["issn"])
"""
from __future__ import annotations

import csv
import logging
import os
import re
import time
from difflib import SequenceMatcher
from typing import Iterable, List, Optional
from urllib.parse import quote_plus

import requests

from crossref_dates import doubtful, issue_year_of, own_year


logger = logging.getLogger(__name__)


class ProviderTransientError(Exception):
    """Phase 3.3: raised by _request_json() (only when its
    `raise_on_transient=True`, which only paper_metadata_by_doi()'s own
    call path opts into) for a network-level exception, an HTTP 429, or
    an HTTP 5xx response -- a failure where retrying later is expected to
    behave differently, unlike a clean "no data for this DOI" outcome.
    Never raised for any pre-existing caller (paper_by_doi(), the two
    title-match helpers) -- their "never raises" contract is unchanged.

    `retry_after` (optional, seconds) carries a 429 response's own
    Retry-After header when present and parseable as a plain integer
    (the HTTP-date form of that header is deliberately not parsed --
    out of scope, and `None` here just means "use the existing bounded-
    exponential backoff instead", never an error). paper_metadata_by_doi()
    propagates the LARGER of its two providers' values (conservative: if
    either one asked for a longer wait, honor that one) when it has to
    re-raise after both providers fail transiently."""
    def __init__(self, message, retry_after: Optional[int] = None):
        super().__init__(message)
        self.retry_after = retry_after


def _parse_retry_after_seconds(value: Optional[str]) -> Optional[int]:
    """Parses a Retry-After header's plain-integer-seconds form only (the
    overwhelmingly common one for CrossRef/OpenAlex 429s) -- the
    HTTP-date alternative form is deliberately not parsed; returns None
    for either a missing header or a value that isn't a plain integer,
    which the caller treats identically to "no hint given"."""
    if not value:
        return None
    try:
        seconds = int(str(value).strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


# -----------------------------------------------------------------------------
# Config (tunable from settings or environment)
# -----------------------------------------------------------------------------

REQUEST_TIMEOUT = 25
DOWNLOAD_TIMEOUT = 120
RATE_LIMIT_SECONDS = 0.5   # sleep between successive external API calls
USER_AGENT = ("Litrix/1.0 (research-analytics; mailto:admin@example.com) "
              "AppleWebKit/537.36")

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
}

# Scimago CSV cache path (the file is large; we keep it next to the module)
BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
SCIMAGO_FILE = os.path.join(BASE_DIR, "scimago_cache.csv")
SCIMAGO_URL  = "https://www.scimagojr.com/journalrank.php?out=xls"

# Match thresholds for fuzzy lookups
TITLE_MATCH_THRESHOLD     = 0.78  # Scimago name match
PAPER_TITLE_THRESHOLD     = 0.72  # CrossRef / OpenAlex title match

# Internal caches
_journals_by_issn: Optional[dict] = None
_journals_by_name: Optional[dict] = None
_session: Optional[requests.Session] = None
_last_request_at: float = 0.0


# -----------------------------------------------------------------------------
# Session + rate limiting
# -----------------------------------------------------------------------------

def _get_session() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(HEADERS)
    return _session


def _rate_limit():
    """Block briefly so we stay polite to external APIs."""
    global _last_request_at
    delta = time.time() - _last_request_at
    if delta < RATE_LIMIT_SECONDS:
        time.sleep(RATE_LIMIT_SECONDS - delta)
    _last_request_at = time.time()


def _request_json(url: str, params=None, timeout: int = REQUEST_TIMEOUT,
                   raise_on_transient: bool = False) -> Optional[dict]:
    """GET + parse JSON. Returns None on any failure - never raises, UNLESS
    `raise_on_transient=True` (Phase 3.3 addition, pure/optional -- every
    pre-existing caller omits it, so its "never raises" contract is
    completely unchanged for them: paper_by_doi() and its two title-match
    helpers below still swallow everything to None exactly as before).

    When `raise_on_transient=True`, a TRANSIENT failure -- a network-level
    exception (timeout, connection error, ...), an HTTP 429 (rate
    limited -- Phase 3.3 follow-up correction: previously NOT treated as
    transient, which let two 429s masquerade as a genuine NOT_FOUND), or
    an HTTP 5xx response -- raises ProviderTransientError instead of
    returning None. A CLEAN "no data" outcome (any OTHER non-200 status,
    or a 200 whose body isn't parseable JSON) still returns None either
    way -- only paper_metadata_by_doi() (via
    _paper_from_crossref()/_paper_from_openalex()'s own same-named,
    same-default param) opts into this, specifically so its caller
    (paper_metadata_service.process_job_inline() / this project's worker,
    process_paper_metadata_jobs.py) can tell "the provider(s) genuinely
    have nothing for this DOI" (NOT_FOUND, terminal, never retried) apart
    from "a provider call itself failed" (LOOKUP_EXCEPTION, via the
    existing generic exception catch at both call sites -- retried with
    backoff).

    `timeout` (Phase 3.3 addition, pure/optional -- defaults to the
    module's own REQUEST_TIMEOUT, so every pre-existing caller that omits
    it is unaffected) lets paper_metadata_by_doi()'s inline (request-path)
    caller bound the wait tighter than the worker's own 25s default --
    see paper_metadata_by_doi()'s own docstring below."""
    _rate_limit()
    try:
        r = _get_session().get(url, params=params, timeout=timeout)
    except requests.RequestException as exc:
        logger.debug("Network failure on %s: %s", url, exc)
        if raise_on_transient:
            raise ProviderTransientError(str(exc)) from exc
        return None
    if raise_on_transient and (r.status_code == 429 or 500 <= r.status_code < 600):
        logger.debug("HTTP %s (transient) on %s", r.status_code, url)
        retry_after = _parse_retry_after_seconds(r.headers.get("Retry-After")) if r.status_code == 429 else None
        raise ProviderTransientError(f"HTTP {r.status_code}", retry_after=retry_after)
    if r.status_code != 200:
        logger.debug("HTTP %s on %s", r.status_code, url)
        return None
    try:
        return r.json()
    except ValueError:
        logger.debug("Non-JSON response from %s", url)
        return None


# -----------------------------------------------------------------------------
# Normalizers
# -----------------------------------------------------------------------------

_DOI_PREFIX_RE = re.compile(r"^10\.\d{4,}/")
_HTML_TAGS_RE  = re.compile(r"<[^>]+>")
_WS_RE         = re.compile(r"\s+")
_NON_ALNUM_RE  = re.compile(r"[^\w\s]")
_DASH_VARIANTS = re.compile(r"[‐‑‒–—―−]")
_ISSN_RE       = re.compile(r"[^0-9Xx]")


def is_doi(text: str) -> bool:
    text = (text or "").strip()
    return "doi.org/" in text.lower() or bool(_DOI_PREFIX_RE.match(text))


def doi_value(text: str) -> str:
    text = (text or "").strip()
    if "doi.org/" in text.lower():
        text = text.split("doi.org/", 1)[-1]
    return text.strip().rstrip(".)]'")


def clean_text(text: str) -> str:
    text = _HTML_TAGS_RE.sub("", text or "")
    return _WS_RE.sub(" ", text).strip()


def clean_issn(text: str) -> str:
    return _ISSN_RE.sub("", text or "").upper()


def clean_name(text: str) -> str:
    text = (text or "").lower()
    text = _DASH_VARIANTS.sub("-", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def similarity(a: str, b: str) -> float:
    a, b = clean_name(a), clean_name(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


# -----------------------------------------------------------------------------
# Scimago loader (cached)
# -----------------------------------------------------------------------------

def _download_scimago() -> bool:
    """Pull Scimago's annual ranking CSV. Returns True on success."""
    try:
        session = _get_session()
        session.get("https://www.scimagojr.com/", timeout=REQUEST_TIMEOUT)
        r = session.get(SCIMAGO_URL, timeout=DOWNLOAD_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("Scimago download failed: %s", exc)
        return False
    if r.status_code != 200 or len(r.content) <= 100_000:
        logger.warning("Scimago response too small or non-200: %s, %s bytes",
                       r.status_code, len(r.content))
        return False
    with open(SCIMAGO_FILE, "wb") as f:
        f.write(r.content)
    return True


def _find_scimago_file() -> Optional[str]:
    """Locate a previously downloaded Scimago CSV in the lookups dir."""
    if os.path.exists(SCIMAGO_FILE) and os.path.getsize(SCIMAGO_FILE) > 100_000:
        return SCIMAGO_FILE
    for fname in os.listdir(BASE_DIR):
        low = fname.lower()
        if ("scimago" in low or low.startswith("scimagojr")) and low.endswith((".csv", ".xls")):
            path = os.path.join(BASE_DIR, fname)
            if os.path.getsize(path) > 100_000:
                if path != SCIMAGO_FILE:
                    with open(path, "rb") as src, open(SCIMAGO_FILE, "wb") as dst:
                        dst.write(src.read())
                return SCIMAGO_FILE
    return None


def _read_scimago():
    global _journals_by_issn, _journals_by_name
    if _journals_by_issn is not None:
        return _journals_by_issn, _journals_by_name

    if not _find_scimago_file() and not _download_scimago():
        logger.warning("Scimago CSV not available; journal enrichment disabled.")
        return None, None

    by_issn, by_name = {}, {}
    with open(SCIMAGO_FILE, "r", encoding="utf-8-sig", errors="replace") as f:
        reader = csv.DictReader(f, delimiter=";")
        for row in reader:
            row = {k: (v or "").strip().strip('"') for k, v in row.items() if k}
            title = row.get("Title", "")
            if title:
                by_name[clean_name(title)] = row
            for value in row.get("Issn", "").split(","):
                issn = clean_issn(value)
                if len(issn) == 8:
                    by_issn[issn] = row

    _journals_by_issn = by_issn
    _journals_by_name = by_name
    logger.info("Scimago loaded: %s by ISSN, %s by name",
                len(by_issn), len(by_name))
    return by_issn, by_name


def _parse_categories(text: str) -> List[dict]:
    items = []
    for part in (text or "").split(";"):
        part = part.strip().strip('"')
        if not part:
            continue
        m = re.match(r"^(.*?)\s*\(Q([1-4])\)\s*$", part)
        if m:
            items.append({"category": m.group(1).strip(), "quartile": f"Q{m.group(2)}"})
        else:
            items.append({"category": part, "quartile": "-"})
    return items


def _journal_row(row: dict) -> dict:
    sid = row.get("Sourceid", "")
    return {
        "journal_name":   row.get("Title", ""),
        "sourceid":       sid,
        "issns":          [clean_issn(x) for x in row.get("Issn", "").split(",") if clean_issn(x)],
        "publisher":      row.get("Publisher", ""),
        "country":        row.get("Country", ""),
        "region":         row.get("Region", ""),
        "type":           row.get("Type", ""),
        "open_access":    row.get("Open Access", ""),
        "sjr":            row.get("SJR", ""),
        "best_quartile":  row.get("SJR Best Quartile", ""),
        "h_index":        row.get("H index", ""),
        "coverage":       row.get("Coverage", ""),
        "areas":          row.get("Areas", ""),
        "categories":     _parse_categories(row.get("Categories", "")),
        "scimago_url":    f"https://www.scimagojr.com/journalsearch.php?q={sid}&tip=sid",
    }


# -----------------------------------------------------------------------------
# Public lookup functions
# -----------------------------------------------------------------------------

def journal_by_issn(issns: Optional[Iterable[str]]) -> Optional[dict]:
    by_issn, _ = _read_scimago()
    if by_issn is None:
        return None
    for value in issns or []:
        issn = clean_issn(value)
        if issn in by_issn:
            return _journal_row(by_issn[issn])
    return None


def journal_by_name(name: str) -> Optional[dict]:
    _, by_name = _read_scimago()
    if by_name is None or not name:
        return None

    key = clean_name(name)
    if key in by_name:
        return _journal_row(by_name[key])

    words = set(re.findall(r"\b\w{3,}\b", key))
    if not words:
        return None

    candidates = []
    for saved_name, row in by_name.items():
        saved_words = set(re.findall(r"\b\w{3,}\b", saved_name))
        if not saved_words:
            continue
        short, long_ = (words, saved_words) if len(words) <= len(saved_words) else (saved_words, words)
        overlap = len(short & long_) / len(short)
        if overlap >= 0.85:
            candidates.append((similarity(name, row.get("Title", "")), row))

    candidates.sort(key=lambda x: x[0], reverse=True)
    if candidates and candidates[0][0] >= TITLE_MATCH_THRESHOLD:
        return _journal_row(candidates[0][1])
    return None


def _strip_orcid_url(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    return (raw.replace("https://orcid.org/", "")
               .replace("http://orcid.org/", "").strip() or None)


def _crossref_authors(item: dict) -> List[dict]:
    """Ordered author list from a CrossRef work's raw `author[]` array.
    Each entry: {name, orcid, affiliation}. A malformed individual entry
    is skipped, never fails the whole extraction."""
    authors = []
    for a in item.get("author") or []:
        if not isinstance(a, dict):
            continue
        given  = clean_text(a.get("given", "") or "")
        family = clean_text(a.get("family", "") or "")
        name = f"{given} {family}".strip() or clean_text(a.get("name", "") or "")
        if not name:
            continue
        affs = [clean_text(x.get("name", "")) for x in (a.get("affiliation") or [])
                if isinstance(x, dict) and x.get("name")]
        authors.append({
            "name":        name,
            "orcid":       _strip_orcid_url(a.get("ORCID")),
            "affiliation": affs[0] if affs else None,
        })
    return authors


def _openalex_authors(data: dict) -> List[dict]:
    """Ordered author list from an OpenAlex work's raw `authorships[]` array."""
    authors = []
    for a in data.get("authorships") or []:
        if not isinstance(a, dict):
            continue
        author = a.get("author") or {}
        name = clean_text(author.get("display_name", "") or "")
        if not name:
            continue
        insts = [clean_text(i.get("display_name", "")) for i in (a.get("institutions") or [])
                 if isinstance(i, dict) and i.get("display_name")]
        if not insts:
            insts = [clean_text(x) for x in (a.get("raw_affiliation_strings") or []) if x]
        authors.append({
            "name":        name,
            # The ORCID printed on the paper. The one on author{} belongs to
            # OpenAlex's profile, which can mix people who share a name.
            "orcid":       _strip_orcid_url(a.get("raw_orcid")),
            "affiliation": insts[0] if insts else None,
        })
    return authors


def _reconstruct_openalex_abstract(inverted_index) -> Optional[str]:
    """OpenAlex stores the abstract as {word: [positions...]} rather than
    plain text (to avoid redistributing full-text verbatim under its terms).
    Reconstructs original word order. Returns None -- never partial or
    garbled text -- on any malformed input; a broken index must look
    identical to 'no abstract available', never surface as corrupted text."""
    if not inverted_index or not isinstance(inverted_index, dict):
        return None
    try:
        slots = {}
        max_pos = -1
        for word, positions in inverted_index.items():
            if not isinstance(positions, list):
                return None
            for pos in positions:
                if not isinstance(pos, int) or pos < 0:
                    return None
                slots[pos] = word
                max_pos = max(max_pos, pos)
        if max_pos < 0:
            return None
        return " ".join(slots.get(i, "") for i in range(max_pos + 1)).strip() or None
    except (TypeError, ValueError):
        return None


def _paper_from_crossref(doi: str, timeout: int = REQUEST_TIMEOUT,
                          raise_on_transient: bool = False) -> Optional[dict]:
    data = _request_json(f"https://api.crossref.org/works/{doi_value(doi)}", timeout=timeout,
                          raise_on_transient=raise_on_transient)
    if not data:
        return None
    item = data.get("message", {})
    titles   = [clean_text(x) for x in item.get("title", []) if x]
    journals = [clean_text(x) for x in item.get("container-title", []) if x]
    # The year of the issue (college rule), else what Crossref has.
    date = item.get("published-online") or item.get("issued") or {}
    issue_year = None if doubtful(item, own_year(item)) else issue_year_of(item)
    year = issue_year or (date.get("date-parts") or [[None]])[0][0]
    # CrossRef's `abstract`, when present, is JATS-XML-tagged text (e.g.
    # "<jats:p>...</jats:p>") -- clean_text()'s existing tag-stripping
    # regex already handles arbitrary XML tags, reused as-is rather than
    # writing a second stripper. Frequently absent -- never guessed here.
    raw_abstract = item.get("abstract")
    return {
        "source":      "CrossRef",
        "paper_title": titles[0] if titles else "",
        "journal":     journals[0] if journals else "",
        "issn":        item.get("ISSN", []) or [],
        "publisher":   item.get("publisher", ""),
        "year":        year,
        "issue_year":  issue_year,
        "issue_dates": {k: item[k] for k in ("published-print", "journal-issue") if item.get(k)},
        "doi":         item.get("DOI", ""),
        "type":        item.get("type", ""),
        "authors":     _crossref_authors(item),
        "abstract":    clean_text(raw_abstract) if raw_abstract else None,
    }


def _paper_from_openalex(doi: str, timeout: int = REQUEST_TIMEOUT,
                          raise_on_transient: bool = False) -> Optional[dict]:
    data = _request_json(f"https://api.openalex.org/works/doi:{doi_value(doi)}", timeout=timeout,
                          raise_on_transient=raise_on_transient)
    if not data:
        return None
    location = data.get("primary_location") or {}
    source = location.get("source") or {}
    found_doi = data.get("doi", "") or ""
    issns = list(source.get("issn") or [])
    if source.get("issn_l") and source["issn_l"] not in issns:
        issns.insert(0, source["issn_l"])
    if "doi.org/" in found_doi.lower():
        found_doi = found_doi.split("doi.org/", 1)[-1]
    return {
        "source":      "OpenAlex",
        "paper_title": clean_text(data.get("title", "")),
        "journal":     source.get("display_name", ""),
        "issn":        issns,
        "publisher":   source.get("host_organization_name", ""),
        "year":        data.get("publication_year"),
        "doi":         found_doi,
        "type":        data.get("type", "") or source.get("type", ""),
        "authors":     _openalex_authors(data),
        "abstract":    _reconstruct_openalex_abstract(data.get("abstract_inverted_index")),
    }


def paper_by_doi(doi: str) -> Optional[dict]:
    """Try CrossRef first, fallback to OpenAlex. Returns None if neither hits.

    Unchanged since before Phase 2 -- this is still a simple "first usable
    hit wins" lookup, kept exactly as-is because backfill_dois.py and
    enrich_quartiles.py (its only two existing callers) depend on this
    shape. The two parsers above now also return `authors`/`abstract`
    keys, which these existing callers simply never read -- additive, not
    a behavior change for them. See paper_metadata_by_doi() below for the
    DOI-based-submission workflow's own richer, enrichment-aware lookup."""
    for fn in (_paper_from_crossref, _paper_from_openalex):
        paper = fn(doi)
        if paper and (paper.get("journal") or paper.get("issn")):
            return paper
    return None


_METADATA_FIELDS = (
    "paper_title", "journal", "issn", "publisher", "year", "doi", "type",
    "authors", "abstract",
)


def _has_value(v) -> bool:
    """True for a genuinely-present value. Deliberately excludes None, '',
    and [] so an empty authors list or blank abstract reads as 'still
    missing' -- not as 'this provider already supplied it'."""
    if v is None:
        return False
    if isinstance(v, (str, list)):
        return len(v) > 0
    return True


def _safe_provider_call(fn, doi, timeout):
    """Calls `fn` (one of _paper_from_crossref/_paper_from_openalex) with
    raise_on_transient=True, catching ProviderTransientError LOCALLY --
    Phase 3.3 follow-up correction: each provider gets its own,
    INDEPENDENT chance; a transient failure on one must never prevent
    the other from being tried, and must never discard data the other
    one already returned. Returns (result_or_None, transient_error_or_None)
    -- the caller decides what the combination of both calls' outcomes
    means (usable data wins outright; otherwise transient beats clean
    "no data", since only a transient failure justifies a retry)."""
    try:
        return fn(doi, timeout=timeout, raise_on_transient=True), None
    except ProviderTransientError as exc:
        return None, exc


def paper_metadata_by_doi(doi: str, timeout: int = REQUEST_TIMEOUT) -> Optional[dict]:
    """Full metadata lookup for the DOI-based-submission workflow (Phase 2).

    CrossRef is the primary provider. When it produces a usable paper
    (same "has a journal or issn" bar paper_by_doi() uses), OpenAlex is
    additionally queried ONLY to enrich whichever _METADATA_FIELDS CrossRef
    left empty (most commonly `abstract`, which CrossRef rarely supplies)
    -- never to overwrite a field CrossRef already provided (_has_value()
    gate on the OpenAlex side). If CrossRef has no hit at all, OpenAlex is
    used as a full fallback instead, exactly as paper_by_doi() does.

    An unconditional second provider call on every lookup would double the
    external-request cost for no benefit when CrossRef already returned
    everything -- OpenAlex is only queried when something is still missing.

    `timeout` (Phase 3.3 addition) is threaded down to BOTH possible HTTP
    calls (CrossRef, then OpenAlex if still needed). Defaults to
    REQUEST_TIMEOUT (25s) -- the worker (process_paper_metadata_jobs.py)
    calls this with no override, so its own behavior is completely
    unchanged. The inline (request-path) caller
    (paper_metadata_service.process_job_inline()) passes a much tighter
    bound instead, since it runs synchronously inside an HTTP request/
    response cycle -- see that function's own docstring for the exact
    value and the worst-case total it implies.

    Phase 3.3 follow-up correction -- the two providers are now called
    INDEPENDENTLY (via _safe_provider_call() above), each one's own
    transient failure caught and remembered locally rather than
    propagating immediately:
      - If EITHER provider returns usable data, that data is returned
        (merged exactly as documented above) -- a transient failure on
        the OTHER call (most commonly the OpenAlex gap-fill after a good
        CrossRef hit, but symmetric: a CrossRef timeout no longer blocks
        trying OpenAlex as the fallback either) just leaves those fields
        unfilled. NOTHING is ever raised in this case -- good data is
        never discarded because of an unrelated failure.
      - If NEITHER call returns usable data, but AT LEAST ONE of them
        failed transiently (rather than answering definitively), raises
        ProviderTransientError -- the caller retries with backoff, since
        a different outcome is plausible later. The two providers' own
        `retry_after` values (set only for a 429 with a parseable
        Retry-After header) are combined by taking the LARGER one, if
        either is present.
      - If NEITHER call returns usable data AND BOTH answered
        definitively (a clean 404, or a 200 with no usable fields),
        returns None -- the one and only case the caller should treat as
        NOT_FOUND and never retry (see complete_job_failure()'s own
        `retryable` param).

    Neither caller (this project's worker, process_paper_metadata_jobs.py,
    and paper_metadata_service.process_job_inline()) needs a new
    try/except of its own for any of this -- both already wrap this
    whole call in a generic `except Exception`; this function only
    changes WHICH of the three outcomes above that existing catch (or
    its absence, for a clean return) now correctly leads to.

    Otherwise returns a dict with every _METADATA_FIELDS key, 'source'
    (this paper's primary provider), and 'field_sources' --
    {field_name: 'CrossRef'|'OpenAlex'} for every field with a genuine
    value, so a caller can display per-field provenance, not just a
    single overall source."""
    crossref, crossref_transient = _safe_provider_call(_paper_from_crossref, doi, timeout)
    has_crossref = bool(crossref) and (crossref.get("journal") or crossref.get("issn"))

    if has_crossref:
        merged = {k: v for k, v in crossref.items() if k != "issue_dates"}
        field_sources = {f: "CrossRef" for f in _METADATA_FIELDS if _has_value(merged.get(f))}

        missing = [f for f in _METADATA_FIELDS if not _has_value(merged.get(f))]
        if missing:
            # A transient failure HERE (the gap-fill call) is deliberately
            # swallowed, not remembered -- CrossRef already gave us
            # usable data, so this whole function returns successfully
            # either way; there is nothing to retry for.
            openalex, _openalex_transient_unused = _safe_provider_call(_paper_from_openalex, doi, timeout)
            if openalex:
                for f in missing:
                    if _has_value(openalex.get(f)):
                        merged[f] = openalex[f]
                        field_sources[f] = "OpenAlex"

        merged["field_sources"] = field_sources
        return merged

    # CrossRef had nothing usable -- full OpenAlex fallback, tried
    # regardless of whether CrossRef failed transiently or answered
    # definitively (OpenAlex gets its own independent chance either way).
    openalex, openalex_transient = _safe_provider_call(_paper_from_openalex, doi, timeout)
    if openalex and (openalex.get("journal") or openalex.get("issn")):
        openalex["field_sources"] = {
            f: "OpenAlex" for f in _METADATA_FIELDS if _has_value(openalex.get(f))
        }
        # A CrossRef record without a journal can still know the issue year.
        if crossref and crossref.get("issue_year") and not doubtful(crossref["issue_dates"], openalex.get("year")):
            openalex["year"] = crossref["issue_year"]
            openalex["field_sources"]["year"] = "CrossRef"
        return openalex

    if crossref_transient or openalex_transient:
        retry_afters = [e.retry_after for e in (crossref_transient, openalex_transient)
                         if e is not None and e.retry_after is not None]
        raise ProviderTransientError(
            "neither provider returned usable data and at least one failed transiently",
            retry_after=max(retry_afters) if retry_afters else None,
        )
    return None


def _best_crossref_title_match(title: str) -> Optional[dict]:
    data = _request_json("https://api.crossref.org/works",
                         {"query.title": title, "rows": 5})
    if not data:
        return None
    items = data.get("message", {}).get("items", [])
    best, best_score = None, 0.0
    for item in items:
        item_title = clean_text((item.get("title") or [""])[0])
        score = similarity(title, item_title)
        if score > best_score:
            best, best_score = item, score
    if not best or best_score < PAPER_TITLE_THRESHOLD:
        return None
    doi = best.get("DOI")
    if not doi:
        return None
    paper = paper_by_doi(doi)
    if paper:
        paper["doi_found_from_title"] = True
        paper["title_match_score"] = round(best_score, 3)
    return paper


def _best_openalex_title_match(title: str) -> Optional[dict]:
    data = _request_json(
        "https://api.openalex.org/works",
        {"search": title, "per-page": 5,
         "select": "doi,title,publication_year,primary_location"},
    )
    if not data:
        return None
    items = data.get("results", [])
    best, best_score = None, 0.0
    for item in items:
        item_title = clean_text(item.get("title", ""))
        score = similarity(title, item_title)
        if score > best_score:
            best, best_score = item, score
    if not best or best_score < PAPER_TITLE_THRESHOLD:
        return None
    doi = best.get("doi") or ""
    if not doi:
        return None
    paper = paper_by_doi(doi)
    if paper:
        paper["doi_found_from_title"] = True
        paper["title_match_score"] = round(best_score, 3)
    return paper


def paper_by_title(title: str) -> Optional[dict]:
    """Find a paper (and its DOI) from just a title via CrossRef -> OpenAlex."""
    if not title or len(title.strip()) < 8:
        return None
    for fn in (_best_crossref_title_match, _best_openalex_title_match):
        paper = fn(title)
        if paper:
            return paper
    return None


def lookup(query: str) -> dict:
    """High-level: accept DOI / journal name / paper title and return everything."""
    query = (query or "").strip()
    result = {"input": query, "paper": None, "scimago": None}
    if not query:
        return result

    if is_doi(query):
        paper = paper_by_doi(query)
        result["paper"] = paper
        if paper:
            result["scimago"] = (
                journal_by_issn(paper.get("issn"))
                or journal_by_name(paper.get("journal", ""))
            )
        return result

    journal = journal_by_name(query)
    if journal:
        result["scimago"] = journal
        return result

    paper = paper_by_title(query)
    result["paper"] = paper
    if paper:
        result["scimago"] = (
            journal_by_issn(paper.get("issn"))
            or journal_by_name(paper.get("journal", ""))
        )
    return result
