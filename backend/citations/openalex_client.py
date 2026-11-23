"""Shared OpenAlex client — the interface third-party-API callers go through
instead of calling api.openalex.org directly.

Used by citations/refresh_hybrid.py. Exists because the two call shapes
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
import time
import threading

import httpx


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
