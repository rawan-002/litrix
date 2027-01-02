"""The one place that decides whether a paper is linked to a member without a
person, and what happens when it is not.

    Evidence (author_evidence.py)                Paper        Result
    -------------------------------------------  -----------  ----------------
    strong                                       any          LINK
    weak, printed address is not Al-Baha         new          REPORT, not stored
                                                 stored       REPORT, no link
    weak or no data, address Al-Baha or missing  any          REVIEW: queued in
                                                              AuthorReviewQueue

A person's decision always wins over the evidence:

  * An "Authors" row whose MappingCriteria is unlinked_<date>_was_user_<id> was
    unlinked by hand. That member is never linked to that paper again by a
    script (BLOCKED). When the row does not say who it was, nobody is linked
    automatically; strong evidence goes to review.
  * A decided AuthorReviewQueue row (CONFIRMED, REJECTED or SKIPPED) is final
    for scripts: no link, no new row for that paper and member.
  * On a paper excluded as 'wrong_author' nobody is linked automatically, and
    no script clears the exclusion. Another member's evidence goes to review.

Existing links are never changed or removed.

A Google Scholar profile is not evidence: Google adds the papers of people
with the same name to it. link_from_scholar() asks OpenAlex and Crossref who
wrote the paper and uses the rule above, with one difference: a printed
address outside Al-Baha goes to REVIEW, not REPORT, because a member's earlier
work is often there. Only another tenant's paper is REPORT.

A question about the paper itself (PAPER_REASONS) goes to REVIEW whatever the
evidence says about the person, and stays there until the suggestion is decided:
strong evidence proves who somebody is, not that they wrote a whole book
(BOOK_REASONS, from book_part_exclusion.py) or that a paper is not a duplicate.

Strong evidence beside another middle initial goes to REVIEW too, a printed ORCID
included: profiles and printed identifiers get mixed between namesakes. That
suggestion (MIDDLE_INITIAL) waits for a person. A later source that prints the name
without the initial does not confirm it.

A new paper stored for review has no linked member, so it must not become
official: it gets VerificationSource='manual-review', which the affiliation
verifier skips, plus LINK_REVIEW_MARK in "VerificationDetails". 'manual-review'
has other owners (the DOI conflict check, a reviewer's decision), so
release_link_review_lock() removes it only together with that mark.

Works with any psycopg2 or Django cursor: reads and writes go through a plain
cursor on the same connection, so they are part of the caller's transaction.
author_evidence loads the affiliation verifier, so it is imported only by the
functions that judge evidence; the rest of this module is light enough for the
Scholar scrapers and the API.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from collections import namedtuple
from datetime import date
from functools import lru_cache

LINK, REVIEW, REPORT, BLOCKED, ALREADY = 'linked', 'review', 'report_only', 'blocked', 'already_linked'

LINK_REVIEW_MARK = 'link_review'
SCHOLAR = 'scholar_id_verified'  # "MappingCriteria" of a link that started from a Scholar profile
WRONG_AUTHOR = 'wrong_author'
_WAS_USER_RE = re.compile(r'_was_user_(\d+)$')

REASONS = {
    'printed_orcid': "The member's ORCID is printed on the paper and the name agrees",
    'hint_name_address': 'Profile identifier, name and printed Al-Baha address agree',
    'printed_orcid_other_name': "The member's ORCID is printed beside a different name",
    'printed_orcid_conflict': 'OpenAlex and Crossref give two different printed ORCIDs for this author',
    'printed_orcid_differs': "The author printed a different ORCID than the member's",
    'hint_other_unit': 'The printed address names another college, campus or hospital',
    'hint_not_albaha': 'The printed address is not Al-Baha University',
    'hint_other_name': 'Only the profile matches: the printed name is different',
    'name_only': 'Only the name agrees: neither the printed nor the profile identifiers are the member\'s',
    'nobody_with_this_name': 'Nobody on the paper has this name or identifier',
    'no_address': 'No printed address to compare',
    'scholar_profile_only': "Listed on the member's Google Scholar profile, but the paper does not prove it is "
                            "the same person",
    'no_author_list': 'No source has an author list',
    'member_has_no_name': 'The member has no usable name in Litrix',
    'lookup_failed': 'A source did not answer',
    'unlinked_by_hand': 'This member was unlinked from this paper by hand',
    'decided_in_review': 'This suggestion was already decided on the review page',
    # From the works of the university (scrapers/openalex_new_papers.py --institution).
    'several_members': 'More than one member fits this author: choose the right one',
    'name_spelling': "The printed name is spelled a little differently from the member's: check that it is the same "
                     "person",
    # From a Web of Science export (wos_service/upload.py).
    'researcher_id_other_name': "The member's ResearcherID is beside a different name",
    'researcher_id_differs': 'Same name, but Web of Science lists a different ResearcherID than the member\'s',
    'middle_initial_differs': 'The identifier matches, but the middle initial is different',
    'identifier_not_albaha': "The identifier matches, but the author's own printed address is not Al-Baha University",
    'identifier_other_college': 'The identifier matches, but the printed address is another college',
    'identifier_conflict': 'The identifiers on the paper belong to different people',
}

MIDDLE_INITIAL = 'middle_initial_differs'
BOOK_ROLE_UNCLEAR, BOOK_PART_UNCLEAR = 'book_role_unclear', 'book_part_unclear'
BOOK_REASONS = {
    BOOK_ROLE_UNCLEAR: 'A whole book or proceedings volume: the source does not say if the member wrote it or '
                       'only edited it. An editor does not count, so reject it then',
    BOOK_PART_UNCLEAR: 'Part of a book that is already counted: the source does not say if the whole book is by '
                       'the same authors. If it is, the part does not count, so reject it then',
}
PAPER_REASONS = {
    **BOOK_REASONS,
    'similar_title': 'A paper with a very similar title is already stored: check that this is not a duplicate',
    'repository_doi': 'The DOI belongs to a preprint server or repository: check that this is the published paper',
    'document_type': 'Web of Science calls this a letter, an editorial or another type that may not count as a paper',
}
REASONS.update(PAPER_REASONS)

Decision = namedtuple('Decision', 'action reason author', defaults=(None,))
# held: members whose MIDDLE_INITIAL suggestion is waiting for a person.
PaperState = namedtuple('PaperState', 'paper_id tenant_id excluded_reason linked unlinked unlinked_unknown decided paper_review '
                                      'held', defaults=(None, frozenset()))


# ---------------------------------------------------------------------------
# What people already decided about a paper
# ---------------------------------------------------------------------------

def _run(cur, sql, params):
    with cur.connection.cursor() as own:  # the caller's cursor may return dict rows
        own.execute(sql, params)
        return own.fetchall() if own.description else own.rowcount


def paper_state(cur, paper_id):
    (tenant_id, excluded, linked, marks, decided, paper_review, held), = _run(cur, '''
        SELECT rp."TenantID", rp."ExcludedReason",
               ARRAY(SELECT a."UserID" FROM "Authors" a WHERE a."PaperID" = rp."PaperID" AND a."UserID" IS NOT NULL),
               ARRAY(SELECT a."MappingCriteria"::text FROM "Authors" a
                     WHERE a."PaperID" = rp."PaperID" AND a."MappingCriteria" ~ '^unlinked_'),
               ARRAY(SELECT q."SuggestedUserID" FROM "AuthorReviewQueue" q
                     WHERE q."PaperID" = rp."PaperID" AND q."Status" <> 'PENDING' AND q."SuggestedUserID" IS NOT NULL),
               (SELECT MIN(q."SuggestedCriteria"::text) FROM "AuthorReviewQueue" q
                WHERE q."PaperID" = rp."PaperID" AND q."Status" = 'PENDING' AND q."SuggestedCriteria"::text = ANY(%s)),
               ARRAY(SELECT q."SuggestedUserID" FROM "AuthorReviewQueue" q
                     WHERE q."PaperID" = rp."PaperID" AND q."Status" = 'PENDING' AND q."SuggestedCriteria"::text = %s)
        FROM "ResearchPaper" rp WHERE rp."PaperID" = %s
    ''', [list(PAPER_REASONS), MIDDLE_INITIAL, paper_id])
    who = [_WAS_USER_RE.search(m) for m in marks]
    return PaperState(paper_id, tenant_id, excluded, set(linked), {int(m.group(1)) for m in who if m},
                      not all(who), set(decided), paper_review, set(held))


def settled(state, user_id):
    """The Decision when evidence cannot change it, else None."""
    if user_id in state.linked:
        return Decision(ALREADY, 'already_linked')
    if user_id in state.unlinked:
        return Decision(BLOCKED, 'unlinked_by_hand')
    if user_id in state.decided:
        return Decision(BLOCKED, 'decided_in_review')
    return None


def link_blocked(cur, paper_id, user_id):
    """For sources that link without this rule (the Scopus file, manual.py): why this link may not be created, or None. An
    existing link is not blocked, so nothing changes for it."""
    state = paper_state(cur, paper_id)
    decision = settled(state, user_id)
    if decision:
        return decision.reason if decision.action == BLOCKED else None
    if state.excluded_reason == WRONG_AUTHOR:
        return 'excluded_wrong_author'
    if state.paper_review:
        return state.paper_review
    if user_id in state.held:
        return MIDDLE_INITIAL
    return 'unlinked_by_hand' if state.unlinked_unknown else None


# ---------------------------------------------------------------------------
# Evidence for one member
# ---------------------------------------------------------------------------

def load_member(conn, user_id, orcid=None, openalex_id=None):
    """A fetch_users() row plus the tenant's department patterns, or None.
    `orcid` / `openalex_id` are the identifiers this run was started with;
    they are used only when the member has none stored."""
    from author_affiliation import ensure_albaha_detector, fetch_department_patterns, fetch_users
    from author_evidence import member_orcid
    ensure_albaha_detector()
    found = fetch_users(conn, user_ids=[user_id])
    if not found:
        return None
    member = found[0]
    if orcid and not member_orcid(member):
        member['Orcid_ID'] = orcid
    member['OpenAlex_AuthorID'] = member['OpenAlex_AuthorID'] or openalex_id
    member['patterns'] = fetch_department_patterns(conn, member['TenantID'])
    return member


class LookupFailed(Exception):
    """The source did not answer; the paper may still have authors there."""


def _get(url, **params):
    """Parsed JSON, {} when the source has no such work."""
    import requests
    params['mailto'] = os.environ.get('CONTACT_EMAIL') or os.environ.get('LITRIX_CONTACT_EMAIL')
    try:
        r = requests.get(url, params={k: v for k, v in params.items() if v}, timeout=15,
                         headers={'User-Agent': 'author-linking/1.0'})
        if r.status_code in (400, 404, 410, 422):
            return {}
        if r.status_code != 200:
            raise LookupFailed(f'HTTP {r.status_code}')
        return r.json() or {}
    except (requests.RequestException, ValueError) as e:
        raise LookupFailed(type(e).__name__) from None


# Members of one paper share the answers; failures are not kept. All three
# lookups are free: OpenAlex charges for a search, not for one work by its ID.

@lru_cache(maxsize=512)
def fetch_crossref(doi):
    """Crossref's author[] for a DOI, () when it does not know the DOI."""
    answer = _get(f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='/')}")
    return tuple((answer.get('message') or {}).get('author') or ())


@lru_cache(maxsize=512)
def fetch_openalex(key):
    """One OpenAlex work by 'doi:<DOI>' or its OpenAlex ID, {} when unknown."""
    return _get(f"https://api.openalex.org/works/{urllib.parse.quote(key, safe='/:')}",
                api_key=os.environ.get('OPENALEX_API_KEY'))


@lru_cache(maxsize=512)
def search_crossref(title):
    """Crossref's best matches for a title: [{'title', 'year', 'doi'}]."""
    answer = _get('https://api.crossref.org/works', **{'query.bibliographic': title, 'rows': 5,
                                                       'select': 'DOI,title,issued'})
    return [{'title': (i.get('title') or [''])[0], 'doi': i.get('DOI'),
             'year': (((i.get('issued') or {}).get('date-parts') or [[None]])[0] or [None])[0]}
            for i in (answer.get('message') or {}).get('items') or []]


def judge(authorships, doi, member, source='openalex', only_strong=False):
    """(assessment, True when Crossref was needed and did not answer).

    Crossref is asked unless OpenAlex already shows the member's printed
    ORCID: it can hold the missing address or ORCID, or a printed ORCID that
    is somebody else's. only_strong: ask it only to double-check a link that
    would otherwise be made (link_coauthors, thousands of stored papers)."""
    from author_evidence import STRONG, assess, crossref_authors, merge_authors, openalex_authors
    from doi_pipeline.normalize import normalize_doi
    authors = openalex_authors(authorships, source)
    found = assess(authors, member, member['patterns'])
    doi = normalize_doi(doi)
    if not doi or found['reason'] == 'printed_orcid' or (only_strong and found['status'] != STRONG):
        return found, False
    try:
        answer = fetch_crossref(doi)
    except LookupFailed as e:
        print(f'  Crossref did not answer for {doi}: {e}')
        return found, True
    return assess(merge_authors(authors, crossref_authors({'author': answer})), member, member['patterns']), False


def decide(state, member, found, lookup_failed=False):
    """`state` is None for a paper that is not stored yet."""
    from author_evidence import NOT_ALBAHA, STRONG
    from author_identity_check import middle_initial_conflict
    done = settled(state, member['UserID']) if state else None
    if done:
        return done
    author, reason = found['author'], found['reason']
    if found['status'] == STRONG:
        # Without Crossref a different printed ORCID could go unseen. Nothing is
        # decided, so the next run tries again.
        if lookup_failed and reason != 'printed_orcid':
            return Decision(REPORT, 'lookup_failed', author)
        if state and state.paper_review and state.tenant_id == member['TenantID']:
            return Decision(REVIEW, state.paper_review, author)
        # None: no middle names in the same script, nothing to compare.
        if (state and member['UserID'] in state.held) or (author and middle_initial_conflict(author['name'], member)):
            reason = MIDDLE_INITIAL
        elif not state or not (state.excluded_reason == WRONG_AUTHOR or state.unlinked_unknown):
            return Decision(LINK, reason, author)
    elif found['address'] == NOT_ALBAHA:
        return Decision(REPORT, reason, author)
    # The review page belongs to the paper's tenant; its admin must not decide
    # about another tenant's member.
    if state and state.tenant_id != member['TenantID']:
        return Decision(REPORT, reason, author)
    return Decision(REVIEW, reason, author)


# ---------------------------------------------------------------------------
# Google Scholar profiles
# ---------------------------------------------------------------------------

_MIN_TITLE = 15  # shorter titles ("Introduction") are shared by unrelated papers
# These say more than "only the profile lists it".
_KEEP_REASON = {'no_author_list', 'member_has_no_name', 'printed_orcid_other_name', 'printed_orcid_conflict',
                'printed_orcid_differs'}


def _title_key(title):
    return ''.join(c for c in re.sub(r'<[^>]+>', '', title or '').casefold() if c.isalnum())


def _scholar_authorships(paper, works):
    """(OpenAlex authorships, DOI, a source did not answer, a work was found
    but its title or year is different)."""
    from doi_pipeline.normalize import normalize_doi
    title, year, doi, source = paper
    failed = different = False

    def openalex(key):
        nonlocal failed
        try:
            return fetch_openalex(key)
        except LookupFailed as e:
            print(f'  OpenAlex did not answer for {key}: {e}')
            failed = True
            return {}

    def same(other_title, other_year):
        key = _title_key(title)
        return len(key) >= _MIN_TITLE and key == _title_key(other_title) and bool(year) and year == other_year

    doi = normalize_doi(doi)
    if doi:
        work = openalex(f'doi:{doi}')
        # The Scholar scripts find a DOI by its title alone, so on a paper they
        # created the DOI is a title match too.
        if source != 'Scholar' or same(work.get('title'), work.get('publication_year')):
            return work.get('authorships'), doi, failed, False
        different = bool(work)
    for found in works:
        if found.get('id') and _title_key(found.get('title')) == _title_key(title):
            work = openalex(found['id'].rsplit('/', 1)[-1])
            if same(work.get('title'), work.get('publication_year')):
                return work.get('authorships'), normalize_doi(work.get('doi')), failed, False
            different = different or bool(work)
    if year and len(_title_key(title)) >= _MIN_TITLE:
        try:
            matches = search_crossref(title)
        except LookupFailed as e:
            print(f'  Crossref did not answer for a title: {e}')
            matches, failed = [], True
        for m in matches:
            match_doi = normalize_doi(m['doi'])
            if match_doi and same(m['title'], m['year']):
                return openalex(f'doi:{match_doi}').get('authorships'), match_doi, failed, False
    return None, None, failed, different


def decide_from_scholar(cur, paper_id, member, works=()):
    """The Decision for a stored paper on the member's Scholar profile. Reads
    only. `works`: OpenAlex title search results the caller already has."""
    from author_evidence import NO_DATA, STRONG
    state = paper_state(cur, paper_id)
    done = settled(state, member['UserID'])
    if done:
        return done
    paper, = _run(cur, 'SELECT "Title", "PubYear", "DOI", "Source" FROM "ResearchPaper" WHERE "PaperID" = %s', [paper_id])
    authorships, doi, failed, different = _scholar_authorships(paper, works)
    found, crossref_failed = judge(authorships, doi, member)
    failed = failed or crossref_failed
    decision = decide(state, member, found, failed)
    if decision.action == LINK or decision.reason in PAPER_REASONS or decision.reason == MIDDLE_INITIAL:
        return decision
    reason = found['reason']
    if failed and found['status'] in (STRONG, NO_DATA) and reason != 'printed_orcid':
        reason = 'lookup_failed'
    elif different or (found['status'] != STRONG and reason not in _KEEP_REASON):
        reason = 'scholar_profile_only'
    # The review page belongs to the paper's tenant, see decide().
    return Decision(REVIEW if state.tenant_id == member['TenantID'] else REPORT, reason, found['author'])


def for_book(decision, book_review):
    """The decision for a new paper whose book role is not clear."""
    if book_review and decision.action in (LINK, REVIEW):
        return decision._replace(action=REVIEW, reason=book_review)
    return decision


def link_from_scholar(cur, paper_id, member, works=(), was_new=False, book_review=None):
    """Decide and carry it out. was_new: this run created the paper, so it is
    locked until a person decides. book_review: a key of BOOK_REASONS."""
    decision = for_book(decide_from_scholar(cur, paper_id, member, works), book_review)
    if was_new and decision.action != LINK:
        lock_for_link_review(cur, paper_id, SCHOLAR)
    apply_decision(cur, paper_id, member['UserID'], decision, SCHOLAR)
    return decision


# ---------------------------------------------------------------------------
# Writes (the caller owns the transaction)
# ---------------------------------------------------------------------------

def insert_link(cur, user_id, paper_id, criteria, name_raw, author_order=None, confidence=1.0):
    """True when a link was created. Never touches an existing one."""
    return _run(cur, '''
        INSERT INTO "Authors" ("UserID", "PaperID", "AuthorOrder", "IsCorrespondingAuthor", "MappingConfidence",
                               "MappingCriteria", "AuthorNameRaw", "Is_Verified")
        VALUES (%s, %s, %s, FALSE, %s, %s, %s, TRUE)
        ON CONFLICT ("UserID", "PaperID") DO NOTHING
    ''', [user_id, paper_id, author_order, confidence, criteria, name_raw or '']) == 1


def link_review_details(criteria):
    """"VerificationDetails" of a new paper stored for link review."""
    return {LINK_REVIEW_MARK: {'source': criteria, 'stored': date.today().isoformat()}}


def lock_for_link_review(cur, paper_id, criteria):
    """Keep a paper that this run just created from becoming official."""
    _run(cur, '''
        UPDATE "ResearchPaper"
        SET "VerificationSource" = 'manual-review',
            "VerificationDetails" = COALESCE("VerificationDetails", '{}'::jsonb) || %s::jsonb
        WHERE "PaperID" = %s AND "VerificationSource" IS NULL AND "AffiliationVerified" IS NULL
    ''', [json.dumps(link_review_details(criteria)), paper_id])


def release_link_review_lock(cur, paper_id):
    """Let the verifier judge the paper again, only if the lock is ours."""
    return _run(cur, '''
        UPDATE "ResearchPaper"
        SET "VerificationSource" = NULL,
            "VerificationDetails" = NULLIF("VerificationDetails" - %(mark)s::text, '{}'::jsonb)
        WHERE "PaperID" = %(paper)s AND "AffiliationVerified" IS NULL
          AND "VerificationSource" = 'manual-review' AND jsonb_exists("VerificationDetails", %(mark)s)
    ''', {'paper': paper_id, 'mark': LINK_REVIEW_MARK}) == 1


def enqueue(cur, paper_id, user_id, reason, author=None):
    """Add one suggestion, True when it is new. At most one row per paper and
    member, whatever its status and printed name.

    ScrapedName is '' when no printed name exists; the member's own name is
    never put there. No conflict target and a length read from the table, so
    this works before and after 20261226_author_review_queue_members.sql.
    Before it, a second member with the same printed name does not fit.

    A suggestion that is already waiting takes over MIDDLE_INITIAL, which keeps
    it waiting; a question about the paper itself does that already."""
    author = author or {}
    if reason == MIDDLE_INITIAL:
        _run(cur, '''
            UPDATE "AuthorReviewQueue" SET "SuggestedCriteria" = %s
            WHERE "PaperID" = %s AND "SuggestedUserID" = %s AND "Status" = 'PENDING'
              AND "SuggestedCriteria"::text <> ALL(%s)
        ''', [MIDDLE_INITIAL, paper_id, user_id, [MIDDLE_INITIAL, *PAPER_REASONS]])
    return _run(cur, '''
        INSERT INTO "AuthorReviewQueue" ("PaperID", "ScrapedName", "ScrapedAffiliation", "SuggestedUserID",
                                         "SuggestedConfidence", "SuggestedCriteria", "Status")
        SELECT %(paper)s, %(name)s,
               LEFT(%(address)s, COALESCE((SELECT a.atttypmod - 4 FROM pg_attribute a
                                           WHERE a.attrelid = '"AuthorReviewQueue"'::regclass
                                             AND a.attname = 'ScrapedAffiliation' AND a.atttypmod > 0), 10000)),
               %(user)s, 0, %(reason)s, 'PENDING'
        WHERE NOT EXISTS (SELECT 1 FROM "AuthorReviewQueue" q
                          WHERE q."PaperID" = %(paper)s AND q."SuggestedUserID" = %(user)s)
        ON CONFLICT DO NOTHING
    ''', {'paper': paper_id, 'user': user_id, 'reason': reason, 'name': (author.get('name') or '')[:255],
          'address': ' | '.join(author.get('affiliations') or []) or None}) == 1


def apply_decision(cur, paper_id, user_id, decision, criteria, link=insert_link):
    """Carry out a LINK or REVIEW decision; the others write nothing. `link`:
    a caller's own function around insert_link()."""
    author = decision.author or {}
    if decision.action == LINK:
        if link(cur, user_id, paper_id, criteria, author.get('name'), author.get('position')):
            release_link_review_lock(cur, paper_id)
            _run(cur, '''
                UPDATE "AuthorReviewQueue"
                SET "Status" = 'CONFIRMED', "ReviewedAt" = NOW(),
                    "ReviewerNotes" = 'Linked automatically: strong evidence was found later'
                WHERE "PaperID" = %s AND "SuggestedUserID" = %s AND "Status" = 'PENDING'
            ''', [paper_id, user_id])
    elif decision.action == REVIEW:
        enqueue(cur, paper_id, user_id, decision.reason, author)


def keep_unlink_record(cur, author_link_id):
    """Another member is about to take over an unlinked row, which overwrites
    who was unlinked. Keep that as a REJECTED suggestion."""
    cur.execute('''
        INSERT INTO "AuthorReviewQueue" ("PaperID", "ScrapedName", "SuggestedUserID", "SuggestedConfidence",
                                         "SuggestedCriteria", "Status", "ReviewedAt")
        SELECT a."PaperID", LEFT(COALESCE(a."AuthorNameRaw", ''), 255), u."UserID", 0, 'unlinked_by_hand',
               'REJECTED', NOW()
        FROM "Authors" a
        JOIN "Users" u ON u."UserID"::text = substring(a."MappingCriteria" from '^unlinked_.*_was_user_([0-9]+)$')
        WHERE a."AuthorLinkID" = %s AND a."UserID" IS NULL
          AND NOT EXISTS (SELECT 1 FROM "AuthorReviewQueue" q
                          WHERE q."PaperID" = a."PaperID" AND q."SuggestedUserID" = u."UserID"
                            AND q."Status" <> 'PENDING')
        ON CONFLICT DO NOTHING
    ''', [author_link_id])


def report_line(title, doi, decision):
    """One entry of a run report."""
    author = decision.author or {}
    return {'title': title, 'doi': doi, 'action': decision.action, 'reason': decision.reason,
            'reason_text': REASONS.get(decision.reason, decision.reason), 'printed_name': author.get('name'),
            'printed_address': ' | '.join(author.get('affiliations') or []) or None}
