"""Crossref publication dates, and the year of the issue.

College rule since 2026-12-27: "PubYear" is the year of the journal issue or
proceedings volume, not the year the paper went online. issue_year_of() is the
only place that decides it. The importers call year_for_new_paper() when they
insert a paper; nothing here changes the year of a stored paper. To compare
stored years, see tools/issue_year_audit.py.

LITRIX_CONTACT_EMAIL, when set, is sent to Crossref for its polite pool.
"""
import json
import os
import threading
import time
import urllib.parse
from datetime import date

import requests

import publication_date as pd
from doi_pipeline.normalize import normalize_doi

CACHE_DIR = os.path.join('reports', 'crossref_dates')
CROSSREF_URL = 'https://api.crossref.org/works'
BATCH_SIZE = 40
CROSSREF_FIELDS = ('published-print', 'published-online')
SELECTABLE = frozenset(CROSSREF_FIELDS)     # Crossref refuses select=journal-issue


class CrossrefDates:
    """{DOI: {'published-print': ..., 'published-online': ...}} with a disk cache.
    A DOI Crossref does not know is cached as {}. A failed request is not cached,
    and get() returns None for it. cache_dir=None: no disk cache."""

    fields = CROSSREF_FIELDS

    def __init__(self, cache_dir=CACHE_DIR, refresh=False, delay=1.1, session=None, timeout=60, attempts=3):
        self.cache_dir, self.refresh, self.delay = cache_dir, refresh, delay
        self.timeout, self.attempts = timeout, attempts
        self.session = session or requests.Session()
        contact = os.environ.get('LITRIX_CONTACT_EMAIL')
        self.headers = {'User-Agent': 'Litrix-WosEnrichment/1.0' + (f' (mailto:{contact})' if contact else '')}
        self.found = {}

    def _path(self, doi):
        return os.path.join(self.cache_dir, urllib.parse.quote(doi, safe='') + '.json')

    def _load(self, doi):
        if not self.cache_dir:
            return None
        try:
            with open(self._path(doi), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self, doi, item):
        self.found[doi] = item
        if not self.cache_dir:
            return
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(self._path(doi) + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(item, f)
        os.replace(self._path(doi) + '.tmp', self._path(doi))

    def _get(self, url, params=None):
        """(status, message or None). Status None: no answer."""
        for attempt in range(self.attempts):
            time.sleep(self.delay * (1 + 4 * attempt))
            try:
                r = self.session.get(url, params=params, headers=self.headers, timeout=self.timeout)
                if r.status_code == 200:
                    return 200, r.json()['message']
                if r.status_code != 429 and r.status_code < 500:
                    return r.status_code, None
            except (requests.RequestException, ValueError, KeyError):
                pass
        return None, None

    def _single(self, doi):
        status, message = self._get(f'{CROSSREF_URL}/{urllib.parse.quote(doi, safe="")}')
        if status == 200:
            self._save(doi, {k: message[k] for k in self.fields if k in message})
        elif status == 404:
            self._save(doi, {})

    def load(self, dois):
        todo = []
        for doi in dois:
            cached = None if self.refresh else self._load(doi)
            if cached is None:
                todo.append(doi)
            else:
                self.found[doi] = cached
        # A comma separates filters, so such a DOI cannot go in a batch.
        singles = [d for d in todo if ',' in d]
        batched = [d for d in todo if ',' not in d]
        print(f'Crossref: {len(dois)} DOIs, {len(dois) - len(todo)} cached, {len(todo)} to ask')
        for i in range(0, len(batched), BATCH_SIZE):
            batch = batched[i:i + BATCH_SIZE]
            params = {'filter': ','.join(f'doi:{d}' for d in batch), 'rows': BATCH_SIZE * 2}
            if set(self.fields) <= SELECTABLE:
                params['select'] = ','.join(('DOI',) + self.fields)
            status, message = self._get(CROSSREF_URL, params)
            if status == 200:
                items = {item['DOI'].lower(): item for item in message['items']}
                for doi in batch:
                    self._save(doi, {k: v for k, v in items.get(doi, {}).items() if k in self.fields})
            elif status is not None:    # one malformed DOI makes Crossref refuse the whole batch
                singles += batch
        for doi in singles:
            self._single(doi)
        failed = [d for d in dois if d not in self.found]
        if failed:
            print(f'Crossref did not answer for {len(failed)} DOIs; their dates keep what is known. Run again later.')

    def get(self, doi):
        """(print date, online date) or None when Crossref could not be asked."""
        item = self.found.get(doi)
        return None if item is None else tuple(pd.parse_crossref_date(item.get(k)) for k in CROSSREF_FIELDS)


# ---------------------------------------------------------------------------
# The year of the issue
# ---------------------------------------------------------------------------

def _year(value):
    try:
        year = int(value['date-parts'][0][0])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return year if 1800 <= year <= date.today().year + 2 else None


def issue_year_of(item):
    """The issue year of a Crossref work, or None when Crossref has no issue date.
    Its online date is not one."""
    item = item or {}
    issue = item.get('journal-issue') or {}
    return (_year(item.get('published-print')) or _year(issue.get('published-print'))
            or _year(issue.get('published-online')))


class IssueDates(CrossrefDates):
    fields = ('published-print', 'journal-issue')

    def __init__(self, cache_dir=os.path.join('reports', 'crossref_issue_dates'), **kw):
        super().__init__(cache_dir, **kw)

    def year(self, doi):
        """(answered, issue year or None)."""
        item = self.found.get(doi)
        return item is not None, issue_year_of(item)


class _Lookup:
    """One paper at a time while importing. Crossref must never hold an import
    up, so one short request is made, and after three slow or failed ones in a
    row it is left alone for a while."""
    TIMEOUT, SLOW, STRIKES, PAUSE = 5, 2, 3, 300

    def __init__(self):
        self.lock, self.strikes, self.paused_until = threading.Lock(), 0, 0

    def ask(self, doi):
        if time.monotonic() < self.paused_until:
            return None
        client = IssueDates(cache_dir=None, delay=0.1, timeout=self.TIMEOUT, attempts=1)
        started = time.monotonic()
        client._single(doi)
        answered, year = client.year(doi)
        with self.lock:
            slow = not answered or time.monotonic() - started > self.SLOW
            self.strikes = self.strikes + 1 if slow else 0
            if self.strikes >= self.STRIKES:
                self.strikes, self.paused_until = 0, time.monotonic() + self.PAUSE
                print('  Crossref is slow or not answering: the next papers keep the year of their source. '
                      'tools/issue_year_audit.py lists them later.')
        return year


_lookup = _Lookup()


def issue_year(doi):
    """The issue year of this DOI, or None: no DOI, no issue date, no answer.
    Never raises."""
    try:
        doi = normalize_doi(doi)
        return _lookup.ask(doi) if doi else None
    except Exception as e:
        print(f'  Issue year not checked for {doi}: {type(e).__name__}')
        return None


def year_for_new_paper(doi, source_year, source):
    """(year to store, who supplied it) for a paper about to be inserted."""
    year = issue_year(doi)
    if not year:
        return source_year, source
    if year != source_year:
        print(f'  Year of the issue: {year} ({source} says {source_year}) for {doi}')
    return year, 'CrossRef'
