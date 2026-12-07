"""Shared OpenAlex client — the interface third-party-API callers go through
instead of calling api.openalex.org directly.

Used by citations/refresh_hybrid.py, scrapers/scholar.py, scrapers/orcid.py,
and scrapers/manual.py. Exists because the two call shapes
OpenAlex offers have very different cost: a DOI/ID lookup (works/doi:...) is
a free single-entity call, but a title SEARCH (works?search=...) is billed
against the account's $1/day budget (~$0.001/call per OpenAlex's pricing
docs). A caller with no budget awareness can burn through that in one
--all run and start getting 429-blocked mid-run with no graceful stop —
exactly what happened running refresh_hybrid.py --apply --all on
2026-11-23. This client tracks paid search calls against a budget and stops
issuing them (returning None, same as "no match") once it's spent, instead
of retrying into repeated 429s.
"""
import logging
import time
import threading

import httpx

# Security fix (2026-12-07): httpx logs every request at INFO
# ("HTTP Request: GET <url> ..."), and _get() below puts api_key/mailto
# into the query string -- so if anything in this process has turned root
# logging up to INFO (e.g. a stray `logging.basicConfig(level=INFO)`
# elsewhere in the same process), that line would otherwise print the key
# and contact email in full. Pinned here, at import, regardless of
# whatever the root logger is configured to -- a logger's own level gates
# a record before any handler sees it, so this holds even if some other
# module later calls basicConfig() with level=INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class OpenAlexBudgetExceeded(Exception):
    """Raised by search_by_title() once the configured search budget is spent."""


class OpenAlexClient:
    def __init__(self, contact_email, api_key=None, search_budget=None, timeout=20):
        self.contact_email = contact_email
        self.api_key = api_key
        self.search_budget = search_budget  # None = unlimited
        self.timeout = timeout
        self._local = threading.local()
        self._lock = threading.Lock()
        self.searches_used = 0
        self.budget_exhausted = False

    def _client(self):
        if not hasattr(self._local, "c"):
            self._local.c = httpx.Client(
                timeout=self.timeout,
                headers={"User-Agent": f"LitrixOpenAlexClient/1.0 (mailto:{self.contact_email})"},
            )
        return self._local.c

    def _get(self, url, params=None, retries=5):
        p = dict(params or {})
        p["mailto"] = self.contact_email
        if self.api_key:
            p["api_key"] = self.api_key
        backoff = [10, 30, 60, 120, 180]
        for attempt in range(retries):
            try:
                r = self._client().get(url, params=p)
                if r.status_code == 429:
                    wait = backoff[min(attempt, len(backoff) - 1)]
                    ra = r.headers.get("Retry-After")
                    if ra and ra.isdigit():
                        wait = max(wait, min(int(ra), 300))
                    time.sleep(wait)
                    continue
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                return r.json()
            except Exception:
                time.sleep(2 + attempt * 2)
        return None

    def lookup_by_doi(self, doi):
        """Free single-entity call — not counted against the search budget."""
        clean = str(doi).strip().lower().removeprefix("https://doi.org/").removeprefix("doi.org/")
        return self._get(f"https://api.openalex.org/works/doi:{clean}")

    def request(self, path, params=None, retries=None):
        """Generic GET against any OpenAlex path: filtered listings
        ('works' + filter/cursor), single-entity lookups by id/orcid
        ('authors/orcid:...', 'authors/A123...'), or author/institution
        search. Free -- not counted against the search budget (only
        search_by_title()'s paid works?search= calls are). Shares this
        client's retry/backoff/timeout/mailto/api_key handling. Callers
        that paginate pass their own cursor param and loop themselves.

        `retries`: None (default) uses _get()'s own documented default --
        5 attempts, backoff [10,30,60,120,180]s, honoring Retry-After on
        429. An explicit positive int overrides the attempt count instead
        (retries=1 means exactly one attempt, no retry). Anything else
        (0, a negative number, a non-int) raises ValueError."""
        url = f"https://api.openalex.org/{path}"
        if retries is None:
            return self._get(url, params)
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 1:
            raise ValueError(f"retries must be a positive int or None, got {retries!r}")
        return self._get(url, params, retries=retries)

    def search_by_title(self, title, per_page=5):
        """Paid SEARCH call. Returns None once the configured budget is spent
        instead of calling the API — same signature as a genuine no-match, so
        callers don't need a separate branch, but `self.budget_exhausted`
        lets them log/report it distinctly if they want to."""
        with self._lock:
            if self.search_budget is not None and self.searches_used >= self.search_budget:
                self.budget_exhausted = True
                return None
            self.searches_used += 1
        return self._get("https://api.openalex.org/works", {"search": title, "per-page": per_page})
