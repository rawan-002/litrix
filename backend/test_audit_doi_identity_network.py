# 2026-12-09 -- tests for audit_doi_identity_network.py's 2026-12-09
# changes: the ExcludedReason exclusion skip in fetch_target_papers(), the
# review columns (_format_name_pair/_parsed_author_pairs/
# matched_author_count, plus albaha_authors staying on the row instead of
# being discarded), and the Crossref fallback (fetch_crossref_fallback/
# crossref_user_agent). fetch_target_papers() is pure SQL, the column-
# formatting helpers are pure functions, and the Crossref fallback tests
# monkeypatch audit_doi_identity_network.requests.get -- so this file
# never makes a real network call.
#
# How to run this file:
#   cd backend
#   python test_audit_doi_identity_network.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env.
import os
import sys

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audit_doi_identity_network as audit_mod  # noqa: E402
from audit_doi_identity_network import (  # noqa: E402
    _format_name_pair,
    _parsed_author_pairs,
    crossref_user_agent,
    fetch_crossref_fallback,
    fetch_target_papers,
    matched_author_count,
)

TENANT = 9920001
USER1 = 9920101
PAPER_INCLUDED = 9920201      # Source='Scholar', ExcludedReason NULL -- must appear
PAPER_EXCLUDED = 9920202      # Source='Scholar', ExcludedReason set -- must NOT appear
PAPER_LINKED_AUTHOR = 9920203  # has a Users-linked Authors row -- albaha_authors check

RESULTS = {}


def _run(name, fn):
    try:
        ok = bool(fn())
        RESULTS[name] = ok
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    except Exception as exc:  # noqa: BLE001
        RESULTS[name] = False
        print(f"FAIL: {name}  ({exc!r})")


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def cleanup(cur):
    cur.execute('DELETE FROM "Authors" WHERE "PaperID" IN (%s,%s,%s)',
                [PAPER_INCLUDED, PAPER_EXCLUDED, PAPER_LINKED_AUTHOR])
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" IN (%s,%s,%s)',
                [PAPER_INCLUDED, PAPER_EXCLUDED, PAPER_LINKED_AUTHOR])
    cur.execute('DELETE FROM "Users" WHERE "UserID" = %s', [USER1])
    cur.execute('DELETE FROM "Tenant" WHERE "TenantID" = %s', [TENANT])


def seed(cur):
    cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") '
                "OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,'active')",
                [TENANT, 'doi-audit-test', 'DOI Audit Test'])
    cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType",'
                '"ScholarDisplayName") OVERRIDING SYSTEM VALUE VALUES '
                "(%s,'Test','Author',%s,%s,'Researcher','M Krichen')",
                [USER1, f'test{USER1}@example.com', TENANT])

    cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","Source",'
                '"TenantID") OVERRIDING SYSTEM VALUE VALUES '
                "(%s,'Included Paper','10.9999/test-audit-included',2022,'Scholar',%s)",
                [PAPER_INCLUDED, TENANT])

    cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","Source",'
                '"TenantID","ExcludedReason","ExcludedAt") OVERRIDING SYSTEM VALUE VALUES '
                "(%s,'Excluded Paper','10.9999/test-audit-excluded',2022,'Scholar',%s,"
                "'committee_page',NOW())",
                [PAPER_EXCLUDED, TENANT])

    cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","PubYear","Source",'
                '"TenantID") OVERRIDING SYSTEM VALUE VALUES '
                "(%s,'Linked Author Paper','10.9999/test-audit-linked',2022,'Scholar',%s)",
                [PAPER_LINKED_AUTHOR, TENANT])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_LINKED_AUTHOR, USER1])


def main():
    conn = raw_conn()
    conn.autocommit = False
    cur = conn.cursor()
    try:
        cleanup(cur)
        conn.commit()
        seed(cur)
        conn.commit()

        rows = fetch_target_papers(cur.connection)
        by_id = {r['PaperID']: r for r in rows}

        def t_excluded_paper_not_fetched():
            return PAPER_EXCLUDED not in by_id

        def t_included_paper_fetched():
            return PAPER_INCLUDED in by_id

        def t_linked_author_paper_fetched():
            return PAPER_LINKED_AUTHOR in by_id

        def t_albaha_authors_on_row():
            row = by_id[PAPER_LINKED_AUTHOR]
            return row['albaha_authors'] == ['M Krichen']

        def t_albaha_authors_empty_when_no_linked_users():
            row = by_id[PAPER_INCLUDED]
            return row['albaha_authors'] == []

        _run('excluded_paper_not_fetched', t_excluded_paper_not_fetched)
        _run('included_paper_fetched', t_included_paper_fetched)
        _run('linked_author_paper_fetched', t_linked_author_paper_fetched)
        _run('albaha_authors_on_row', t_albaha_authors_on_row)
        _run('albaha_authors_empty_when_no_linked_users', t_albaha_authors_empty_when_no_linked_users)

        def t_format_name_pair_with_initial():
            return _format_name_pair('m', 'krichen') == 'Krichen M.'

        def t_format_name_pair_no_initial():
            return _format_name_pair('', 'krichen') == 'Krichen'

        def t_format_name_pair_no_surname():
            return _format_name_pair('m', '') == ''

        def t_parsed_author_pairs_dedup():
            # "M Krichen" appears twice (e.g. AuthorNameRaw + linked Users
            # name) -- must collapse to one (initial, surname) pair.
            pairs = _parsed_author_pairs(['M Krichen', 'M. Krichen', 'A Alghamdi'])
            return pairs == [('m', 'krichen'), ('a', 'alghamdi')]

        def t_matched_author_count_full_overlap():
            return matched_author_count('M Krichen, A Alghamdi', ['M Krichen', 'A Alghamdi']) == 2

        def t_matched_author_count_partial_overlap():
            return matched_author_count('M Krichen, A Alghamdi', ['M Krichen', 'X Ghaly']) == 1

        def t_matched_author_count_zero_overlap():
            return matched_author_count('M Krichen', ['X Ghaly']) == 0

        def t_matched_author_count_empty_sides():
            return matched_author_count('', []) == 0

        _run('format_name_pair_with_initial', t_format_name_pair_with_initial)
        _run('format_name_pair_no_initial', t_format_name_pair_no_initial)
        _run('format_name_pair_no_surname', t_format_name_pair_no_surname)
        _run('parsed_author_pairs_dedup', t_parsed_author_pairs_dedup)
        _run('matched_author_count_full_overlap', t_matched_author_count_full_overlap)
        _run('matched_author_count_partial_overlap', t_matched_author_count_partial_overlap)
        _run('matched_author_count_zero_overlap', t_matched_author_count_zero_overlap)
        _run('matched_author_count_empty_sides', t_matched_author_count_empty_sides)

    finally:
        cleanup(cur)
        conn.commit()
        cur.close()
        conn.close()

    # ------------------------------------------------------------------
    # Crossref fallback tests (mocked -- no real network call).
    # ------------------------------------------------------------------
    class _FakeResponse:
        def __init__(self, status_code=200, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    _CROSSREF_HIT_PAYLOAD = {
        'message': {
            'title': ['A Real Paper Title'],
            'issued': {'date-parts': [[2021]]},
            'author': [
                {'given': 'M.', 'family': 'Krichen'},
                {'given': 'A.', 'family': 'Alghamdi'},
            ],
        }
    }

    original_requests_get = audit_mod.requests.get

    def t_crossref_fallback_hit_returns_year_title_names():
        audit_mod.requests.get = lambda *a, **kw: _FakeResponse(200, _CROSSREF_HIT_PAYLOAD)
        try:
            result = fetch_crossref_fallback('10.9999/test-crossref-hit')
        finally:
            audit_mod.requests.get = original_requests_get
        return result == (2021, 'A Real Paper Title', ['M. Krichen', 'A. Alghamdi'])

    def t_crossref_fallback_404_returns_none():
        audit_mod.requests.get = lambda *a, **kw: _FakeResponse(404, {})
        try:
            result = fetch_crossref_fallback('10.9999/test-crossref-404')
        finally:
            audit_mod.requests.get = original_requests_get
        return result is None

    def t_crossref_fallback_network_exception_returns_none():
        def _raise(*a, **kw):
            raise RuntimeError('injected network failure')
        audit_mod.requests.get = _raise
        try:
            result = fetch_crossref_fallback('10.9999/test-crossref-exc')
        finally:
            audit_mod.requests.get = original_requests_get
        return result is None

    def t_crossref_fallback_no_doi_returns_none_without_calling_requests():
        def _should_not_be_called(*a, **kw):
            raise AssertionError('requests.get must not be called with no DOI')
        audit_mod.requests.get = _should_not_be_called
        try:
            result = fetch_crossref_fallback(None)
        finally:
            audit_mod.requests.get = original_requests_get
        return result is None

    def t_crossref_fallback_empty_message_returns_none_year_and_title():
        audit_mod.requests.get = lambda *a, **kw: _FakeResponse(200, {'message': {}})
        try:
            result = fetch_crossref_fallback('10.9999/test-crossref-empty')
        finally:
            audit_mod.requests.get = original_requests_get
        return result == (None, None, [])

    def t_crossref_user_agent_includes_mailto_when_set():
        old = os.environ.get('LITRIX_CONTACT_EMAIL')
        os.environ['LITRIX_CONTACT_EMAIL'] = 'test-contact@example.com'
        try:
            ua = crossref_user_agent()
        finally:
            if old is None:
                os.environ.pop('LITRIX_CONTACT_EMAIL', None)
            else:
                os.environ['LITRIX_CONTACT_EMAIL'] = old
        return ua == 'Litrix-DoiIdentityAudit/1.0 (mailto:test-contact@example.com)'

    def t_crossref_user_agent_omits_mailto_when_unset():
        old = os.environ.get('LITRIX_CONTACT_EMAIL')
        os.environ.pop('LITRIX_CONTACT_EMAIL', None)
        try:
            ua = crossref_user_agent()
        finally:
            if old is not None:
                os.environ['LITRIX_CONTACT_EMAIL'] = old
        return ua == 'Litrix-DoiIdentityAudit/1.0'

    _run('crossref_fallback_hit_returns_year_title_names', t_crossref_fallback_hit_returns_year_title_names)
    _run('crossref_fallback_404_returns_none', t_crossref_fallback_404_returns_none)
    _run('crossref_fallback_network_exception_returns_none', t_crossref_fallback_network_exception_returns_none)
    _run('crossref_fallback_no_doi_returns_none_without_calling_requests',
         t_crossref_fallback_no_doi_returns_none_without_calling_requests)
    _run('crossref_fallback_empty_message_returns_none_year_and_title',
         t_crossref_fallback_empty_message_returns_none_year_and_title)
    _run('crossref_user_agent_includes_mailto_when_set', t_crossref_user_agent_includes_mailto_when_set)
    _run('crossref_user_agent_omits_mailto_when_unset', t_crossref_user_agent_omits_mailto_when_unset)

    print("\n=== RESULTS ===")
    for name, ok in RESULTS.items():
        print(f"  {'PASS' if ok else 'FAIL'}: {name}")

    if all(RESULTS.values()) and RESULTS:
        print("\nVERDICT: AUDIT_DOI_IDENTITY_NETWORK TESTS PASSED")
        return 0
    print("\nVERDICT: AUDIT_DOI_IDENTITY_NETWORK TESTS FAILED")
    return 1


if __name__ == '__main__':
    sys.exit(main())
