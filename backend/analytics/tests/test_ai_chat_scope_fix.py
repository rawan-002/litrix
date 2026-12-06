# Litrix AI chat -- scope/identity/self-stats fix (2026-12-06).
#
# Real-DB integration tests for:
#   - get_my_stats() (new, self-scoped, every role) - papers, venue split,
#     Q1-4, citations, h-index, per-year counts, pending-verification count.
#   - find_researcher()'s new q1_papers field.
#   - get_overview_stats()/get_publication_trend()'s department_id fence,
#     now attribution-aware via _dept_attributed_exists_clause
#     (department_for_paper()) instead of plain current-membership - same
#     COUNTING-vs-ACCESS proof shape as
#     test_department_attribution_year_rule.py, applied to these two tools.
#   - get_public_institution_totals() (new) - active vs. non-active tenant.
#   - ai_views._caller_identity() - name+role only, NEVER the email fallback
#     User.get_full_name() itself has.
#   - ai_views._tool_schema()'s three new visibility buckets
#     (_SELF_SCOPED_TOOLS / _NONE_SCOPE_ONLY_TOOLS) and _run_tool_call()'s
#     user_id injection (defense in depth: a hallucinated user_id in the
#     model's own tool-call arguments must never win).
#
# All queries here are read-only against the real schema except the fixture
# insert itself - every fixture row is created and torn down inside ONE
# transaction that is always rolled back, never committed. Hard-coded test
# IDs (9910000 range) avoid collisions with real data and with the sibling
# 9900000-range fixture in test_department_attribution_year_rule.py.
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test, via
# litrix_backend.settings_local_test (never litrix_backend.settings, which
# calls load_dotenv() on import) -- never production, never Neon.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_ai_chat_scope_fix.py
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test`.
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402

from analytics import ai_tools, ai_views, public_views, views  # noqa: E402

TENANT = 9910001           # active
INACTIVE_TENANT = 9910002  # Status != 'active'

CS = 9910003   # predecessor, no EstablishedYear/Predecessor of its own
SE = 9910004   # EstablishedYear=2024, PredecessorDepartmentID=CS

USER_SE = 9910101    # current member of SE - dept-attribution fix fixture
USER_ME = 9910102     # the "self" test user - get_my_stats/find_researcher fixture

PAPER_PRE = 9910201    # SE author, PubYear 2020 (< 2024) -> attributes to CS
PAPER_POST = 9910202   # SE author, PubYear 2025 (>= 2024) -> stays SE
PAPER_PRE_PENDING = 9910208  # SE author, 2019, AffiliationVerified NULL - pend_sql ACCESS proof

JOURNAL_Q1 = 9910301

P_JOURNAL_Q1 = 9910401   # AAV, 2024, Journal, Q1, 5 cites
P_CONFERENCE = 9910402   # AAV, 2023, Conference, 3 cites
P_BOOK = 9910403         # AAV, 2022, Book, 0 cites
P_BOOK_CHAPTER = 9910404  # AAV, 2022, BookChapter, 0 cites
P_PREPRINT = 9910405     # AAV, 2021, Preprint, 0 cites
P_UNVERIFIED = 9910406   # AffiliationVerified NULL (pending), 0 cites
P_NOT_ALBAHA = 9910407   # AffiliationVerified FALSE, 0 cites

RESULTS = {}


def _run(name, fn):
    try:
        ok = bool(fn())
        RESULTS[name] = ok
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    except Exception as exc:  # noqa: BLE001
        RESULTS[name] = False
        print(f"FAIL: {name}  ({exc!r})")


def seed(cur):
    cur.execute('INSERT INTO "Tenant" ("TenantID", "Slug", "Name", "Status") '
                'OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, %s)',
                [TENANT, 'ai-chat-fix-test', 'AI Chat Fix Test', 'active'])
    cur.execute('INSERT INTO "Tenant" ("TenantID", "Slug", "Name", "Status") '
                'OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, %s)',
                [INACTIVE_TENANT, 'ai-chat-fix-test-inactive', 'AI Chat Fix Test Inactive', 'suspended'])

    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,NULL,NULL)', [CS, 'CS Test', TENANT])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,2024,%s)', [SE, 'SE Test', TENANT, CS])

    for uid in (USER_SE, USER_ME):
        cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType") '
                    "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','Researcher',%s,%s,'Researcher')",
                    [uid, f'test{uid}@example.com', TENANT])
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', [uid])

    cur.execute('UPDATE "Users" SET "ScholarDisplayName" = %s WHERE "UserID" = %s',
                ['Me Testuser', USER_ME])
    cur.execute('UPDATE "Researcher" SET "CitationsByYear" = %s::jsonb WHERE "UserID" = %s',
                [json.dumps({'2022': 5, '2023': 10}), USER_ME])

    cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
                "VALUES (%s,%s,TRUE,'Lecturer','2015-01-01')", [USER_SE, SE])

    cur.execute('INSERT INTO "Journals" ("JournalID","JournalName") VALUES (%s,%s)',
                [JOURNAL_Q1, 'Q1 Test Journal'])
    cur.execute('INSERT INTO "JournalRankings" ("JournalID","RankingYear","Source","Quartile") '
                "VALUES (%s,2024,'Scopus','Q1')", [JOURNAL_Q1])

    for pid, tid, year in [(PAPER_PRE, TENANT, 2020), (PAPER_POST, TENANT, 2025)]:
        cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source",'
                    '"AffiliationVerified") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,\'Manual\',TRUE)',
                    [pid, f'Paper {pid}', year, tid])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_PRE, USER_SE])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_POST, USER_SE])

    # Not yet verified (AffiliationVerified NULL) - excluded from kpi_sql/
    # get_department_stats (AAV=TRUE only) but must still surface in the
    # SE HoD's pend_sql backlog count (ACCESS, current-membership, left
    # unchanged by the 2026-12-06 views.py fix below).
    cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source",'
                '"AffiliationVerified") OVERRIDING SYSTEM VALUE VALUES (%s,%s,2019,%s,\'Manual\',NULL)',
                [PAPER_PRE_PENDING, f'Paper {PAPER_PRE_PENDING}', TENANT])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_PRE_PENDING, USER_SE])

    # views.overview() selects FROM v_top_papers and aggregates
    # v_department_stats - both are production-only views with no migration
    # file in this repo (confirmed: neither exists on litrix_mt_test). Create
    # minimal transient stand-ins inside this same rolled-back transaction so
    # overview() is actually callable here - gone the instant this test's
    # transaction rolls back, never touching the real schema.
    cur.execute('''
        CREATE VIEW v_top_papers AS
        SELECT
            rp."PaperID" AS paper_id,
            rp."Title" AS title,
            rp."PubYear" AS pub_year,
            rp."DOI" AS doi,
            rp."Source" AS source,
            rp."Indexing" AS indexing,
            COALESCE((rp."RawData_Log"->'cited_by'->>'value')::int,
                     (rp."RawData_Log"->>'cited_by_count')::int, 0) AS citations,
            NULL::varchar(500) AS journal_name,
            NULL::varchar(5) AS quartile,
            NULL::float AS impact_factor,
            NULL::varchar(255) AS primary_author_ar,
            rp."ScrapedAt" AS scraped_at
        FROM "ResearchPaper" rp
    ''')
    cur.execute('''
        CREATE VIEW v_department_stats AS
        SELECT d."DepartmentID" AS department_id, 0::numeric AS avg_h_index
        FROM "Department" d
    ''')

    papers = [
        # (id, year, venue_type, affiliation_verified, journal_id, cited_by_count)
        (P_JOURNAL_Q1, 2024, 'Journal', True, JOURNAL_Q1, 5),
        (P_CONFERENCE, 2023, 'Conference', True, None, 3),
        (P_BOOK, 2022, 'Book', True, None, 0),
        (P_BOOK_CHAPTER, 2022, 'BookChapter', True, None, 0),
        (P_PREPRINT, 2021, 'Preprint', True, None, 0),
        (P_UNVERIFIED, 2024, 'Journal', None, None, 0),
        (P_NOT_ALBAHA, 2024, 'Journal', False, None, 0),
    ]
    for pid, year, venue, verified, jid, cites in papers:
        cur.execute(
            'INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source",'
            '"AffiliationVerified","VenueType","JournalID","RawData_Log") '
            "OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,'Manual',%s,%s,%s,%s::jsonb)",
            [pid, f'Paper {pid}', year, TENANT, verified, venue, jid,
             json.dumps({'cited_by_count': cites})],
        )
        cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [pid, USER_ME])


# --------------------------------------------------------------------------
# get_my_stats
# --------------------------------------------------------------------------

def t_my_stats_papers_and_venue_split():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return (r['papers'] == 5 and r['journal_papers'] == 1 and r['conference_papers'] == 1
            and r['book_papers'] == 1 and r['book_chapter_papers'] == 1 and r['preprint_papers'] == 1)


def t_my_stats_q1():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return r['q1_papers'] == 1


def t_my_stats_citations_from_researcher_graph():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return r['citations'] == 15  # 5 + 10 from CitationsByYear, not RawData_Log


def t_my_stats_h_index():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return r['h_index'] == 2  # cites [5,3,0,0,0,0,0] -> rank1:5>=1, rank2:3>=2, rank3:0>=3 fails


def t_my_stats_by_year_sums_to_papers():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return sum(row['papers'] for row in r['by_year']) == r['papers'] == 5


def t_my_stats_pending_verification():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return r['pending_verification'] == 1  # P_UNVERIFIED only, not P_NOT_ALBAHA (FALSE != NULL)


def t_my_stats_tenant_isolation():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=INACTIVE_TENANT)
    return r['papers'] == 0


def t_my_stats_data_scope_self():
    r = ai_tools.get_my_stats(user_id=USER_ME, tenant_id=TENANT)
    return r['data_scope'] == 'self' and r['source'] == 'get_my_stats'


def t_my_stats_none_user_id_returns_structured_error_no_query():
    """user_id=None must return an error immediately, never run a query
    (which would silently match zero rows and misreport as '0 papers')."""
    with patch.object(connection, 'cursor', side_effect=AssertionError('must not query the DB')):
        r = ai_tools.get_my_stats(user_id=None, tenant_id=TENANT)
    return r.get('error') == 'no signed-in user to look up' and r['data_scope'] == 'self'


# --------------------------------------------------------------------------
# find_researcher's new q1_papers field
# --------------------------------------------------------------------------

def t_find_researcher_q1_papers():
    r = ai_tools.find_researcher('Me Testuser', tenant_id=TENANT)
    return bool(r['researchers']) and r['researchers'][0]['q1_papers'] == 1 and r['researchers'][0]['papers'] == 5


# --------------------------------------------------------------------------
# get_overview_stats / get_publication_trend department_id fence ->
# attribution-aware (department_for_paper), matching get_department_stats.
# --------------------------------------------------------------------------

def t_overview_stats_predecessor_gets_pre_year_paper():
    r = ai_tools.get_overview_stats(department_id=CS, tenant_id=TENANT)
    return r['papers'] == 1  # PAPER_PRE, attributed to CS


def t_overview_stats_current_dept_loses_pre_year_paper():
    r = ai_tools.get_overview_stats(department_id=SE, tenant_id=TENANT)
    return r['papers'] == 1  # PAPER_POST only - PAPER_PRE no longer counted here


def t_publication_trend_predecessor_gets_pre_year_paper():
    r = ai_tools.get_publication_trend(num_years=10, department_id=CS, tenant_id=TENANT)
    by_year = {row['year']: row['papers'] for row in r['by_year']}
    return by_year.get(2020) == 1 and by_year.get(2025, 0) == 0


def t_publication_trend_current_dept_loses_pre_year_paper():
    r = ai_tools.get_publication_trend(num_years=10, department_id=SE, tenant_id=TENANT)
    by_year = {row['year']: row['papers'] for row in r['by_year']}
    return by_year.get(2020, 0) == 0 and by_year.get(2025) == 1


# --------------------------------------------------------------------------
# views.py overview() HoD dashboard strip (2026-12-06 decision): kpi_sql/
# cit_sql -> COUNTING via department_for_paper() (must match the Departments
# page / get_department_stats); pend_sql/top_papers_sql -> ACCESS, left on
# current Works_In membership (a HoD must still see/act on every paper
# their current team can claim, regardless of attribution).
# --------------------------------------------------------------------------

def _make_hod_request(user_id, tenant_id):
    """overview() is a DRF @api_view, so it needs a real
    django.http.HttpRequest (DRF asserts the type) -- RequestFactory builds
    one with no auth/network involved; request.user is set directly on it
    (no Authorization header means every DRF authenticator declines, so DRF
    falls back to the plain Django request.user we set here), same pattern
    as test_tenant_isolation.py's ReconciliationTenantFenceTests."""
    req = RequestFactory().get('/api/stats/overview/')
    req.user = SimpleNamespace(
        user_id=user_id, tenant_id=tenant_id,
        is_authenticated=True, is_active=True,
        has_litrix_perm=lambda code: code == 'view_dept_researchers',
    )
    req._dont_enforce_csrf_checks = True
    return req


def t_overview_kpi_strip_matches_departments_page_for_se_head():
    req = _make_hod_request(USER_SE, TENANT)
    resp = views.overview(req)
    truth = ai_tools.get_department_stats(department_id=SE, tenant_id=TENANT)['departments'][0]['papers']
    return resp.data['totals']['papers'] == truth == 1  # PAPER_POST only, same as the Departments page


def t_overview_top_papers_still_shows_pre_year_member_paper():
    req = _make_hod_request(USER_SE, TENANT)
    resp = views.overview(req)
    ids = {p['paper_id'] for p in resp.data['top_papers']}
    return PAPER_PRE in ids  # ACCESS unchanged - current SE member's pre-2024 paper still visible


def t_overview_pending_review_still_counts_pre_year_member_paper():
    req = _make_hod_request(USER_SE, TENANT)
    resp = views.overview(req)
    return resp.data['totals']['pending_review'] == 1  # PAPER_PRE_PENDING, ACCESS unchanged


# --------------------------------------------------------------------------
# get_public_institution_totals
# --------------------------------------------------------------------------

def t_public_institution_totals_active():
    r = ai_tools.get_public_institution_totals(tenant_id=TENANT)
    truth = public_views._compute_kpis(TENANT, r['year'])
    return (r['available'] is True
            and r['kpi_13_percent_faculty_published'] == truth['kpi_13_percent_faculty_published']
            and r['kpi_15_avg_citations_per_publication'] == truth['kpi_15_avg_citations_per_publication'])


def t_public_institution_totals_inactive():
    r = ai_tools.get_public_institution_totals(tenant_id=INACTIVE_TENANT)
    return r['available'] is False and 'reason' in r


# --------------------------------------------------------------------------
# ai_views._caller_identity - name+role only, never the email fallback
# --------------------------------------------------------------------------

def _fake_user(scholar_display_name=None, first_name=None, last_name=None,
               email='someone@example.com', role='Researcher'):
    return SimpleNamespace(
        scholar_display_name=scholar_display_name,
        first_name=first_name, last_name=last_name, email=email,
        get_role=lambda: role,
    )


def t_caller_identity_scholar_name():
    u = _fake_user(scholar_display_name='Hani A. Harb', role='Researcher')
    return ai_views._caller_identity(u) == 'Hani A. Harb (Researcher)'


def t_caller_identity_first_last_fallback():
    u = _fake_user(first_name='Sara', last_name='Alqahtani', role='HoD')
    return ai_views._caller_identity(u) == 'Sara Alqahtani (HoD)'


def t_caller_identity_never_leaks_email():
    u = _fake_user(email='someone@example.com', role='Researcher')
    result = ai_views._caller_identity(u)
    return result == 'Researcher' and 'someone@example.com' not in (result or '')


def t_caller_identity_arabic_name_not_used():
    u = _fake_user(first_name='أحمد', last_name='فهد', role='Researcher')
    result = ai_views._caller_identity(u)
    return result == 'Researcher'  # non-ascii name skipped, same guard as get_full_name()


def t_caller_identity_no_role_no_name():
    u = _fake_user(role=None)
    return ai_views._caller_identity(u) is None


def t_system_prompt_identity_note_always_present_without_identity():
    """Even when _caller_identity() resolves to None (no name, no role),
    the system prompt must still state an identity line AND the
    I/my/me -> get_my_stats mapping - that mapping holds for every
    signed-in user regardless of what's displayable about them."""
    prompt = ai_views._system_prompt('none', identity=None)
    return 'signed-in user' in prompt and 'get_my_stats' in prompt and "'I'/'my'/'me'" in prompt


def t_system_prompt_identity_note_present_with_identity():
    prompt = ai_views._system_prompt('all', identity='Hani A. Harb (Researcher)')
    return 'Hani A. Harb (Researcher)' in prompt and 'get_my_stats' in prompt


# --------------------------------------------------------------------------
# _tool_schema visibility buckets
# --------------------------------------------------------------------------

def t_tool_schema_none_has_self_and_public_totals():
    names = {t['function']['name'] for t in ai_views._tool_schema('none')}
    return 'get_my_stats' in names and 'get_public_institution_totals' in names and 'get_overview_stats' not in names


def t_tool_schema_dept_has_self_not_public_totals():
    names = {t['function']['name'] for t in ai_views._tool_schema('dept')}
    return ('get_my_stats' in names and 'get_public_institution_totals' not in names
            and 'get_overview_stats' in names and 'compare_departments' not in names)


def t_tool_schema_all_has_self_not_public_totals():
    names = {t['function']['name'] for t in ai_views._tool_schema('all')}
    return 'get_my_stats' in names and 'get_public_institution_totals' not in names and 'compare_departments' in names


# --------------------------------------------------------------------------
# _run_tool_call - user_id is forcibly injected for get_my_stats, a
# hallucinated model-supplied user_id must never win.
# --------------------------------------------------------------------------

def t_run_tool_call_ignores_model_supplied_user_id():
    call = {'function': {'name': 'get_my_stats', 'arguments': json.dumps({'user_id': 999999999})}}
    result = ai_views._run_tool_call(call, tenant_id=TENANT, user_id=USER_ME)
    return result['papers'] == 5  # USER_ME's real count, not whatever user 999999999 would have


def main():
    with transaction.atomic():
        with connection.cursor() as cur:
            seed(cur)

        _run('my_stats_papers_and_venue_split', t_my_stats_papers_and_venue_split)
        _run('my_stats_q1', t_my_stats_q1)
        _run('my_stats_citations_from_researcher_graph', t_my_stats_citations_from_researcher_graph)
        _run('my_stats_h_index', t_my_stats_h_index)
        _run('my_stats_by_year_sums_to_papers', t_my_stats_by_year_sums_to_papers)
        _run('my_stats_pending_verification', t_my_stats_pending_verification)
        _run('my_stats_tenant_isolation', t_my_stats_tenant_isolation)
        _run('my_stats_data_scope_self', t_my_stats_data_scope_self)
        _run('my_stats_none_user_id_returns_structured_error_no_query',
             t_my_stats_none_user_id_returns_structured_error_no_query)
        _run('find_researcher_q1_papers', t_find_researcher_q1_papers)
        _run('overview_stats_predecessor_gets_pre_year_paper', t_overview_stats_predecessor_gets_pre_year_paper)
        _run('overview_stats_current_dept_loses_pre_year_paper', t_overview_stats_current_dept_loses_pre_year_paper)
        _run('publication_trend_predecessor_gets_pre_year_paper', t_publication_trend_predecessor_gets_pre_year_paper)
        _run('publication_trend_current_dept_loses_pre_year_paper', t_publication_trend_current_dept_loses_pre_year_paper)
        _run('overview_kpi_strip_matches_departments_page_for_se_head',
             t_overview_kpi_strip_matches_departments_page_for_se_head)
        _run('overview_top_papers_still_shows_pre_year_member_paper',
             t_overview_top_papers_still_shows_pre_year_member_paper)
        _run('overview_pending_review_still_counts_pre_year_member_paper',
             t_overview_pending_review_still_counts_pre_year_member_paper)
        _run('public_institution_totals_active', t_public_institution_totals_active)
        _run('public_institution_totals_inactive', t_public_institution_totals_inactive)
        _run('caller_identity_scholar_name', t_caller_identity_scholar_name)
        _run('caller_identity_first_last_fallback', t_caller_identity_first_last_fallback)
        _run('caller_identity_never_leaks_email', t_caller_identity_never_leaks_email)
        _run('caller_identity_arabic_name_not_used', t_caller_identity_arabic_name_not_used)
        _run('caller_identity_no_role_no_name', t_caller_identity_no_role_no_name)
        _run('system_prompt_identity_note_always_present_without_identity',
             t_system_prompt_identity_note_always_present_without_identity)
        _run('system_prompt_identity_note_present_with_identity', t_system_prompt_identity_note_present_with_identity)
        _run('tool_schema_none_has_self_and_public_totals', t_tool_schema_none_has_self_and_public_totals)
        _run('tool_schema_dept_has_self_not_public_totals', t_tool_schema_dept_has_self_not_public_totals)
        _run('tool_schema_all_has_self_not_public_totals', t_tool_schema_all_has_self_not_public_totals)
        _run('run_tool_call_ignores_model_supplied_user_id', t_run_tool_call_ignores_model_supplied_user_id)

        transaction.set_rollback(True)

    print('\n=== RESULTS ===')
    for name, ok in RESULTS.items():
        print(f"  {'PASS' if ok else 'FAIL'}: {name}")

    if all(RESULTS.values()):
        print('\nVERDICT: AI CHAT SCOPE FIX -- ALL TESTS PASSED')
        sys.exit(0)
    else:
        print('\nVERDICT: AI CHAT SCOPE FIX -- FAILURES PRESENT')
        sys.exit(1)


if __name__ == '__main__':
    main()
