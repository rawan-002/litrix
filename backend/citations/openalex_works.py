"""Every work of one OpenAlex filter, without cursor paging.

OpenAlex answers 401 to every cursor page after the first when no API key is
sent, so a list of more than 200 works was cut or failed. A request without a
cursor needs no key: it returns up to 200 works and the number of works that
match. When more match, the publication dates are split in two and each half is
asked for, and so on.

Used by scrapers/orcid.py and scrapers/openalex_new_papers.py. No .env, no DB.
"""
import time
from datetime import date, timedelta

PER_PAGE = 200
REQUEST_DELAY_SECONDS = 0.2
FIRST_DAY = date(1950, 1, 1)  # only where the splitting starts: older works are in the first window

# Only PAGINATION_COMPLETE means that the list may be used as the full list.
PAGINATION_COMPLETE = 'pagination_complete'
PAGINATION_INCOMPLETE = 'pagination_incomplete'  # OpenAlex answered, but works are missing from the list
FETCH_FAILED = 'fetch_failed'                    # a request got no usable answer


def author_works_filter(author_id):
    aid = author_id.strip()
    if not aid.startswith('A') and not aid.startswith('https://'):
        aid = 'A' + aid
    return f'author.id:{aid}'


def fetch_works(get, works_filter, since=None):
    """(works, status) of an OpenAlex works filter, each work once.

    get(path, params): the parsed answer, or None when there is none
    (orcid.openalex_get). since: only works published on or after this date.

    PAGINATION_INCOMPLETE: one day has more than 200 works, or the windows
    together do not give the number of works that the same request without
    windows reports. A work without a publication date is in no window, so it
    shows up there."""
    def ask(start, end):
        """(works, number that match), or None."""
        dates = [f'from_publication_date:{start}'] if start else []
        dates += [f'to_publication_date:{end}'] if end else []
        data = get('works', {'filter': ','.join([works_filter, *dates]), 'per-page': PER_PAGE})
        count = ((data or {}).get('meta') or {}).get('count')
        return None if count is None else (data.get('results') or [], count)

    answer = ask(since, None)
    if not answer:
        return [], FETCH_FAILED
    works, total = answer
    if total <= PER_PAGE:
        return works, PAGINATION_COMPLETE if len(works) == total else PAGINATION_INCOMPLETE

    low, high = since or FIRST_DAY, date(date.today().year + 2, 12, 31)
    found, complete = {}, True

    def halves(start, end):
        middle = start + (end - start) // 2
        return [(middle + timedelta(days=1), end), (start, middle)]  # a stack: the older half is next

    windows = halves(low, high)
    while windows:
        start, end = windows.pop()
        time.sleep(REQUEST_DELAY_SECONDS)
        # The outer windows are open, so no date is outside all of them.
        answer = ask(start if since or start > low else None, end if end < high else None)
        if not answer:
            return list(found.values()), FETCH_FAILED
        works, count = answer
        if count > PER_PAGE and start < end:
            windows += halves(start, end)
            continue
        complete = complete and len(works) == count  # one day above 200: the rest cannot be read
        found.update((w.get('id') or id(w), w) for w in works)
    return list(found.values()), PAGINATION_COMPLETE if complete and len(found) == total else PAGINATION_INCOMPLETE
