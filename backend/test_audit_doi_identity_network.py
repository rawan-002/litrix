# 2026-12-09 -- tests for audit_doi_identity_network.py's 2026-12-09
# changes: the ExcludedReason exclusion skip in fetch_target_papers(), and
# the new review columns (_format_name_pair/_parsed_author_pairs/
# matched_author_count, plus albaha_authors staying on the row instead of
# being discarded). Makes no OpenAlex network call -- fetch_target_papers()
# is pure SQL, and the column-formatting helpers are pure functions -- so
# this file never needs network mocking.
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
from audit_doi_identity_network import (  # noqa: E402
    _format_name_pair,
    _parsed_author_pairs,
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
