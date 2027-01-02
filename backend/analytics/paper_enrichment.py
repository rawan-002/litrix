"""The publication date and Web of Science fields shown with a paper.

Every endpoint that returns papers calls add_paper_enrichment() on its finished
list, so the display rules live in one place. Public endpoints use it too: it
never selects "MemberAddresses". Those go only to reviewers, through
affiliation_review_service.fetch_wos_evidence().
"""
import re

from publication_date import format_publication_date
from wos_export import badge_names, record_url

# The one condition behind every Web of Science count, over the alias rp. The SQL
# function holds the rule (migrations/20261224_wos_counts.sql); the views call it too.
IN_WOS = 'paper_in_wos(rp."PaperID", rp."TenantID")'
_BREAKDOWN_NAMES = ('SCIE', 'SSCI', 'AHCI', 'ESCI', 'CPCI', 'BKCI')


def wos_breakdowns(cur, groups):
    """{key: {'SCIE': n, ...}} for {key: paper ids that count as Web of Science}.
    A paper in two indexes adds one to each, so the numbers can add up to more
    than the total."""
    # The record must be in the paper's own tenant, as in paper_in_wos().
    cur.execute('''
        SELECT w."PaperID", w."IndexNames"
        FROM "PaperWosRecord" w
        JOIN "ResearchPaper" rp ON rp."PaperID" = w."PaperID" AND rp."TenantID" = w."TenantID"
        WHERE w."PaperID" = ANY(%s)
    ''', [sorted({pid for ids in groups.values() for pid in ids})])
    names = {pid: badge_names(codes) for pid, codes in cur.fetchall()}
    return {key: {name: sum(name in names[pid] for pid in ids) for name in _BREAKDOWN_NAMES}
            for key, ids in groups.items()}


def fetch_paper_enrichment(cur, tenant_id, paper_ids):
    """{PaperID: {'pub_date_display': '8 Dec 2025' | 'Dec 2025' | '2025' | None,
                  'wos': {'indexes': [...], 'url': ...} | None}}
    A paper without a record has wos = None. That is not "not indexed": our
    exports do not prove it, so nothing may be shown for it."""
    cur.execute('''
        SELECT rp."PaperID", rp."PubDate", rp."PubDatePrecision", rp."PubYear", w."WosID", w."IndexNames"
        FROM "ResearchPaper" rp
        LEFT JOIN "PaperWosRecord" w ON w."PaperID" = rp."PaperID" AND w."TenantID" = %s
        WHERE rp."PaperID" = ANY(%s)
    ''', [tenant_id, list(paper_ids)])
    return {
        pid: {
            'pub_date_display': format_publication_date(value, precision, year),
            'wos': {'indexes': badge_names(codes), 'url': record_url(wos_id)} if wos_id else None,
        }
        for pid, value, precision, year, wos_id, codes in cur.fetchall()
    }


def add_paper_enrichment(cur, tenant_id, papers):
    """Adds both fields to a list of paper dicts that have 'paper_id'. Returns the list."""
    found = fetch_paper_enrichment(cur, tenant_id, [p['paper_id'] for p in papers]) if papers else {}
    for p in papers:
        p.update(found.get(p['paper_id']) or {'pub_date_display': None, 'wos': None})
    return papers


EXPORT_HEADERS = ['Publication Date', 'Web of Science (ISI)', 'Web of Science Record']


def export_cells(enrichment):
    """The EXPORT_HEADERS cells for one fetch_paper_enrichment() value (or None)."""
    wos = (enrichment or {}).get('wos')
    return [(enrichment or {}).get('pub_date_display') or '',
            ', '.join(wos['indexes']) or 'Yes' if wos else '',
            wos['url'] if wos else '']


# ---------------------------------------------------------------------------
# Month filter (search)
# ---------------------------------------------------------------------------

def parse_month(text):
    """'2025-03' -> months since year 0, or None when empty. ValueError when malformed."""
    if not text:
        return None
    m = re.fullmatch(r'((?:19|20)\d\d)-(0[1-9]|1[0-2])', text)
    if not m:
        raise ValueError(f'{text!r} is not a month (use YYYY-MM)')
    return int(m.group(1)) * 12 + int(m.group(2)) - 1


# A stored month counts only while its year agrees with "PubYear", like the display.
_MONTH_KNOWN = ('(rp."PubDate" IS NOT NULL AND rp."PubDatePrecision" IN (\'month\', \'day\') '
                'AND EXTRACT(YEAR FROM rp."PubDate") = rp."PubYear")')
_MONTH_NUMBER = '(rp."PubYear" * 12 + EXTRACT(MONTH FROM rp."PubDate")::int - 1)'


def month_range_clauses(first, last):
    """(inside, left_out) boolean SQL over the alias rp. `first`/`last` are
    parse_month() results; None means open. Both are integers we computed, so
    they are safe to place in the SQL text.

    inside    the paper's month is in the range; when only its year is known,
              all twelve months of that year are.
    left_out  only the year is known and it is partly inside the range, so the
              month alone would have decided."""
    low, high = first if first is not None else 0, last if last is not None else 10 ** 6
    january, december = 'rp."PubYear" * 12', '(rp."PubYear" * 12 + 11)'
    whole_year = f'({january} >= {low} AND {december} <= {high})'
    inside = (f'(rp."PubYear" IS NOT NULL AND CASE WHEN {_MONTH_KNOWN} '
              f'THEN {_MONTH_NUMBER} BETWEEN {low} AND {high} ELSE {whole_year} END)')
    left_out = (f'(rp."PubYear" IS NOT NULL AND {_MONTH_KNOWN} IS NOT TRUE '
                f'AND {january} <= {high} AND {december} >= {low} AND NOT {whole_year})')
    return inside, left_out
