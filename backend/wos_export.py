"""Read Web of Science "Full Record" exports (.xls) into clean records.

Pure: no database, no command line, no network. Used by tools/enrich_from_wos.py
and by the Web of Science import page (wos_service/upload.py).

Only what the platform needs is kept. Abstracts, emails, funding text and
references are never read out of the file.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property, lru_cache
from typing import NamedTuple, Optional

from doi_pipeline.normalize import normalize_doi, normalize_title

REQUIRED_COLUMNS = (
    'UT (Unique WOS ID)', 'Article Title', 'DOI', 'Publication Date', 'Publication Year', 'Early Access Date',
    'Document Type', 'Web of Science Index', 'Author Full Names', 'Researcher Ids', 'ORCIDs',
    'Addresses', 'Date of Export',
)
# Also needed to add a new paper: the import page asks for these too.
NEW_PAPER_COLUMNS = ('Source Title', 'ISSN', 'eISSN', 'Volume', 'Issue', 'Book Editors', 'Book Author Full Names')
RECORD_URL = 'https://www.webofscience.com/wos/woscc/full-record/'

# Codes as WoS prints them in "Web of Science Index" -> the usual short name.
_INDEX_CODES = {'SCI-EXPANDED': 'SCIE', 'A&HCI': 'AHCI'}
# Names shown on the badge. The other codes (IC, CCR-EXPANDED) are stored only.
_BADGE_NAMES = (('SCIE', 'SCIE'), ('SSCI', 'SSCI'), ('AHCI', 'AHCI'), ('ESCI', 'ESCI'),
                ('CPCI-S', 'CPCI'), ('CPCI-SSH', 'CPCI'), ('BKCI-S', 'BKCI'), ('BKCI-SSH', 'BKCI'))
_MONTHS = {m: i for i, m in enumerate(
    ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'), 1)}
_MONTH = '(' + '|'.join(_MONTHS) + ')'
# In a longer author list names are not compared loosely: comparing every name with every
# other takes too long there, and a loose match among so many names proves little.
MANY_AUTHORS = 200
_RESEARCHER_ID = r'[A-Z]{1,3}-[0-9]{4}-[0-9]{4}'
_RESEARCHER_ID_LINK = re.compile(
    r'(?:https?://)?(?:www\.)?(?:webofscience\.com/wos/author/(?:record|rid)|researcherid\.com/rid|publons\.com/researcher)'
    rf'/({_RESEARCHER_ID})/?(?:[?#].*)?', re.IGNORECASE)


class WosExportError(ValueError):
    """The file is not a readable Web of Science Full Record export."""


@dataclass(frozen=True)
class PublicationDate:
    """`value` holds 1 for every part the source does not give. `last_month` is
    the end of a month range, else the month itself; None for a year."""
    value: date
    precision: str                      # 'year' | 'month' | 'day'
    last_month: Optional[int] = None


class PrintedAuthor(NamedTuple):
    name: str
    orcids: tuple
    addresses: tuple
    researcher_ids: tuple


@dataclass(frozen=True)
class WosRecord:
    wos_id: str
    title: str
    doi: Optional[str]                  # normalized
    year: int
    published: PublicationDate
    published_text: str
    early_access: str
    document_type: str
    indexes: tuple
    author_names: str                   # the four author columns as printed
    researcher_ids: str
    orcids: str
    addresses: str
    export_date: Optional[date]
    source: str = ''                    # NEW_PAPER_COLUMNS, '' when the file does not have them
    issn: str = ''
    eissn: str = ''
    volume: str = ''
    issue: str = ''
    book_editors: str = ''
    book_authors: str = ''

    @cached_property
    def authors(self):
        """(PrintedAuthor, ...). Worked out on first use: comparing names is slow,
        and most records of a university export are never matched to a paper."""
        return parse_authors(self.author_names, self.researcher_ids, self.orcids, self.addresses)


def parse_publication_date(text, year):
    """"Publication Date" + "Publication Year". Anything that does not name one
    month (or an ordered range of months) in that year is precision 'year'."""
    text = re.sub(r'\s+', ' ', str(text or '')).strip().upper()
    whole_year = PublicationDate(date(year, 1, 1), 'year')
    with_year = re.match(r'(\d{4}) (.+)$', text)
    if with_year:
        if int(with_year.group(1)) != year:
            return whole_year
        text = with_year.group(2)
    months = re.fullmatch(f'{_MONTH}-{_MONTH}', text)
    if months:
        first, last = (_MONTHS[m] for m in months.groups())
        # DEC-JAN crosses a year boundary, so neither month is certain.
        return PublicationDate(date(year, first, 1), 'month', last) if first <= last else whole_year
    single = re.fullmatch(f'{_MONTH}(?: ([0-9]{{1,2}}))?', text)
    if not single:
        return whole_year
    month = _MONTHS[single.group(1)]
    if single.group(2):
        try:
            return PublicationDate(date(year, month, int(single.group(2))), 'day', month)
        except ValueError:
            pass                        # "FEB 30": the month is still what WoS says
    return PublicationDate(date(year, month, 1), 'month', month)


def index_codes(text):
    """'Science Citation Index Expanded (SCI-EXPANDED); ...' -> ('SCIE', ...)."""
    codes = re.findall(r'\(([^()]+)\)\s*(?:;|$)', str(text or ''))
    return tuple(dict.fromkeys(_INDEX_CODES.get(c.strip(), c.strip()) for c in codes))


def badge_names(codes):
    """The index names to show for stored codes, in a fixed order."""
    return list(dict.fromkeys(name for code, name in _BADGE_NAMES if code in (codes or ())))


def record_url(wos_id):
    return RECORD_URL + wos_id


def normalize_researcher_id(text):
    """'f-6616-2012' or its full profile link -> 'F-6616-2012'; None when the text
    is anything else."""
    text = str(text or '').strip()
    link = _RESEARCHER_ID_LINK.fullmatch(text)
    value = (link.group(1) if link else text).upper()
    return value if re.fullmatch(_RESEARCHER_ID, value) else None


@lru_cache(maxsize=50_000)
def _comparable(name):
    from author_affiliation import _name_key    # loads the network helpers: only when names are compared
    return _name_key(name)


def same_name(a, b):
    """Could two printed names be one person's name?"""
    from author_affiliation import near_miss
    return near_miss(_comparable(a), _comparable(b))


def _without_md(name):
    return re.sub('md', '', name, flags=re.IGNORECASE)


def find_author(id_name, names):
    """The printed name an identifier belongs to, or None unless exactly one author
    is possible. WoS prints the name beside an identifier in another form: other
    capitals, no middle name, or without the letters "md" ("Alghai" for
    "Alghamdi"). The "md" rule is only for printed names that have those letters.
    Above MANY_AUTHORS only the same name counts, in any capitals."""
    if len(names) > MANY_AUTHORS:
        lower = id_name.lower()
        possible = {n for n in names if n == id_name} or {n for n in names if n.lower() == lower}
        return possible.pop() if len(possible) == 1 else None
    lost_md = [] if 'md' in id_name.lower() else [
        n for n in names if 'md' in n.lower() and same_name(id_name, _without_md(n))]
    possible = ([n for n in names if n == id_name] or [n for n in names if n.lower() == id_name.lower()]
                or [n for n in names if same_name(id_name, n)])
    possible = set(possible + lost_md)
    return possible.pop() if len(possible) == 1 else None


def _identifiers(text, names):
    """{printed name: [identifier, ...]} from "Name/ID; Name/ID"."""
    found = {}
    for part in text.split(';'):
        id_name, _, value = part.strip().rpartition('/')
        name = find_author(id_name.strip(), names) if id_name.strip() and value.strip() else None
        if name and value.strip() not in found.setdefault(name, []):
            found[name].append(value.strip())
    return found


def parse_authors(full_names, researcher_ids, orcids, addresses):
    """(PrintedAuthor, ...) in the printed order. An address without a [names] prefix
    is used only when there is one author. One author can have several ResearcherIDs.
    A value that is cut off ("(data truncated to fit)") is ignored."""
    names = [n.strip() for n in full_names.split(';') if n.strip()]
    own = {n: [] for n in names}
    blocks = re.findall(r'\[([^\]]*)\]\s*([^\[]*)', addresses)
    for block, address in blocks:
        address = address.strip().rstrip(';').strip()
        for name in filter(None, (n.strip() for n in block.split(';'))):
            if address and address not in own.setdefault(name, []):
                own[name].append(address)
    if not blocks and addresses.strip() and len(names) == 1:
        own[names[0]] = [addresses.strip()]
    rids, orcid_ids = _identifiers(researcher_ids, list(own)), _identifiers(orcids, list(own))
    return tuple(PrintedAuthor(
        name, tuple(orcid_ids.get(name, ())), tuple(found),
        tuple(filter(None, map(normalize_researcher_id, rids.get(name, ()))))) for name, found in own.items())


def _parse_export_date(text):
    try:
        return datetime.strptime(text[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


def parse_row(row):
    """One export row as {column: text} -> WosRecord, or raises ValueError."""
    wos_id, title = row['UT (Unique WOS ID)'], row['Article Title']
    if not re.fullmatch(r'WOS:\w+', wos_id):
        raise ValueError(f'not a Web of Science record number: {wos_id!r}')
    if not re.fullmatch(r'(19|20)\d\d', row['Publication Year']):
        raise ValueError(f'{wos_id}: bad Publication Year {row["Publication Year"]!r}')
    year = int(row['Publication Year'])
    return WosRecord(
        wos_id=wos_id, title=title, doi=normalize_doi(row['DOI']), year=year,
        published=parse_publication_date(row['Publication Date'], year), published_text=row['Publication Date'],
        early_access=row['Early Access Date'], document_type=row['Document Type'],
        indexes=index_codes(row['Web of Science Index']),
        author_names=row['Author Full Names'], researcher_ids=row['Researcher Ids'], orcids=row['ORCIDs'],
        addresses=row['Addresses'],
        export_date=_parse_export_date(row['Date of Export']),
        **{field: row.get(column, '') for field, column in zip(
            ('source', 'issn', 'eissn', 'volume', 'issue', 'book_editors', 'book_authors'), NEW_PAPER_COLUMNS)})


def _text(value):
    # .xls stores every number as a float: 2025.0
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value).strip()


def newest_records(records):
    """Each record once: the newest export wins."""
    by_id = {}
    for r in records:
        old = by_id.get(r.wos_id)
        if old is None or (r.export_date or date.min) > (old.export_date or date.min):
            by_id[r.wos_id] = r
    return list(by_id.values())


def read_export(source, required=REQUIRED_COLUMNS):
    """(records, problems) from a path or from the bytes of an uploaded file.
    `problems` are messages about single rows that could not be read."""
    import xlrd  # only needed to open the old binary format
    try:
        book = (xlrd.open_workbook(file_contents=source) if isinstance(source, bytes)
                else xlrd.open_workbook(source))
        sheet = book.sheet_by_index(0)
    except OSError:
        raise                           # the path, not the content
    except Exception as e:              # a damaged file fails anywhere inside xlrd: struct.error, IndexError, ...
        raise WosExportError(f'not a readable .xls file: {e}') from e
    header = [_text(v) for v in sheet.row_values(0)] if sheet.nrows else []
    missing = [c for c in required if c not in header]
    if missing:
        raise WosExportError('not a Full Record export, missing columns: ' + ', '.join(missing))
    columns = {name: header.index(name) for name in REQUIRED_COLUMNS + NEW_PAPER_COLUMNS if name in header}
    records, problems = [], []
    for r in range(1, sheet.nrows):
        try:
            records.append(parse_row({name: _text(sheet.cell_value(r, c)) for name, c in columns.items()}))
        except ValueError as e:
            problems.append(f'row {r + 1}: {e}')
    return records, problems


# ---------------------------------------------------------------------------
# Matching to platform papers
# ---------------------------------------------------------------------------

def title_key(title):
    """normalize_title() without markup, hyphens or apostrophes; '' for a title
    with no Latin text, which therefore never matches anything."""
    text = re.sub(r'</?[a-zA-Z][^>]*>', '', unicodedata.normalize('NFKC', title or ''))
    return ' '.join(normalize_title(text).replace('-', ' ').replace("'", '').split())


@dataclass(frozen=True)
class Match:
    status: str             # 'matched' | 'ambiguous' | 'doi_conflict' | 'unmatched'
    record: WosRecord
    paper_ids: tuple = ()
    matched_by: str = ''    # 'doi' | 'wos_id' | 'title'
    reason: str = ''


def match_records(records, papers):
    """One Match per record. `papers`: dicts with PaperID, Title, DOI, PubYear and,
    when known, the WosID stored for the paper.

    A record matches by normalized DOI, else by its WoS record number, else by
    normalized title with the year within 1. Nothing is guessed: two candidate papers, two records for one paper,
    or an equal title whose two DOIs differ are reported instead of matched."""
    by_doi, by_wos_id, by_title = {}, {}, {}
    for p in papers:
        doi, key = normalize_doi(p['DOI']), title_key(p['Title'])
        if doi:
            by_doi.setdefault(doi, []).append(p)
        if key:
            by_title.setdefault(key, []).append(p)
        if p.get('WosID'):
            by_wos_id.setdefault(p['WosID'], []).append(p)

    found = []
    for record in records:
        hits, how = by_doi.get(record.doi, []) if record.doi else [], 'doi'
        if not hits:
            hits, how = by_wos_id.get(record.wos_id, []), 'wos_id'
        if not hits:
            how = 'title'
            hits = [p for p in by_title.get(title_key(record.title), [])
                    if p['PubYear'] and abs(p['PubYear'] - record.year) <= 1]
        ids = tuple(sorted(p['PaperID'] for p in hits))
        if not hits:
            found.append(Match('unmatched', record))
        elif len(hits) > 1:
            found.append(Match('ambiguous', record, ids, how, 'several papers match this record'))
        elif how == 'title' and record.doi and normalize_doi(hits[0]['DOI']):
            found.append(Match('doi_conflict', record, ids, how,
                               f'same title, but the paper has DOI {hits[0]["DOI"]} and WoS has {record.doi}'))
        else:
            found.append(Match('matched', record, ids, how))

    # Several records for one paper: the DOI decides, then the record number,
    # otherwise nobody wins.
    claims = Counter((m.paper_ids[0], m.matched_by) for m in found if m.status == 'matched')
    result = []
    for m in found:
        if m.status == 'matched':
            pid = m.paper_ids[0]
            if claims[(pid, m.matched_by)] > 1:
                m = Match('ambiguous', m.record, m.paper_ids, m.matched_by, 'several records match this paper')
            elif m.matched_by != 'doi' and claims[(pid, 'doi')]:
                m = Match('ambiguous', m.record, m.paper_ids, m.matched_by,
                          'another record matches this paper by DOI')
            elif m.matched_by == 'title' and claims[(pid, 'wos_id')]:
                m = Match('ambiguous', m.record, m.paper_ids, m.matched_by,
                          'the paper already has another record number')
        result.append(m)
    return result
