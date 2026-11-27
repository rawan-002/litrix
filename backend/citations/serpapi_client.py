"""Shared SerpAPI request client -- the interface SerpAPI callers go through
instead of constructing serpapi.GoogleSearch directly.

Phase 2B (SerpAPI consolidation). Centralizes ONLY: API key injection, the
raw request execution (GoogleSearch(...).get_dict()), and HTTP timeout, plus
an opt-in generic retry/backoff loop for callers whose retry trigger is
purely "the HTTP call raised an exception". Query construction (engine, q,
author_id, num, start, sort...), response parsing (organic_results /
cited_by.graph / author profile fields), similarity scoring, attribution
logic, budget accounting, pagination, and pacing all stay in each consumer
-- this is deliberately NOT a business-logic layer.

Note on SerpAPI rate-limiting: unlike OpenAlex, SerpAPI signals a quota/rate
problem as an "error" key inside an otherwise-200 response body, not an HTTP
429 status. That is a content-level decision, so it stays in each consumer
(e.g. refresh_hybrid.py's own retry loop inspects it) -- execute() never
looks inside the returned dict.

Each existing consumer has a genuinely different retry posture
(scrapers/scholar.py: 5 attempts, flat 2s; citations/refresh_hybrid.py: 5
attempts, growing 2/4/6/8/10s, with its own "error"-key retry trigger;
citations/researcher.py and citations/backfill_scholar_names.py: no retry
at all). Those differences are real and are preserved by NOT imposing one
retry policy here -- execute() makes exactly one HTTP call, and every
existing consumer keeps its own original loop (unchanged) wrapping it.
request_with_retry() is provided for a future caller whose retry trigger is
a pure exception (not a content check); none of this phase's 4 consumers
use it, since each one's own working loop was lower-risk to keep as-is.
"""
import time

from serpapi import GoogleSearch

DEFAULT_TIMEOUT_MS = 60000  # serpapi SDK's own built-in default -- unchanged


class SerpApiClient:
    def __init__(self, api_key, timeout_ms=DEFAULT_TIMEOUT_MS):
        self.api_key = api_key
        self.timeout_ms = timeout_ms

    def execute(self, params):
        """One HTTP call. Injects api_key and the configured timeout, returns
        the raw dict exactly as GoogleSearch(...).get_dict() would -- including
        an "error" key on a logical API error -- or raises on a transport
        failure. Does not interpret the response; that stays with the caller."""
        p = dict(params)
        p["api_key"] = self.api_key
        return GoogleSearch(p, timeout=self.timeout_ms).get_dict()

    def request_with_retry(self, params, retries=1, backoff=None):
        """Opt-in convenience for a caller whose retry trigger is purely
        'the HTTP call raised an exception' -- never for a content-based
        trigger (e.g. an "error" key in a 200 response), which must stay in
        the caller's own loop.

        retries=1 (default): exactly one attempt, no retry.
        backoff: optional callable(attempt_index) -> seconds to sleep before
        the next attempt (called only between attempts, never after the
        last one). Returns the raw dict, or re-raises the last exception
        once `retries` attempts are exhausted."""
        last_exc = None
        for attempt in range(retries):
            try:
                return self.execute(params)
            except Exception as e:
                last_exc = e
                if attempt < retries - 1 and backoff is not None:
                    time.sleep(backoff(attempt))
        raise last_exc
