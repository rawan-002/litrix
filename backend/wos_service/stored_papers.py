"""Papers that are already stored: match Web of Science records to them, work out
what would be added, and write it.

Used by tools/enrich_from_wos.py (its docstring has the rules) and by the Web of
Science import page (upload.py). Writes only "PubDate" and its two columns, and
PaperWosRecord. No network: the caller passes the Crossref dates it has, or {}.
Works with a psycopg2 or a Django connection. The caller owns the transaction.
"""
from __future__ import annotations

import json
from functools import lru_cache

from psycopg2.extras import Json

import publication_date as pd
from author_affiliation import _name_key, fetch_linked_authors, fetch_users, near_miss
from author_identity_check import middle_initial_conflict
from department_attribution.matcher import _normalize_orcid
from doi_pipeline.normalize import normalize_doi
from wos_export import match_records


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def fetch_papers(cur, tenant_id, lock=False):
    cur.execute('''
        SELECT "PaperID", "Title", "DOI", "PubYear", "AffiliationVerified", "ExcludedReason",
               "PubDate", "PubDatePrecision", "PubDateSource"
        FROM "ResearchPaper" WHERE "TenantID" = %s ORDER BY "PaperID"
    ''' + ('FOR UPDATE' if lock else ''), (tenant_id,))
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, r)) for r in cur.fetchall()]


def fetch_stored_records(cur, tenant_id):
    cur.execute('SELECT "PaperID", "WosID", "IndexNames", "DocumentType", "MemberAddresses", "ExportDate" '
                'FROM "PaperWosRecord" WHERE "TenantID" = %s', (tenant_id,))
    # A Django cursor returns jsonb as text.
    return {r[0]: (*r[1:4], json.loads(r[4]) if isinstance(r[4], str) else r[4], r[5]) for r in cur.fetchall()}


def fetch_researcher_ids(cur, tenant_id):
    cur.execute('SELECT "UserID", "WosResearcherID" FROM "Users" WHERE "TenantID" = %s AND "WosResearcherID" IS NOT NULL',
                (tenant_id,))
    return dict(cur.fetchall())


def match_all(records, papers):
    """(matches, excluded): records are matched to the active papers first; the
    leftovers are looked up among the excluded ones only to say so in the report."""
    active = [p for p in papers if not p['ExcludedReason']]
    matches = match_records(records, active)
    left = [m.record for m in matches if m.status == 'unmatched']
    hidden = {m.record.wos_id: m for m in match_records(left, [p for p in papers if p['ExcludedReason']])
              if m.status != 'unmatched'}
    return [m for m in matches if m.record.wos_id not in hidden], list(hidden.values())


def lookup_doi(paper, record):
    return normalize_doi(paper['DOI']) or (record.doi if record else None)


# ---------------------------------------------------------------------------
# Decisions (pure)
# ---------------------------------------------------------------------------

def match_members(record, users, linked):
    """({UserID: (PrintedAuthor, basis)}, issues). `users`: every member of the tenant,
    `linked`: the UserIDs already linked to the paper. The rules are in the module
    docstring. Members found by an identifier are returned whether linked or not."""
    authors, by_id = record.authors, {u['UserID']: u for u in users}
    claims, owners, issues = {}, {}, []     # UserID -> {author index: basis}, author index -> {UserID}
    for i, author in enumerate(authors):
        orcids = {_normalize_orcid(o) for o in author.orcids}
        for user in users:
            basis = ('researcher_id' if user.get('WosResearcherID') in author.researcher_ids
                     else 'orcid' if orcids & user['orcids'] else None)
            if basis:
                claims.setdefault(user['UserID'], {})[i] = basis
                owners.setdefault(i, set()).add(user['UserID'])

    def issue(kind, uid, indexes, basis, detail):
        issues.append({'Issue': kind, 'UserID': uid, 'MatchedBy': basis, 'Detail': detail,
                       'PrintedName': '; '.join(authors[i].name for i in indexes)})

    found = {}
    for uid, hits in sorted(claims.items()):
        indexes = sorted(hits)
        basis = ', '.join(sorted({hits[i] for i in indexes}, reverse=True))
        others = sorted(set().union(*(owners[i] for i in indexes)) - {uid})
        if others:
            issue('identifier_conflict', uid, indexes, basis,
                  f'this author also carries an identifier of UserID {", ".join(map(str, others))}')
        elif len(indexes) > 1:
            issue('identifier_conflict', uid, indexes, basis, "the member's identifiers are on several authors")
        elif not _has_name_of(authors[indexes[0]], by_id[uid]):
            issue('identifier_name_mismatch', uid, indexes, basis,
                  "the author carries the member's identifier but has another name")
        else:
            found[uid] = (authors[indexes[0]], hits[indexes[0]])
            if uid not in linked:
                differs = middle_initial_conflict(authors[indexes[0]].name, by_id[uid])
                issue('link_candidate', uid, indexes, basis,
                      'the member is not linked to this paper' + ('; the middle initials differ' if differs else ''))

    for uid in sorted(set(linked) & by_id.keys() - claims.keys()):
        user = by_id[uid]
        hits = [i for i, author in enumerate(authors) if _has_name_of(author, user)]
        if len(hits) != 1:
            continue                        # nobody, or two possible authors
        author, own = authors[hits[0]], user.get('WosResearcherID')
        if hits[0] in owners:
            issue('identifier_conflict', uid, hits, 'name', 'same name, but this author carries an identifier of '
                  f'UserID {", ".join(map(str, sorted(owners[hits[0]])))}')
        elif own and author.researcher_ids:
            issue('different_researcher_id', uid, hits, 'name',
                  f'same name, but Web of Science lists ResearcherID {", ".join(author.researcher_ids)} and the member '
                  f'has {own}. One person can have two ResearcherIDs: please check')
        else:
            found[uid] = (author, 'name')
    return found, issues


def _has_name_of(author, user):
    return any(_names_agree(author.name, tuple(key)) for key in user['name_keys'])


@lru_cache(maxsize=100_000)
def _names_agree(printed_name, member_key):
    return near_miss(list(_printed_key(printed_name)), list(member_key))


@lru_cache(maxsize=50_000)
def _printed_key(printed_name):
    return tuple(_name_key(printed_name))


def merge_addresses(stored, found):
    """(value to store, issues). `found`: the entries of this run. What is stored for a
    member always wins; only members without a stored entry are added."""
    new, issues = {m['user_id']: m for m in found}, []
    for old in stored:
        now = new.pop(old['user_id'], None)
        if now != old:
            issues.append({
                'Issue': 'addresses_kept', 'UserID': old['user_id'], 'PrintedName': old['printed_name'],
                'Detail': 'the stored addresses were kept; this run found ' + (
                    f'{now["printed_name"]}: {" | ".join(now["addresses"])}' if now else 'no address for this member')})
    return list(stored) + [new[uid] for uid in sorted(new)], issues


def decide_date(paper, record, crossref, has_stored_record):
    """(new (PublicationDate, source) or None, review reason or None).
    `crossref`: (print, online), or None when it was not or could not be asked."""
    year = paper['PubYear']
    if year is None:
        return None, 'the paper has no PubYear'
    if has_stored_record and not record:
        # Its WoS record is not in these files, so what WoS says is unknown here. A
        # Crossref date could even settle a year conflict that a person must decide.
        return None, None
    if record and record.year != year:
        return None, f'WoS year {record.year} differs from PubYear {year}'
    chosen = pd.choose_crossref(*crossref, year) if crossref else None
    if record:
        new = pd.refine(record.published, chosen)
    elif chosen:
        new = chosen
    elif crossref and any(crossref):
        years = ' and '.join(str(y) for y in sorted({d.value.year for d in crossref if d}))
        return None, f'Crossref year {years} differs from PubYear {year}'
    else:
        return None, None

    old, old_precision, source = paper['PubDate'], paper['PubDatePrecision'], paper['PubDateSource']
    if source is not None and source not in pd.TOOL_SOURCES:
        return None, None               # entered by a person
    if (old, old_precision, source) == (new[0].value, new[0].precision, new[1]):
        return None, None
    if old is not None and old.year == year:
        needs_crossref = not (record and record.published.precision == 'day')
        rank = ('year', 'month', 'day').index
        if needs_crossref and crossref is None and rank(new[0].precision) <= rank(old_precision):
            return None, None
    return new, None


def date_text(d):
    """2025-12-08, 2025-12 or 2025: only what the source says."""
    return '' if d is None else d.value.isoformat()[:{'year': 4, 'month': 7, 'day': 10}[d.precision]]


# ---------------------------------------------------------------------------
# Plan and write
# ---------------------------------------------------------------------------

def plan(papers, matches, excluded, stored, linked, users, crossref):
    """Everything the run would do, worked out without writing."""
    by_id = {p['PaperID']: p for p in papers}
    owner = {rec[0]: pid for pid, rec in stored.items()}
    report, review, records, dates, member_review = [], [], [], [], []

    def line(action, record, paper=None, **extra):
        paper = paper or {}
        report.append({
            'Action': action, 'PaperID': paper.get('PaperID'), 'PubYear': paper.get('PubYear'),
            'Title': paper.get('Title') or (record.title if record else ''),
            'DOI': paper.get('DOI') or (record.doi if record else ''), 'WosID': record.wos_id if record else '',
            'Indexes': ', '.join(record.indexes) if record else '',
            'WosPublicationDate': record.published_text if record else '',
            'EarlyAccess': record.early_access if record else '', **extra})

    for m in matches:
        if m.status in ('ambiguous', 'doi_conflict'):
            line(m.status, m.record, MatchedBy=m.matched_by,
                 Reason=f'{m.reason}; PaperIDs {", ".join(map(str, m.paper_ids))}')
        elif m.status == 'unmatched':
            line('unmatched', m.record)
    for m in excluded:
        reasons = sorted({by_id[i]['ExcludedReason'] for i in m.paper_ids})
        line('excluded', m.record, by_id[m.paper_ids[0]] if len(m.paper_ids) == 1 else None, MatchedBy=m.matched_by,
             Reason=f'excluded paper ({", ".join(reasons)}): nothing written')

    matched = {m.paper_ids[0]: m for m in matches if m.status == 'matched'}
    for paper in papers:
        pid = paper['PaperID']
        if paper['ExcludedReason']:
            continue
        m = matched.get(pid)
        record = m.record if m else None
        have = stored.get(pid)
        action, members, reason = '', [], ''
        if record:
            if have and have[0] != record.wos_id:
                action, reason = 'record_conflict', f'the paper already has record {have[0]}'
            elif owner.get(record.wos_id, pid) != pid:
                action, reason = 'record_conflict', f'the record already belongs to PaperID {owner[record.wos_id]}'
            else:
                on_paper = linked.get(pid, {})
                found, issues = match_members(record, list(users.values()), on_paper)
                members, kept = merge_addresses(have[3] if have else [], [
                    {'user_id': uid, 'printed_name': author.name, 'addresses': list(author.addresses)}
                    for uid, (author, _) in sorted(found.items()) if uid in on_paper and author.addresses])
                member_review += [{
                    'PaperID': pid, 'Title': paper['Title'], 'WosID': record.wos_id, **i,
                    'Member': users[i['UserID']]['display'] if i['UserID'] in users else ''} for i in issues + kept]
                row = (record.wos_id, list(record.indexes), record.document_type or None, members, record.export_date)
                action = 'record_unchanged' if have == row else 'record_update' if have else 'record_add'
                if have != row:
                    records.append((pid, row))
            if action == 'record_conflict':
                record = None           # not proven to be this paper's record: no date from it either

        doi = lookup_doi(paper, record)
        asked = crossref.get(doi) if doi and paper['AffiliationVerified'] is not False else ()
        cross = asked if asked != () else (None, None)
        new, review_reason = decide_date(paper, record, cross, have is not None)
        if review_reason:
            printed, online = cross or (None, None)
            review.append({
                'PaperID': pid, 'Title': paper['Title'], 'DOI': paper['DOI'], 'PubYear': paper['PubYear'],
                'Reason': review_reason, 'WosYear': record.year if record else '',
                'WosPublicationDate': record.published_text if record else '',
                'WosEarlyAccess': record.early_access if record else '',
                'CrossrefPrint': date_text(printed), 'CrossrefOnline': date_text(online),
                'DocumentType': record.document_type if record else '', 'WosID': record.wos_id if record else ''})
        if new:
            dates.append((pid, new))
        if m or new:
            line('; '.join(filter(None, (action, 'date' if new else ''))), m.record if m else None, paper,
                 MatchedBy=m.matched_by if m else '', OldDate=paper['PubDate'] or '',
                 NewDate=date_text(new[0]) if new else '', Precision=new[0].precision if new else '',
                 DateSource=new[1] if new else '', MembersWithAddress='; '.join(str(x['user_id']) for x in members),
                 Reason='; '.join(filter(None, (reason, review_reason))))
    return {'report': report, 'review': review, 'records': records, 'dates': dates,
            'member_review': member_review, 'matched': len(matched)}


def load_state(conn, tenant_id, records, lock=False):
    with conn.cursor() as cur:
        papers = fetch_papers(cur, tenant_id, lock)
        stored = fetch_stored_records(cur, tenant_id)
        researcher_ids = fetch_researcher_ids(cur, tenant_id)
    for p in papers:
        p['WosID'] = stored[p['PaperID']][0] if p['PaperID'] in stored else None
    matches, excluded = match_all(records, papers)
    paper_ids = [m.paper_ids[0] for m in matches if m.status == 'matched']
    return {'papers': papers, 'stored': stored, 'matches': matches, 'excluded': excluded,
            'linked': fetch_linked_authors(conn, tenant_id, paper_ids),
            'users': {u['UserID']: {**u, 'WosResearcherID': researcher_ids.get(u['UserID'])}
                      for u in fetch_users(conn, tenant_id)}}


def write(cur, tenant_id, result):
    records = [(tenant_id, pid, wos_id, indexes, document_type, Json(members), export_date)
               for pid, (wos_id, indexes, document_type, members, export_date) in result['records']]
    for i in range(0, len(records), 200):
        part = records[i:i + 200]
        cur.execute('''
            INSERT INTO "PaperWosRecord" ("TenantID", "PaperID", "WosID", "IndexNames", "DocumentType",
                "MemberAddresses", "ExportDate")
            VALUES ''' + ', '.join(['(%s, %s, %s, %s, %s, %s, %s::date)'] * len(part)) + '''
            ON CONFLICT ("TenantID", "PaperID") DO UPDATE SET
                "IndexNames" = EXCLUDED."IndexNames", "DocumentType" = EXCLUDED."DocumentType",
                "MemberAddresses" = EXCLUDED."MemberAddresses", "ExportDate" = EXCLUDED."ExportDate",
                "ImportDate" = CURRENT_DATE
        ''', [value for row in part for value in row])
    for pid, (new, source) in result['dates']:
        cur.execute('''
            UPDATE "ResearchPaper" SET "PubDate" = %s, "PubDatePrecision" = %s, "PubDateSource" = %s
            WHERE "PaperID" = %s AND "TenantID" = %s AND "PubYear" = %s
              AND ("PubDateSource" IS NULL OR "PubDateSource" = ANY(%s))
        ''', (new.value, new.precision, source, pid, tenant_id, new.value.year, list(pd.TOOL_SOURCES)))
        if cur.rowcount != 1:
            raise RuntimeError(f'PaperID {pid}: the date was not written, rolling back')
