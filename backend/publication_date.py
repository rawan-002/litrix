"""Publication dates: which source to believe, and how to show the result.

Pure: no database, no network. "PubYear" stays the only year used by KPIs,
quartiles and reports; nothing here changes it.

THE COLLEGE HAS NOT DECIDED between the online year and the issue year. The
preference lives in choose_crossref() alone: change it there, re-run
tools/enrich_from_wos.py, and every date the tool wrote is worked out again.
"""
from __future__ import annotations

from datetime import date

from wos_export import PublicationDate

WOS, CROSSREF_PRINT, CROSSREF_ONLINE = 'wos', 'crossref-print', 'crossref-online'
# Dates the enrichment tool may replace. Any other source, 'manual' included, is off limits.
TOOL_SOURCES = frozenset({WOS, CROSSREF_PRINT, CROSSREF_ONLINE})

MONTH_NAMES = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def parse_crossref_date(value):
    """A Crossref {'date-parts': [[y, m, d]]} -> PublicationDate or None. 1 January
    is the value publishers send when they only know the year, so it counts as a year."""
    try:
        parts = [int(p) for p in value['date-parts'][0] if p is not None]
        if len(parts) >= 3 and parts[1:3] != [1, 1]:
            return PublicationDate(date(*parts[:3]), 'day', parts[1])
        if len(parts) == 2:
            return PublicationDate(date(parts[0], parts[1], 1), 'month', parts[1])
        return PublicationDate(date(parts[0], 1, 1), 'year')
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def choose_crossref(printed, online, year):
    """(PublicationDate, source), or None when neither date is in `year`.

    1. The print date, when it is in `year` and has a month.
    2. The online date, when it is in `year` and has a month. If a print date
       exists it is then either year-only for the same year, or from another year.
    3. Whatever confirms the year alone."""
    in_year = [(d, source) for d, source in ((printed, CROSSREF_PRINT), (online, CROSSREF_ONLINE))
               if d and d.value.year == year]
    with_month = [c for c in in_year if c[0].precision != 'year']
    return next(iter(with_month or in_year), None)


def refine(wos_date, crossref):
    """The better of a WoS date and a choose_crossref() result for the same year.
    Crossref only adds detail: its month must be the WoS month (or inside the WoS
    month range), and it must say more than WoS does."""
    if wos_date.precision == 'day' or not crossref or crossref[0].precision == 'year':
        return wos_date, WOS
    found = crossref[0]
    if found.value.year != wos_date.value.year:
        return wos_date, WOS
    if wos_date.precision == 'month':
        is_range = wos_date.last_month != wos_date.value.month
        if not wos_date.value.month <= found.value.month <= wos_date.last_month:
            return wos_date, WOS
        if found.precision == 'month' and not is_range:
            return wos_date, WOS
    return crossref


def format_publication_date(value, precision, pub_year):
    """'8 Dec 2025', 'Dec 2025' or '2025'; None when nothing is known. The year
    always comes from "PubYear": a date that disagrees with it is not shown."""
    if value is not None and pub_year == value.year:
        if precision == 'day':
            return f'{value.day} {MONTH_NAMES[value.month - 1]} {value.year}'
        if precision == 'month':
            return f'{MONTH_NAMES[value.month - 1]} {value.year}'
    return str(pub_year) if pub_year else None
