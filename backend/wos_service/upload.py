"""The Web of Science import page: uploaded files -> preview -> import.

classify() puts every record in exactly one group and writes nothing:

  stored   already in Litrix: what the import would add to it
  ready    new, and a member is proven: the saved ResearcherID or a printed ORCID is
           beside a name that fits, and that author's own printed address is Al-Baha
           and not only another college there
  review   new, but a person must decide. `blocked` ones cannot be imported at all
  skipped  not imported, with the reason

Nothing is kept between the preview and the import. The browser sends the files
again with the hash of each selected record; run_import() classifies everything once
more inside its transaction and stops when a hash is different. So a hash proves
nothing by itself, and a changed one can only stop the import.

The rules are not here: matching and dates are in stored_papers.py, duplicates and
inserts in new_papers.py, members in match_members() and author_linking.decide(),
books in book_part_exclusion.py, preprints and titles in their two filters.
No network: a book is judged by the editors and authors in the export.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache

import author_linking
import book_part_exclusion
from author_affiliation import ensure_albaha_detector, fetch_department_patterns, main_orcid
from author_evidence import assess
from department_attribution import matcher
from non_paper_filter import classify_non_paper_title
from preprint_filter import preprint_doi_needs_review, should_auto_exclude_preprint
from wos_export import (
    MANY_AUTHORS, NEW_PAPER_COLUMNS, REQUIRED_COLUMNS, WosExportError, badge_names, find_author, newest_records,
    read_export, record_url,
)
from wos_service import address_unit, new_papers, stored_papers

STORED, READY, REVIEW, SKIPPED = GROUPS = ('stored', 'ready', 'review', 'skipped')
SCRIPT = 'admin/wos-import'
CRITERIA = 'wos_import'

MAX_FILES, MAX_FILE_BYTES, MAX_RECORDS = 5, 15 * 1024 * 1024, 1000
_XLS_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'

# Notices about a paper. Their title can be the title of the paper itself, so they
# are never matched to a stored one.
NOTICES = frozenset({'correction', 'correction, addition', 'retraction', 'expression of concern'})
RETRACTED = frozenset({'retracted publication', 'withdrawn publication'})
NOT_PAPERS = NOTICES | RETRACTED | {
    'meeting abstract', 'meeting summary', 'book review', 'news item', 'biographical-item', 'item about an individual',
    'reprint', 'bibliography', 'software review', 'hardware review', 'database review', 'chronology'}

MATCHED_BY = {'researcher_id': 'ResearcherID', 'orcid': 'ORCID', 'name': 'Name only', 'linked': 'Already linked'}
SHOWN_AUTHORS = 10


class UploadError(ValueError):
    """The files cannot be used. The message is for the user."""


class ImportBusy(Exception):
    """Another import of this tenant is running."""


class PreviewChanged(Exception):
    """What the import would do is not what the preview showed."""

    def __init__(self, titles=()):
        super().__init__('the data changed since the preview')
        self.titles = list(titles)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def read_files(files):
    """(records, file entries, unreadable rows) from [(name, bytes)]."""
    if not files:
        raise UploadError('Choose at least one file.')
    if len(files) > MAX_FILES:
        raise UploadError(f'Upload at most {MAX_FILES} files at once.')
    records, entries, problems = [], [], []
    for name, content in files:
        name = name[:200]
        if not name.lower().endswith('.xls'):
            raise UploadError(f'{name}: this is not an .xls file. In Web of Science choose Export, then Excel.')
        if len(content) > MAX_FILE_BYTES:
            raise UploadError(f'{name}: the file is larger than {MAX_FILE_BYTES // 1024 // 1024} MB.')
        if not content.startswith(_XLS_MAGIC):
            raise UploadError(f'{name}: this is not an Excel .xls file, even though its name ends with .xls.')
        try:
            found, bad = read_export(content, required=REQUIRED_COLUMNS + NEW_PAPER_COLUMNS)
        except WosExportError as e:
            if 'missing columns' in str(e):
                missing = str(e).split('missing columns: ')[1]
                raise UploadError(f'{name}: this is not a Full Record export. Missing columns: {missing}. In Web of '
                                  'Science choose Record Content: Full Record.') from e
            raise UploadError(f'{name}: the file is damaged and cannot be read. Export it again.') from e
        if not found:
            raise UploadError(f'{name}: the file has no Web of Science records.')
        records += found
        problems += [f'{name}: {p}' for p in bad]
        entries.append({'file': name, 'sha256': hashlib.sha256(content).hexdigest(), 'records': len(found)})
    records = newest_records(records)
    if len(records) > MAX_RECORDS:
        raise UploadError(f'The files have {len(records):,} records. Upload at most {MAX_RECORDS:,} at once.')
    return records, entries, problems


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------

@lru_cache(maxsize=20_000)
def _is_albaha(address):
    return bool(matcher.split_into_albaha_segments([address]))


def _has_albaha(author):
    return any(map(_is_albaha, author.addresses))


def _another_college(author):
    """Each printed Al-Baha address of this author clearly names another college."""
    return address_unit.all_other([a for a in author.addresses if _is_albaha(a)])


def _split_names(text):
    return [n.strip() for n in text.split(';') if n.strip()]


def _crossref_names(names):
    pairs = (n.partition(',') for n in names)
    return [{'given': given.strip(), 'family': family.strip()} for family, _, given in pairs]


def _works_from_export(record):
    """What the export says about the work and the book it is in, in the form
    book_part_exclusion.py reads from Crossref."""
    parts = new_papers.type_parts(record.document_type)
    editors, book_authors = _split_names(record.book_editors), _split_names(record.book_authors)
    kind = ('book-chapter' if 'book chapter' in parts else 'book' if parts[:1] == ['book']
            else 'proceedings-article' if 'proceedings paper' in parts else 'journal-article')
    own = {'type': kind, 'author': _crossref_names(_split_names(record.author_names))}
    if kind == 'book':
        own['editor'] = _crossref_names(editors)
    book = {'type': 'book', 'author': _crossref_names(book_authors), 'editor': _crossref_names(editors)}
    return lambda doi: own if doi == record.doi else book if editors or book_authors else None


class _Members:
    """The members of the tenant and how they are found among the printed authors.

    Web of Science mixes the ResearcherIDs of namesakes, so an identifier proves a member
    only beside an own Al-Baha address that is not another college (address_unit.py). A
    member who is found by the name alone is not suggested at another college at all."""

    def __init__(self, conn, tenant_id, users):
        self.users, self.everyone = users, list(users.values())
        self.patterns = fetch_department_patterns(conn, tenant_id)
        with conn.cursor() as cur:
            cur.execute('SELECT "UserID", "Litrix_ID" FROM "Users" WHERE "TenantID" = %s', (tenant_id,))
            self.litrix_ids = dict(cur.fetchall())

    def find(self, record):
        """(proven, unsure, elsewhere): {UserID: (author, basis)}, {UserID: (author, reason)}
        and {UserID: author} for namesakes of members at another college."""
        found, issues = stored_papers.match_members(record, self.everyone, set())
        proven, unsure, elsewhere = {}, {}, {}
        for uid, (author, basis) in found.items():
            user = self.users[uid]
            orcids = {matcher._normalize_orcid(o) for o in author.orcids} - {''}
            if len(orcids) > 1:
                unsure[uid] = author, 'printed_orcid_conflict'
            elif orcids and main_orcid(user) and not orcids & user['orcids']:
                unsure[uid] = author, 'printed_orcid_differs'
            elif self._other_researcher_id(user, author):
                unsure[uid] = author, 'researcher_id_differs'
            elif stored_papers.middle_initial_conflict(author.name, user):      # None: one side has no middle name
                unsure[uid] = author, author_linking.MIDDLE_INITIAL
            elif not _has_albaha(author):
                unsure[uid] = author, 'identifier_not_albaha'
            elif _another_college(author):
                unsure[uid] = author, 'identifier_other_college'
            else:
                proven[uid] = author, basis
        by_name = {a.name: a for a in record.authors}
        for issue in issues:
            if issue['Issue'] == 'link_candidate':
                continue                # the normal case here: the paper is new
            reason = ('identifier_conflict' if issue['Issue'] == 'identifier_conflict'
                      else 'researcher_id_other_name' if 'researcher_id' in issue['MatchedBy']
                      else 'printed_orcid_other_name')
            unsure[issue['UserID']] = by_name[issue['PrintedName'].split('; ')[0]], reason

        # Only the name: worth a question when the author's own address is Al-Baha or
        # not printed, see author_linking.decide(). An author who is proven to be one
        # member is not suggested to another. Web of Science cuts off a long address cell,
        # so in a long author list a missing address says nothing.
        taken = {author.name for author, _ in proven.values()}
        possible = [a for a in record.authors if a.name not in taken
                    and (_has_albaha(a) or not a.addresses and len(record.authors) <= MANY_AUTHORS)]
        for user in self.everyone:
            uid = user['UserID']
            same = [] if uid in proven or uid in unsure else [a for a in possible if stored_papers._has_name_of(a, user)]
            here = [a for a in same if not _another_college(a)]
            if same and not here:
                elsewhere[uid] = same[0]
            if not here:
                continue
            decision = author_linking.decide(None, user, assess([_evidence_author(a) for a in here], user, self.patterns))
            if decision.action == author_linking.REVIEW:
                author = by_name[decision.author['name']]
                unsure[uid] = author, ('researcher_id_differs' if self._other_researcher_id(user, author)
                                       else decision.reason)
        return proven, unsure, elsewhere

    @staticmethod
    def _other_researcher_id(user, author):
        own = user.get('WosResearcherID')
        return bool(own and author.researcher_ids and own not in author.researcher_ids)

    def line(self, uid, author, basis=None, reason=None):
        user = self.users.get(uid) or {'display': f'User {uid}'}
        return {
            'userId': uid, 'name': user['display'], 'litrixId': self.litrix_ids.get(uid),
            'matchedBy': MATCHED_BY.get(basis, 'Not proven'), 'printedName': author.name if author else None,
            'addresses': list(author.addresses)[:5] if author else [],
            'reason': author_linking.REASONS[reason] if reason else None}


def _evidence_author(author):
    """A printed author as author_evidence.py reads it. The ORCIDs of an export count
    as printed ones; a ResearcherID has no place there."""
    return {'name': author.name, 'printed_orcids': {matcher._normalize_orcid(o) for o in author.orcids} - {''},
            'printed_orcid_known': True, 'profile_orcid': '', 'openalex_id': '',
            'affiliations': list(author.addresses), 'position': None, 'source': 'wos'}


class Preview:
    """Every record classified. `items` go to the page; `new` and `plan` are what
    run_import() needs to carry them out."""

    def __init__(self, conn, tenant_id, records, lock=False):
        ensure_albaha_detector()        # without it every address reads as "not Al-Baha"
        self.conn, self.tenant_id = conn, tenant_id
        self.items, self.new = [], {}
        papers = [r for r in records if not NOTICES & set(new_papers.type_parts(r.document_type))]
        state = stored_papers.load_state(conn, tenant_id, papers, lock=lock)
        self.stored = {p['PaperID']: p for p in state['papers']}
        self.plan = stored_papers.plan(**state, crossref={})
        self.members = _Members(conn, tenant_id, state['users'])
        self.linked = state['linked']
        self.records_to_write, self.dates_to_write = dict(self.plan['records']), dict(self.plan['dates'])
        matches = {m.record.wos_id: m for m in state['matches'] + state['excluded']}
        excluded = {m.record.wos_id for m in state['excluded']}
        with conn.cursor() as cur:
            self.cur = cur
            self.journals = new_papers.JournalIndex(cur)
            self.index = new_papers.PaperIndex(cur, tenant_id)
            for record in records:
                m = matches.get(record.wos_id)
                if m is None:
                    item = self._skipped('not_paper', f'Not a paper: {record.document_type}.')
                elif record.wos_id in excluded:
                    item = self._excluded(m)
                elif m.status == 'matched':
                    item = self._stored(m, state['stored'].get(m.paper_ids[0]))
                elif m.status == 'unmatched':
                    item = self._new(record)
                else:
                    item = self._unclear_match(m)
                self.items.append(self._finish(record, item))

    # -- one record -----------------------------------------------------------

    def _finish(self, record, item):
        names = _split_names(record.author_names)
        item = {
            'id': record.wos_id, 'url': record_url(record.wos_id), 'title': record.title,
            'authors': names[:SHOWN_AUTHORS], 'authorCount': len(names), 'journal': record.source,
            'year': record.year, 'published': stored_papers.date_text(record.published),
            'documentType': record.document_type, 'doi': record.doi,
            'indexes': badge_names(record.indexes),
            'paper': None, 'members': [], 'albahaAuthors': [], 'adds': [], 'reasons': [], 'notes': [],
            'selectable': False, **item}
        if 'early access' in new_papers.type_parts(record.document_type) and item['group'] != SKIPPED:
            item['notes'] = item['notes'] + [
                'Early access, no issue yet: the year is the online year in Web of Science.']
        paper_id = item['paper'] and item['paper']['paperId']
        writes = (self.records_to_write.get(paper_id), self.dates_to_write.get(paper_id)) if item['group'] == STORED else ''
        item['hash'] = hashlib.sha256(json.dumps([item, repr(writes)], sort_keys=True).encode()).hexdigest()[:32]
        return item

    def _paper(self, paper_id):
        p = self.stored.get(paper_id)
        return p and {'paperId': paper_id, 'title': p['Title'], 'year': p['PubYear'],
                      'official': p['AffiliationVerified'] is True and not p['ExcludedReason'],
                      'excludedReason': p['ExcludedReason']}

    @staticmethod
    def _skipped(code, text, **extra):
        return {'group': SKIPPED, 'reasons': [{'code': code, 'text': text}], **extra}

    def _excluded(self, match):
        paper = self._paper(match.paper_ids[0])
        return self._skipped('excluded', f'Already stored as PaperID {paper["paperId"]} and excluded from the numbers '
                             f'({paper["excludedReason"].replace("_", " ")}). Nothing changes.', paper=paper)

    def _unclear_match(self, match):
        ids = ', '.join(map(str, match.paper_ids))
        return {'group': REVIEW, 'paper': self._paper(match.paper_ids[0]), 'reasons': [{
            'code': match.status, 'text': f'Cannot be imported: {match.reason}. PaperID {ids}.'}]}

    def _stored(self, match, have):
        pid, record = match.paper_ids[0], match.record
        paper, adds, notes = self._paper(pid), [], []
        report = next(r for r in self._reports(pid))
        row, date = self.records_to_write.get(pid), self.dates_to_write.get(pid)
        if have and have[0] == record.wos_id and have[4] and record.export_date and have[4] > record.export_date:
            row = date = None
            notes.append('Litrix already has a newer export of this record.')
        if row:
            known = {m['user_id'] for m in have[3]} if have else set()
            if not have:
                adds.append({'label': 'WoS record', 'value': record.wos_id})
            if not have or list(have[1]) != row[1]:
                adds.append({'label': 'Indexes', 'value': ', '.join(badge_names(row[1]) or row[1]) or 'none'})
            adds += [{'label': f'Printed address of {self._name(m["user_id"])}', 'value': ' | '.join(m['addresses'])}
                     for m in row[3] if m['user_id'] not in known]
            if have and have[2] != row[2]:
                adds.append({'label': 'Document type',
                             'value': f'{row[2] or "none"} (stored: {have[2] or "none"})'})
            # A newer export date alone is nothing to add.
        if date:
            adds.append({'label': 'Publication date', 'value': stored_papers.date_text(date[0])})
        if report['Action'].startswith('record_conflict'):
            notes.append(f'Nothing is added: {report["Reason"].split(";")[0]}.')
        elif paper['year'] is None:
            notes.append('The stored paper has no year. It is not changed here.')
        elif paper['year'] != record.year:
            notes.append(f'The stored year is {paper["year"]}, Web of Science says {record.year}. The year is not changed '
                         'here, and no date is added.')
        if RETRACTED & set(new_papers.type_parts(record.document_type)):
            notes.append('Web of Science marks this paper as retracted. Please check it in Litrix.')
        if not paper['official']:
            notes.append('The stored paper is not official.')
        on_paper = self.linked.get(pid, {})
        found, _ = stored_papers.match_members(record, self.members.everyone, on_paper)
        members = [self.members.line(uid, found[uid][0] if uid in found else None, 'linked') for uid in sorted(on_paper)]
        for uid in sorted(found.keys() - on_paper.keys()):
            done = author_linking.settled(author_linking.paper_state(self.cur, pid), uid)
            why = (author_linking.REASONS[done.reason] if done else 'Links of stored papers are not changed here')
            notes.append(f'{self._name(uid)} is on this paper ({MATCHED_BY[found[uid][1]]}) but is not linked. {why}.')
        return {'group': STORED, 'paper': paper, 'members': members, 'adds': adds, 'notes': notes,
                'selectable': bool(adds)}

    def _reports(self, paper_id):
        if not hasattr(self, '_by_paper'):
            self._by_paper = {}
            for r in self.plan['report']:
                self._by_paper.setdefault(r['PaperID'], []).append(r)
        return self._by_paper[paper_id]

    def _name(self, uid):
        return self.members.users[uid]['display'] if uid in self.members.users else f'User {uid}'

    def _new(self, record):
        parts = new_papers.type_parts(record.document_type)
        if NOT_PAPERS & set(parts):
            return self._skipped('not_paper', f'Not a paper: {record.document_type}.')
        if not record.title or classify_non_paper_title(record.title, self.journals.by_name):
            return self._skipped('not_paper', 'Not a paper: the title is not the title of a paper.')
        if record.doi and len(record.doi) > 100:
            return self._skipped('bad_doi', 'The DOI is too long to be a real DOI.')
        hit = self.index.find(record.title, record.doi)
        if hit and self.index.tenants[hit[0]] != self.tenant_id:
            return self._skipped('not_available', 'This paper cannot be added: its DOI or title is already in use.')
        albaha = [a for a in record.authors if _has_albaha(a)]
        if not albaha:
            return self._skipped('no_albaha_address', 'No author has a printed Al-Baha University address.')
        shown = [{'name': a.name, 'addresses': [x for x in a.addresses if _is_albaha(x)]} for a in albaha[:3]]
        proven, unsure, elsewhere = self.members.find(record)
        if not proven and not unsure and elsewhere:
            return self._skipped(
                'other_college', "The name is like a member's, but the printed address is another college.",
                members=[self.members.line(uid, author, 'name') for uid, author in sorted(elsewhere.items())],
                albahaAuthors=shown)
        if not proven and not unsure:
            return self._skipped('no_member', 'No college member was found among the authors.', albahaAuthors=shown)
        if should_auto_exclude_preprint(record.doi, record.source):
            return self._skipped('preprint', 'A preprint, not a published paper.', albahaAuthors=shown)

        members = [self.members.line(uid, *proven[uid]) for uid in sorted(proven)]
        members += [self.members.line(uid, author, reason=reason) for uid, (author, reason) in sorted(unsure.items())]
        about_paper = []                # keys of author_linking.PAPER_REASONS
        work = _works_from_export(record)
        verdicts = [book_part_exclusion.judge_new_paper(self.cur, record.doi, uid, self.tenant_id, work=work)
                    for uid in sorted(proven) or sorted(unsure)]
        if all(v.excluded for v in verdicts):
            text = {book_part_exclusion.PART_OF_COUNTED_BOOK: 'Part of a book that is already counted.',
                    book_part_exclusion.EDITOR_NOT_AUTHOR: 'The member only edited this book.'}
            return self._skipped(verdicts[0].excluded, text[verdicts[0].excluded], members=members, albahaAuthors=shown)
        if any(v.excluded or v.review for v in verdicts):
            about_paper.append(next((v.review for v in verdicts if v.review), author_linking.BOOK_ROLE_UNCLEAR))
        if hit:
            about_paper.append('similar_title')
        if preprint_doi_needs_review(record.doi, record.source):
            about_paper.append('repository_doi')
        if parts[:1] and parts[0] not in new_papers.DOCUMENT_TYPES and parts[0] != 'data paper':
            about_paper.append('document_type')

        reasons = [{'code': r, 'text': author_linking.REASONS[r] + '.'} for r in about_paper]
        paper = self._paper(hit[0]) if hit else None
        blocked = None
        if hit and hit[1] != 'similar title':
            blocked = f'Cannot be imported: PaperID {hit[0]} has exactly the same title.'
        twin = next((n for n in self.new.values() if new_papers.same_paper(
            (record.title, record.doi), (n['paper']['title'], n['paper']['doi']))), None)
        if twin:
            blocked = f'Cannot be imported: the same paper as {twin["record"].wos_id} in this upload.'
        if not proven and not about_paper:
            reasons.append({'code': 'member_not_proven', 'text': 'No member is proven to be an author.'})
        ready = bool(proven) and not about_paper and not blocked
        if blocked:
            reasons.insert(0, {'code': 'blocked', 'text': blocked})

        row = self._row(record, albaha)
        journal_id, how = self.journals.match(row)
        notes = [] if journal_id else ['The journal is not in the Litrix journal list. The paper is stored with the '
                                       'journal name only, without a quartile.']
        if 'publication with expression of concern' in parts:
            notes.append('Web of Science lists an expression of concern about this paper.')
        if ready and unsure:
            notes.append('Members who are not proven are sent to Author Reconciliation, not linked.')
        links = {uid: self._position(record, author) for uid, (author, _) in {**proven, **unsure}.items()}
        if ready and (any(links[uid] is None for uid in proven) or len({links[u] for u in proven}) < len(proven)):
            ready = False
            reasons.append({'code': 'identifier_conflict', 'text': author_linking.REASONS['identifier_conflict'] + '.'})
        if not blocked:
            self.new[record.wos_id] = {
                'record': record, 'row': row, 'journal_id': journal_id, 'proven': proven, 'unsure': unsure,
                'links': links, 'about_paper': about_paper,
                'paper': {'row': row, 'title': record.title, 'doi': record.doi, 'year': record.year,
                          'authors': _split_names(record.author_names), 'links': {}}}
        return {'group': READY if ready else REVIEW, 'paper': paper, 'members': members, 'albahaAuthors': shown,
                'reasons': reasons, 'notes': notes, 'selectable': not blocked}

    @staticmethod
    def _position(record, author):
        """The author's 1-based place in the printed list, or None."""
        names = _split_names(record.author_names)
        name = author.name if author.name in names else find_author(author.name, names)
        return names.index(name) + 1 if name else None

    @staticmethod
    def _row(record, albaha):
        """What is stored about the record, in the columns of tools/import_wos_papers.py."""
        return {
            'PubYear': str(record.year), 'DocumentType': record.document_type, 'Title': record.title,
            'DOI': record.doi or '', 'Source': record.source, 'ISSN': record.issn, 'eISSN': record.eissn,
            'WoSIndex': '; '.join(record.indexes), 'WoSID': record.wos_id, 'AllAuthors': record.author_names,
            'CollegeAuthorsAndAddress': ' | '.join(
                f'{a.name}: {"; ".join(x for x in a.addresses if _is_albaha(x))}' for a in albaha)}

    def counts(self):
        return {group: sum(i['group'] == group for i in self.items) for group in GROUPS}


def lock_import(cur, tenant_id):
    """One import at a time per tenant, until the transaction ends."""
    cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('wos_import'), %s)", (tenant_id,))
    if not cur.fetchone()[0]:
        raise ImportBusy


# ---------------------------------------------------------------------------
# Import (the caller owns the transaction)
# ---------------------------------------------------------------------------

def run_import(conn, tenant_id, records, files, selection, user_id):
    """Carry out the selected records. `selection`: {WoS ID: hash from the preview}.
    Raises before the first write when anything is not as the preview showed it."""
    from analytics import import_provenance
    with conn.cursor() as cur:
        lock_import(cur, tenant_id)
        preview = Preview(conn, tenant_id, records, lock=True)
        items = {i['id']: i for i in preview.items}
        changed = [i for i, seen in selection.items()
                   if i not in items or not items[i]['selectable'] or items[i]['hash'] != seen]
        if changed:
            raise PreviewChanged(items[i]['title'] if i in items else i for i in changed)

        now, done, written = datetime.now(timezone.utc), [], []
        for item in preview.items:      # the order of the file
            if item['id'] not in selection:
                continue
            if item['group'] == STORED:
                pid = item['paper']['paperId']
                written.append((item, pid, 'UPDATED', _first_user(preview.linked.get(pid))))
            else:
                new = preview.new[item['id']]
                pid = _insert(cur, tenant_id, new, item['group'] == READY, now)
                written.append((item, pid, 'CREATED', min(new['proven'] or new['unsure'])))
            done.append({'paperId': pid, 'title': item['title'], 'group': item['group'], 'doi': item['doi']})

        updated = {pid for _, pid, operation, _ in written if operation == 'UPDATED'}
        created = {pid for _, pid, operation, _ in written if operation == 'CREATED'}
        writes = [(preview.plan, updated)]
        if created:                     # the record, date and addresses of the new papers
            state = stored_papers.load_state(conn, tenant_id, [
                preview.new[item['id']]['record'] for item, _, operation, _ in written if operation == 'CREATED'])
            writes.append((stored_papers.plan(**state, crossref={}), created))
        for plan, paper_ids in writes:
            stored_papers.write(cur, tenant_id, {
                'records': [r for r in plan['records'] if r[0] in paper_ids],
                'dates': [d for d in plan['dates'] if d[0] in paper_ids]})
        with_record = {pid for plan, ids in writes for pid, _ in plan['records'] if pid in ids}
        if not created <= with_record:
            raise RuntimeError(f'no Web of Science record for the new papers {sorted(created - with_record)}')

        groups = [item['group'] for item, *_ in written]
        counts = {'added': groups.count(READY), 'review': groups.count(REVIEW), 'updated': groups.count(STORED)}
        run_id = new_papers.create_run(cur, tenant_id, files, script=SCRIPT, user_id=user_id, counts=counts)
        dates = {pid: d for plan, ids in writes for pid, d in plan['dates'] if pid in ids}
        for item, pid, operation, member in written:
            _record(cur, import_provenance, run_id, tenant_id, item, pid, operation, member, preview, dates.get(pid))
        new_papers.close_run(cur, run_id)
    return {'importRunId': run_id, 'counts': counts, 'papers': done}


def _first_user(linked):
    return min(linked) if linked else None


def _insert(cur, tenant_id, new, ready, now):
    paper, links = new['paper'], new['links']
    waiting = {uid: reason for uid, (_, reason) in new['unsure'].items()}
    if ready:
        paper['links'] = {links[uid]: uid for uid in new['proven']}
        pid = new_papers.insert_paper(cur, tenant_id, paper, new['journal_id'], now, imported_by=SCRIPT)
    else:
        waiting.update(dict.fromkeys(new['proven'], None))
        pid = new_papers.insert_paper(cur, tenant_id, paper, new['journal_id'], now, imported_by=SCRIPT,
                                      review={p for p in links.values() if p})
        author_linking.lock_for_link_review(cur, pid, CRITERIA)
    about_paper = None if ready else next(iter(new['about_paper']), None)
    for uid, reason in sorted(waiting.items()):
        author = (new['proven'].get(uid) or new['unsure'].get(uid))[0]
        author_linking.enqueue(cur, pid, uid, about_paper or reason or 'identifier_conflict', {
            'name': author.name, 'affiliations': list(author.addresses)})
    return pid


def _record(cur, import_provenance, run_id, tenant_id, item, pid, operation, member, preview, date):
    fields = {}
    if operation == 'CREATED':
        new = preview.new[item['id']]
        fields = {'Title': item['title'], 'PubYear': item['year'], 'DOI': item['doi'], 'JournalID': new['journal_id']}
    old = preview.stored.get(pid, {}).get('PubDate')
    if date and old is None:
        fields['PubDate'] = date[0].value
    import_provenance.record_outcome_psycopg2(
        cur, run_id, tenant_id, member, pid, item['id'], operation, fields, new_papers.PROVIDER)
    if date and old is not None:
        new_papers.record_replaced_field(cur, run_id, pid, item['id'], 'PubDate', old, date[0].value,
                                         'a more precise date from Web of Science')


def history(cur, tenant_id, limit=20):
    """The latest imports, newest first, those of the command line tool too."""
    cur.execute('''
        SELECT r."ImportRunID", r."StartedAt", r."ConfigurationSnapshot", r."TotalRecords",
               u."ScholarDisplayName", u."FirstName", u."LastName", u."UserID"
        FROM "ImportRun" r LEFT JOIN "Users" u ON u."UserID" = r."InitiatedByUserID"
        WHERE r."TenantID" = %s AND r."Provider" = %s AND r."Status" = 'COMPLETED'
        ORDER BY r."StartedAt" DESC, r."ImportRunID" DESC LIMIT %s
    ''', (tenant_id, new_papers.PROVIDER, limit))
    from analytics.display_name import resolve_display_name_or_placeholder
    rows = []
    for run_id, started, snapshot, total, scholar, first, last, uid in cur.fetchall():
        snapshot = json.loads(snapshot) if isinstance(snapshot, str) else snapshot or {}
        rows.append({
            'importRunId': run_id, 'date': started.isoformat(),
            'user': resolve_display_name_or_placeholder(scholar, first, last, uid) if uid else 'Command line',
            'files': [f.get('file') for f in snapshot.get('inputs') or []],
            'counts': snapshot.get('counts'), 'total': total})
    return rows
