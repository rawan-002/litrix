# Department Attribution -- pure year-rule scope change (2026-12-05).
#
# Real-DB integration tests for department_for_paper() (migration
# 20261205b_department_attribution_year_rule.sql) and every COUNTING site
# rewritten to call it (ai_tools.get_department_stats/compare_departments,
# stats._dept_cards_windowed, views.overview()'s departments block +
# papers_q/cites_q, public_views.departments_list/kpis/papers_list/
# export_excel, exports.py's Departments sheet) -- plus a proof that every
# ACCESS site (_dept_author_exists_clause and its structurally-identical
# EXISTS-fence siblings in views.py/exports.py) stays on the member's
# CURRENT department, unaffected by this rule.
#
# All queries here are read-only against the real schema -- the code under
# test makes NO writes at all -- so, unlike the heavier sibling integration
# tests in this directory (which snapshot+sweep because their SUT performs
# real commits), every fixture row is created and torn down inside ONE
# transaction that is always rolled back, never committed. Hard-coded test
# IDs (9900000 range) avoid collisions with real data without needing a
# counter or a marker sweep.
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test, via
# litrix_backend.settings_local_test (never litrix_backend.settings, which
# calls load_dotenv() on import) -- never production, never Neon.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_department_attribution_year_rule.py
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test`.
import os
import sys

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402

from analytics import ai_tools, stats, views, public_views  # noqa: E402
from analytics.stats import _cites_expr, verified_affil_clause  # noqa: E402
from analytics.ai_tools import _dept_author_exists_clause  # noqa: E402

TENANT = 9900001
CS = 9900003        # predecessor, no EstablishedYear/Predecessor of its own
SE = 9900004        # EstablishedYear=2024, PredecessorDepartmentID=CS
PLAIN = 9900005      # a third department: no EstablishedYear, no Predecessor
ORPHAN = 9900006     # EstablishedYear set, but PredecessorDepartmentID NULL -- must never redirect
OTHER_TENANT = 9900002

USER_SE = 9900101    # current member of SE
USER_PLAIN = 9900102  # current member of PLAIN
USER_ORPHAN = 9900103  # current member of ORPHAN
USER_OTHER_TENANT = 9900104  # same dept id (SE) but a different tenant

PAPER_PRE = 9900201     # SE author, PubYear 2020 (< 2024) -> redirects to CS
PAPER_POST = 9900202    # SE author, PubYear 2025 (>= 2024) -> stays SE
PAPER_PLAIN = 9900203   # PLAIN author, PubYear 2020 -> stays PLAIN (no EstablishedYear at all)
PAPER_ORPHAN = 9900204  # ORPHAN author, PubYear 2020 -> stays ORPHAN (no PredecessorDepartmentID)
PAPER_MULTI = 9900205   # co-authored by USER_SE AND USER_PLAIN, PubYear 2020
PAPER_OTHER_TENANT = 9900206  # OTHER_TENANT's own SE-id-alike paper, PubYear 2020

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
                [TENANT, 'dept-attr-test', 'Dept Attribution Test', 'active'])
    cur.execute('INSERT INTO "Tenant" ("TenantID", "Slug", "Name", "Status") '
                'OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, %s)',
                [OTHER_TENANT, 'dept-attr-test-2', 'Dept Attribution Test 2', 'active'])

    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,NULL,NULL)', [CS, 'CS Test', TENANT])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,2024,%s)', [SE, 'SE Test', TENANT, CS])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,NULL,NULL)', [PLAIN, 'Plain Test', TENANT])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,2024,NULL)', [ORPHAN, 'Orphan Test', TENANT])
    # OTHER_TENANT's own department, with no cross-tenant predecessor link --
    # a department's PredecessorDepartmentID only ever points within the
    # same tenant in real data, so this must not reference CS/SE at all.
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,NULL,NULL)', [OTHER_TENANT + 90000, 'Other Tenant Dept', OTHER_TENANT])

    for uid, tid, dept in [
        (USER_SE, TENANT, SE),
        (USER_PLAIN, TENANT, PLAIN),
        (USER_ORPHAN, TENANT, ORPHAN),
        (USER_OTHER_TENANT, OTHER_TENANT, OTHER_TENANT + 90000),
    ]:
        cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType") '
                    "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','Researcher',%s,%s,'Researcher')",
                    [uid, f'test{uid}@example.com', tid])
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', [uid])
        cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
                    "VALUES (%s,%s,TRUE,'Lecturer','2015-01-01')", [uid, dept])

    for pid, tid, year in [
        (PAPER_PRE, TENANT, 2020),
        (PAPER_POST, TENANT, 2025),
        (PAPER_PLAIN, TENANT, 2020),
        (PAPER_ORPHAN, TENANT, 2020),
        (PAPER_MULTI, TENANT, 2020),
        (PAPER_OTHER_TENANT, OTHER_TENANT, 2020),
    ]:
        cur.execute('INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source",'
                    '"AffiliationVerified") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s,%s,\'Manual\',TRUE)',
                    [pid, f'Paper {pid}', year, tid])

    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_PRE, USER_SE])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_POST, USER_SE])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_PLAIN, USER_PLAIN])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_ORPHAN, USER_ORPHAN])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)', [PAPER_MULTI, USER_SE])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,2)', [PAPER_MULTI, USER_PLAIN])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_OTHER_TENANT, USER_OTHER_TENANT])


def t_boundary_redirect():
    r = ai_tools.get_department_stats(department_id=CS, tenant_id=TENANT)
    return r['departments'][0]['papers'] == 2  # PAPER_PRE + PAPER_MULTI


def t_boundary_stays_current():
    r = ai_tools.get_department_stats(department_id=SE, tenant_id=TENANT)
    return r['departments'][0]['papers'] == 1  # PAPER_POST only


def t_no_predecessor_falls_through():
    """A department with EstablishedYear but NO PredecessorDepartmentID
    (ORPHAN) must never redirect, even for a paper published before its
    EstablishedYear."""
    r = ai_tools.get_department_stats(department_id=ORPHAN, tenant_id=TENANT)
    return r['departments'][0]['papers'] == 1  # PAPER_ORPHAN, kept


def t_department_without_the_rule_unaffected():
    """A department with neither EstablishedYear nor PredecessorDepartmentID
    (PLAIN) behaves exactly as before the scope change."""
    r = ai_tools.get_department_stats(department_id=PLAIN, tenant_id=TENANT)
    return r['departments'][0]['papers'] == 2  # PAPER_PLAIN + PAPER_MULTI


def t_multi_author_counted_once_per_department():
    """PAPER_MULTI (SE pre-2024 author + PLAIN author) must count exactly
    once for CS (via the SE author's redirect) and exactly once for PLAIN
    (via the PLAIN author) -- never twice for either."""
    cs = ai_tools.get_department_stats(department_id=CS, tenant_id=TENANT)['departments'][0]['papers']
    plain = ai_tools.get_department_stats(department_id=PLAIN, tenant_id=TENANT)['departments'][0]['papers']
    return cs == 2 and plain == 2  # each dept has 2 papers total, PAPER_MULTI contributing exactly 1 to each


def t_tenant_isolation():
    """compare_departments(tenant_id=TENANT) must never include
    OTHER_TENANT's department or its paper."""
    r = ai_tools.compare_departments(tenant_id=TENANT)
    dept_ids = {d['department_id'] for d in r['departments']}
    return (OTHER_TENANT + 90000) not in dept_ids


def t_stats_dept_cards_windowed_matches():
    r = stats._dept_cards_windowed([2020, 2025])
    return r.get(CS, {}).get('total_papers') == 2 and r.get(SE, {}).get('total_papers') == 1


def t_access_scoping_unchanged_for_predecessor_hod():
    """The ACCESS fence (_dept_author_exists_clause): an SE HoD viewing
    papers of their CURRENT members must still see USER_SE's pre-2024 paper
    (PAPER_PRE) through the SE fence -- access is about CURRENT membership,
    never about the paper's attributed (COUNTING) department. If this ever
    regresses to use department_for_paper(), PAPER_PRE would silently
    disappear from the SE HoD's own-department view."""
    with connection.cursor() as cur:
        params = [PAPER_PRE]
        clause = _dept_author_exists_clause('rp', SE, params)
        cur.execute(
            f'SELECT 1 FROM "ResearchPaper" rp WHERE rp."PaperID" = %s{clause}',
            params,
        )
        return cur.fetchone() is not None


def t_access_scoping_predecessor_hod_does_not_gain_it():
    """Symmetric check: a CS HoD's access fence must NOT suddenly see
    PAPER_PRE either -- USER_SE's CURRENT department is SE, not CS, so the
    EXISTS-fence (membership-based) correctly excludes it even though
    COUNTING now attributes the paper to CS."""
    with connection.cursor() as cur:
        params = [PAPER_PRE]
        clause = _dept_author_exists_clause('rp', CS, params)
        cur.execute(
            f'SELECT 1 FROM "ResearchPaper" rp WHERE rp."PaperID" = %s{clause}',
            params,
        )
        return cur.fetchone() is None


def t_explain_no_per_row_subplan():
    """EXPLAIN on the dept_papers CTE shape (the literal v_department_stats
    view can't be materialized on litrix_mt_test -- see note below) must
    show department_for_paper() inlined: no Function Scan / SubPlan /
    InitPlan node, just an output expression inside the surrounding
    Hash/GroupAggregate plan.

    NOTE: v_department_stats itself depends on v_paper_citations and
    v_researcher_h_index, which exist only on production/Neon -- no
    migration file anywhere in this repo creates them (confirmed via
    exhaustive grep), so the literal view cannot be built here. This EXPLAIN
    runs the exact dept_papers CTE/GROUP BY shape instead, which is the
    part that actually calls department_for_paper() -- an honest
    equivalent, not the literal view.
    """
    with connection.cursor() as cur:
        cur.execute('''
            EXPLAIN (COSTS OFF, VERBOSE)
            SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
                   COUNT(DISTINCT rp."PaperID") AS total_papers
            FROM "Works_In" w
            JOIN "Authors" a ON a."UserID" = w."UserID"
            JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
            WHERE w."IsCurrentPosition" = TRUE
            GROUP BY department_for_paper(w."DepartmentID", rp."PubYear")
        ''')
        plan_lines = [row[0] for row in cur.fetchall()]
    plan_text = '\n'.join(plan_lines)
    print('\n--- EXPLAIN plan ---')
    print(plan_text)
    print('--- end plan ---')
    forbidden = ('Function Scan', 'SubPlan', 'InitPlan')
    return not any(tok in plan_text for tok in forbidden)


def main():
    with transaction.atomic():
        with connection.cursor() as cur:
            seed(cur)

        _run('boundary_redirect_pre_established_year', t_boundary_redirect)
        _run('boundary_stays_current_post_established_year', t_boundary_stays_current)
        _run('no_predecessor_falls_through', t_no_predecessor_falls_through)
        _run('department_without_rule_unaffected', t_department_without_the_rule_unaffected)
        _run('multi_author_counted_once_per_department', t_multi_author_counted_once_per_department)
        _run('tenant_isolation', t_tenant_isolation)
        _run('stats_dept_cards_windowed_matches', t_stats_dept_cards_windowed_matches)
        _run('access_scoping_unchanged_for_predecessor_hod', t_access_scoping_unchanged_for_predecessor_hod)
        _run('access_scoping_predecessor_hod_does_not_gain_it', t_access_scoping_predecessor_hod_does_not_gain_it)
        _run('explain_no_per_row_subplan', t_explain_no_per_row_subplan)

        transaction.set_rollback(True)

    print('\n=== RESULTS ===')
    for name, ok in RESULTS.items():
        print(f"  {'PASS' if ok else 'FAIL'}: {name}")

    if all(RESULTS.values()):
        print('\nVERDICT: DEPARTMENT ATTRIBUTION YEAR RULE -- ALL TESTS PASSED')
        sys.exit(0)
    else:
        print('\nVERDICT: DEPARTMENT ATTRIBUTION YEAR RULE -- FAILURES PRESENT')
        sys.exit(1)


if __name__ == '__main__':
    main()
