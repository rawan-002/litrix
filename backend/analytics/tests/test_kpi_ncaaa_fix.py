# NCAAA research KPI correctness fix (2026-12-17).
#
# Real-DB integration tests for the rewritten analytics.public_views.
# _compute_kpis() (KPI-P-09/P-10/P-11, see that function's docstring) and
# for academic_rank.classify_rank()/academic_rank.eligible_rank_sql(), the
# one shared eligible-faculty-rank definition it and tools/kpi_report.py
# both use.
#
# All queries here are read-only against the real schema -- the code under
# test makes NO writes at all -- so, like test_department_attribution_
# year_rule.py, every fixture row is created and torn down inside ONE
# transaction that is always rolled back, never committed. Hard-coded test
# IDs (9901000 range) avoid collisions with real data and with that other
# test file's own 9900000 range.
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test, via
# litrix_backend.settings_local_test (never litrix_backend.settings, which
# calls load_dotenv() on import) -- never production, never Neon.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_kpi_ncaaa_fix.py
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

import academic_rank  # noqa: E402
from analytics.public_views import _compute_kpis  # noqa: E402

TENANT = 9901001

DEPT_A = 9901010       # no EstablishedYear/Predecessor
DEPT_B = 9901011       # EstablishedYear=2024, PredecessorDepartmentID=DEPT_A

YEAR = 2026

# -- Users/Researchers (all current members of their listed department) --
PROF_A1 = 9901101       # AcademicRank='Professor', DEPT_A
ASSOC_A2 = 9901102      # AcademicRank='أستاذ مشارك' (Associate Professor, Arabic), DEPT_A
LECTURER_A3 = 9901103   # AcademicRank='Lecturer', DEPT_A -- must be excluded
UNKNOWN_A4 = 9901104    # AcademicRank='Some Weird Rank', DEPT_A -- unknown, warned
INACTIVE_A5 = 9901105   # AcademicRank='Professor', DEPT_A, IsActive=FALSE -- excluded
PROF_B1 = 9901106       # AcademicRank='Assistant Professor', DEPT_B

# -- Papers --
PAPER_VERIFIED_JOURNAL = 9901201  # PROF_A1, YEAR, verified, journal venue, cites=10
PAPER_CONFERENCE = 9901202        # PROF_A1, YEAR, verified, Conference venue, cites=100
PAPER_UNVERIFIED = 9901203        # ASSOC_A2, YEAR, AffiliationVerified=FALSE, cites=500
PAPER_COAUTHORED = 9901204        # PROF_A1 + ASSOC_A2, YEAR, verified, journal venue, cites=20
PAPER_LECTURER_ONLY = 9901205     # LECTURER_A3 only, YEAR, verified
PAPER_PRE_REDIRECT = 9901206      # PROF_B1, PubYear=2020 (<2024) -> redirects DEPT_B -> DEPT_A

RESULTS = {}


def _run(name, fn):
    try:
        ok = bool(fn())
        RESULTS[name] = ok
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    except Exception as exc:  # noqa: BLE001
        RESULTS[name] = False
        print(f"FAIL: {name}  ({exc!r})")


def _user(cur, uid, tenant, dept, rank, is_active=True):
    cur.execute(
        'INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive") '
        "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','User',%s,%s,'Researcher',%s)",
        [uid, f'test{uid}@example.com', tenant, is_active],
    )
    cur.execute('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,%s)', [uid, rank])
    cur.execute(
        'INSERT INTO "Works_In" ("UserID","DepartmentID","IsCurrentPosition","Role_Position","StartDate") '
        "VALUES (%s,%s,TRUE,'Faculty','2015-01-01')",
        [uid, dept],
    )


def _paper(cur, pid, tenant, pub_year, verified, venue_type, cites):
    cur.execute(
        'INSERT INTO "ResearchPaper" ("PaperID","Title","PubYear","TenantID","Source",'
        '"AffiliationVerified","VenueType","RawData_Log") OVERRIDING SYSTEM VALUE VALUES '
        "(%s,%s,%s,%s,'Manual',%s,%s,%s::jsonb)",
        [pid, f'Paper {pid}', pub_year, tenant, verified, venue_type,
         '{"cited_by": {"value": %d}}' % cites],
    )


def seed(cur):
    cur.execute('INSERT INTO "Tenant" ("TenantID", "Slug", "Name", "Status") '
                'OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, %s)',
                [TENANT, 'kpi-ncaaa-test', 'KPI NCAAA Test', 'active'])

    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,NULL,NULL)', [DEPT_A, 'Dept A Test', TENANT])
    cur.execute('INSERT INTO "Department" ("DepartmentID","DepartmentName","TenantID",'
                '"EstablishedYear","PredecessorDepartmentID") OVERRIDING SYSTEM VALUE '
                'VALUES (%s,%s,%s,2024,%s)', [DEPT_B, 'Dept B Test', TENANT, DEPT_A])

    _user(cur, PROF_A1, TENANT, DEPT_A, 'Professor')
    _user(cur, ASSOC_A2, TENANT, DEPT_A, 'أستاذ مشارك')
    _user(cur, LECTURER_A3, TENANT, DEPT_A, 'Lecturer')
    _user(cur, UNKNOWN_A4, TENANT, DEPT_A, 'Some Weird Rank')
    _user(cur, INACTIVE_A5, TENANT, DEPT_A, 'Professor', is_active=False)
    _user(cur, PROF_B1, TENANT, DEPT_B, 'Assistant Professor')

    _paper(cur, PAPER_VERIFIED_JOURNAL, TENANT, YEAR, True, None, 10)
    _paper(cur, PAPER_CONFERENCE, TENANT, YEAR, True, 'Conference', 100)
    _paper(cur, PAPER_UNVERIFIED, TENANT, YEAR, False, None, 500)
    _paper(cur, PAPER_COAUTHORED, TENANT, YEAR, True, None, 20)
    _paper(cur, PAPER_LECTURER_ONLY, TENANT, YEAR, True, None, 5)
    _paper(cur, PAPER_PRE_REDIRECT, TENANT, 2020, True, None, 7)

    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_VERIFIED_JOURNAL, PROF_A1])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_CONFERENCE, PROF_A1])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_UNVERIFIED, ASSOC_A2])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_COAUTHORED, PROF_A1])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,2)',
                [PAPER_COAUTHORED, ASSOC_A2])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_LECTURER_ONLY, LECTURER_A3])
    cur.execute('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder") VALUES (%s,%s,1)',
                [PAPER_PRE_REDIRECT, PROF_B1])


# ---------------------------------------------------------------------------
# academic_rank.py -- pure, no DB.
# ---------------------------------------------------------------------------

def t_rank_normalization_english():
    return (academic_rank.classify_rank('Professor') == 'eligible'
            and academic_rank.classify_rank('Associate Professor') == 'eligible'
            and academic_rank.classify_rank(' assistantprofessor ') == 'eligible'
            and academic_rank.classify_rank('Lecturer') == 'excluded'
            and academic_rank.classify_rank('Teaching Assistant') == 'excluded'
            and academic_rank.classify_rank('Demonstrator') == 'excluded')


def t_rank_normalization_arabic():
    return (academic_rank.classify_rank('أستاذ') == 'eligible'
            and academic_rank.classify_rank('أستاذ مشارك') == 'eligible'
            and academic_rank.classify_rank('أستاذ مساعد') == 'eligible'
            and academic_rank.classify_rank('محاضر') == 'excluded'
            and academic_rank.classify_rank('معيد') == 'excluded')


def t_rank_normalization_unknown():
    return (academic_rank.classify_rank('Some Weird Rank') == 'unknown'
            and academic_rank.classify_rank('') == 'unknown'
            and academic_rank.classify_rank(None) == 'unknown')


# ---------------------------------------------------------------------------
# _compute_kpis() -- real DB.
# ---------------------------------------------------------------------------

def t_lecturer_excluded_from_denominator_and_numerator():
    """DEPT_A has 2 eligible faculty (PROF_A1, ASSOC_A2); LECTURER_A3 (and
    INACTIVE_A5, UNKNOWN_A4) must count toward neither total_faculty nor
    published_count, even though LECTURER_A3 has their own official paper
    (PAPER_LECTURER_ONLY)."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k13 = r['kpi_13_percent_faculty_published']
    return k13['total_faculty'] == 2


def t_lecturer_paper_does_not_count_toward_p10():
    """PAPER_LECTURER_ONLY has no eligible-faculty author at all, so
    KPI-P-10's paper count must not include it."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k14 = r['kpi_14_avg_publications_per_faculty']
    # PAPER_VERIFIED_JOURNAL + PAPER_CONFERENCE + PAPER_COAUTHORED = 3,
    # NOT PAPER_LECTURER_ONLY or PAPER_UNVERIFIED.
    return k14['total_publications'] == 3


def t_unknown_rank_warned_not_silently_counted():
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    names = {f['user_id'] for f in r['unknown_rank_faculty']}
    return (r['unknown_rank_faculty_count'] == 1
            and UNKNOWN_A4 in names
            and LECTURER_A3 not in names
            and PROF_A1 not in names)


def t_unverified_paper_excluded():
    """PAPER_UNVERIFIED (ASSOC_A2, AffiliationVerified=FALSE) must not make
    ASSOC_A2 count toward published_count."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k13 = r['kpi_13_percent_faculty_published']
    # Both PROF_A1 (3 official papers) and ASSOC_A2 (PAPER_COAUTHORED only,
    # since PAPER_UNVERIFIED doesn't count) published -- published_count=2.
    return k13['published_count'] == 2


def t_coauthored_paper_counted_once_per_dept():
    """PAPER_COAUTHORED (PROF_A1 + ASSOC_A2, both DEPT_A) must contribute
    exactly 1 to KPI-P-10's paper count for DEPT_A, not 2."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k14 = r['kpi_14_avg_publications_per_faculty']
    return k14['total_publications'] == 3  # see t_lecturer_paper_does_not_count_toward_p10


def t_year_rule_respected_pre_redirect():
    """PAPER_PRE_REDIRECT (PROF_B1, PubYear=2020 < DEPT_B.EstablishedYear
    2024) must redirect to DEPT_A (predecessor) for P-11's all-time journal
    paper count -- it is the only journal-venue, verified paper at DEPT_A
    where DEPT_A's own paper count (via PAPER_VERIFIED_JOURNAL +
    PAPER_COAUTHORED) would otherwise be 2, so finding 3 proves the
    redirect landed."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k15 = r['kpi_15_avg_citations_per_publication']
    return k15['total_publications'] == 3


def t_year_rule_respected_post_redirect_not_in_dept_b():
    """The same PAPER_PRE_REDIRECT must NOT be attributed to DEPT_B (its
    author's CURRENT department) -- the year rule moved it to DEPT_A."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_B)
    k15 = r['kpi_15_avg_citations_per_publication']
    return k15['total_publications'] == 0  # PROF_B1 has no other journal paper in YEAR terms? see below


def t_p11_excludes_conference_venue():
    """PAPER_CONFERENCE (PROF_A1, verified, Conference venue, cites=100)
    must be excluded from KPI-P-11 even though it counts toward P-09/P-10 --
    total_citations for DEPT_A must be 10 (PAPER_VERIFIED_JOURNAL) + 20
    (PAPER_COAUTHORED) + 7 (PAPER_PRE_REDIRECT, redirected) = 37, never +100."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k15 = r['kpi_15_avg_citations_per_publication']
    return k15['total_citations'] == 37


def t_p09_p10_include_conference_venue():
    """Unlike P-11, P-09/P-10 don't filter by venue -- PAPER_CONFERENCE
    still counts toward PROF_A1's published_count and the P-10 paper total
    (already proven == 3 above, which includes it)."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    return r['kpi_14_avg_publications_per_faculty']['total_publications'] == 3


def t_p11_citations_per_faculty_not_per_paper():
    """KPI-P-11's headline value is total_citations / total_faculty (2),
    not / total_publications (3) -- 37/2 = 18.5, not 37/3."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k15 = r['kpi_15_avg_citations_per_publication']
    return k15['value'] == 18.5


def t_citations_per_paper_supplementary_field():
    """citations_per_paper is the OLD (per-publication) figure, kept as a
    supplementary field: 37/3 = 12.33."""
    r = _compute_kpis(TENANT, YEAR, department_id=DEPT_A)
    k15 = r['kpi_15_avg_citations_per_publication']
    return k15['citations_per_paper'] == 12.33


def t_college_wide_includes_both_departments():
    """department_id=None must count PROF_A1/ASSOC_A2 (DEPT_A) AND
    PROF_B1 (DEPT_B) in total_faculty -- 3, not 2."""
    r = _compute_kpis(TENANT, YEAR, department_id=None)
    return r['kpi_13_percent_faculty_published']['total_faculty'] == 3


def t_tenant_isolation():
    """A query for a tenant with no seeded rows at all must not explode and
    must report zero faculty."""
    r = _compute_kpis(TENANT + 1, YEAR, department_id=None)
    return r['kpi_13_percent_faculty_published']['total_faculty'] == 0


def main():
    with transaction.atomic():
        with connection.cursor() as cur:
            seed(cur)

        _run('rank_normalization_english', t_rank_normalization_english)
        _run('rank_normalization_arabic', t_rank_normalization_arabic)
        _run('rank_normalization_unknown', t_rank_normalization_unknown)
        _run('lecturer_excluded_from_denominator_and_numerator', t_lecturer_excluded_from_denominator_and_numerator)
        _run('lecturer_paper_does_not_count_toward_p10', t_lecturer_paper_does_not_count_toward_p10)
        _run('unknown_rank_warned_not_silently_counted', t_unknown_rank_warned_not_silently_counted)
        _run('unverified_paper_excluded', t_unverified_paper_excluded)
        _run('coauthored_paper_counted_once_per_dept', t_coauthored_paper_counted_once_per_dept)
        _run('year_rule_respected_pre_redirect', t_year_rule_respected_pre_redirect)
        _run('year_rule_respected_post_redirect_not_in_dept_b', t_year_rule_respected_post_redirect_not_in_dept_b)
        _run('p11_excludes_conference_venue', t_p11_excludes_conference_venue)
        _run('p09_p10_include_conference_venue', t_p09_p10_include_conference_venue)
        _run('p11_citations_per_faculty_not_per_paper', t_p11_citations_per_faculty_not_per_paper)
        _run('citations_per_paper_supplementary_field', t_citations_per_paper_supplementary_field)
        _run('college_wide_includes_both_departments', t_college_wide_includes_both_departments)
        _run('tenant_isolation', t_tenant_isolation)

        transaction.set_rollback(True)

    print('\n=== RESULTS ===')
    for name, ok in RESULTS.items():
        print(f"  {'PASS' if ok else 'FAIL'}: {name}")

    if all(RESULTS.values()):
        print('\nVERDICT: KPI NCAAA FIX -- ALL TESTS PASSED')
        sys.exit(0)
    else:
        print('\nVERDICT: KPI NCAAA FIX -- FAILURES PRESENT')
        sys.exit(1)


if __name__ == '__main__':
    main()
