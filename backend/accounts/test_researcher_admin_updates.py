# Real-DB integration tests for researcher-admin-updates (2026-12-21/22):
# accounts/views.py's transfer_user_department(), update_researcher_rank(),
# and _delete_user()'s existing papers>0 -> _unregister_user() branch (via
# update_user()'s DELETE routing) -- unchanged by this feature, covered
# here only to confirm transfer/rank didn't regress it.
#
# Same convention as analytics/tests/test_kpi_ncaaa_fix.py: every fixture
# row is created and the whole run rolled back inside ONE
# transaction.atomic(), never committed -- even though the views under
# test do real writes (each in its own nested atomic(), which becomes a
# savepoint inside the outer one). Views are called directly (same
# approach as accounts/test_sync_views_auto_verify.py's
# TriggerSyncRunTokenTests) via a RequestFactory request + a fake
# request.user, bypassing URL routing/JWT auth -- those are exercised by
# just being plain Django/DRF wiring, not by this file.
#
# Hard requirement: connects ONLY to ::1:5433/litrix_mt_test, via
# litrix_backend.settings_local_test -- never production, never Neon.
#
# How to run this file:
#   cd backend
#   python accounts/test_researcher_admin_updates.py
import json
import os
import sys
from datetime import date as dt_date, timedelta
from types import SimpleNamespace
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'

import django  # noqa: E402
django.setup()

from django.db import connection, transaction  # noqa: E402
from django.test import RequestFactory  # noqa: E402

from accounts import views  # noqa: E402

TENANT = 9903001
OTHER_TENANT = 9903002

DEPT_A = 9903010
DEPT_B = 9903011
OTHER_DEPT = 9903012          # belongs to OTHER_TENANT

ADMIN_USER = 9903100

TRANSFER_SUCCESS = 9903101                 # current row in DEPT_A, StartDate 2020-01-01
TRANSFER_NO_CURRENT_ROW = 9903102          # no Works_In row, no Researcher row either
TRANSFER_REJECT_SAME_DEPT = 9903103        # current row in DEPT_A
TRANSFER_REJECT_BACKDATE = 9903104         # current row in DEPT_A, StartDate 2020-01-01
TRANSFER_REJECT_OTHER_TENANT_DEPT = 9903105  # current row in DEPT_A
TRANSFER_REJECT_EQUAL_STARTDATE = 9903113  # current row in DEPT_A, StartDate 2020-01-01

RANK_CHANGE_SUCCESS = 9903106          # Researcher row, AcademicRank NULL
RANK_CHANGE_ENGLISH_ALIAS = 9903107    # Researcher row, AcademicRank NULL
RANK_CHANGE_INVALID = 9903108          # Researcher row, AcademicRank NULL

DELETE_NO_PAPERS = 9903109
DELETE_WITH_PAPERS = 9903110

PERMISSION_TEST_TARGET = 9903111
OTHER_TENANT_USER = 9903112            # belongs to OTHER_TENANT

RANK_CHANGE_LEFTOVER_ARABIC = 9903114   # Researcher row, AcademicRank 'أستاذ مساعد'
REGISTRATION_MATCH = 9903115           # Researcher row, AcademicRank 'أستاذ مساعد'

TWO_CURRENT_ROWS = 9903116              # current rows: DEPT_A 2020-01-01 and DEPT_B 2022-01-01

PAPER_1 = 9903201
INVITATION = 9903301

RESULTS = {}


def _run(name, fn):
    try:
        ok = bool(fn())
        RESULTS[name] = ok
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    except Exception as exc:  # noqa: BLE001
        RESULTS[name] = False
        print(f"FAIL: {name}  ({exc!r})")


def _admin(perms=('manage_users',), tenant_id=TENANT, user_id=ADMIN_USER):
    return SimpleNamespace(
        is_authenticated=True, is_active=True, tenant_id=tenant_id, user_id=user_id,
        has_litrix_perm=lambda p: p in perms,
    )


def _req(method, path, user, body=None):
    rf = RequestFactory()
    kwargs = {}
    if body is not None:
        kwargs = {'data': json.dumps(body), 'content_type': 'application/json'}
    request = getattr(rf, method)(path, **kwargs)
    request.user = user
    request._dont_enforce_csrf_checks = True
    return request


def seed(cur):
    cur.execute(
        'INSERT INTO "Tenant" ("TenantID","Name","Slug") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
        [TENANT, 'Test Tenant 9903001', 'test-tenant-9903001'],
    )
    cur.execute(
        'INSERT INTO "Tenant" ("TenantID","Name","Slug") OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
        [OTHER_TENANT, 'Test Tenant 9903002', 'test-tenant-9903002'],
    )

    cur.execute(
        'INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") '
        'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
        [DEPT_A, TENANT, 'Dept A'],
    )
    cur.execute(
        'INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") '
        'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
        [DEPT_B, TENANT, 'Dept B'],
    )
    cur.execute(
        'INSERT INTO "Department" ("DepartmentID","TenantID","DepartmentName") '
        'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
        [OTHER_DEPT, OTHER_TENANT, 'Other Tenant Dept'],
    )

    def _user(uid, tenant):
        cur.execute(
            'INSERT INTO "Users" '
            '("UserID","FirstName","LastName","Email","TenantID","UserType","IsActive","Litrix_ID") '
            "OVERRIDING SYSTEM VALUE VALUES (%s,'Test','User',%s,%s,'Researcher',TRUE,%s)",
            [uid, f'test{uid}@example.com', tenant,
             # Six digits, like real IDs: the DB trigger derives the next one from the max.
             f'Lit-{uid - 9000000}'],
        )

    for uid in [
        ADMIN_USER, TRANSFER_SUCCESS, TRANSFER_REJECT_SAME_DEPT, TRANSFER_REJECT_BACKDATE,
        TRANSFER_REJECT_OTHER_TENANT_DEPT, TRANSFER_REJECT_EQUAL_STARTDATE,
        RANK_CHANGE_SUCCESS, RANK_CHANGE_ENGLISH_ALIAS,
        RANK_CHANGE_INVALID, DELETE_NO_PAPERS, DELETE_WITH_PAPERS, PERMISSION_TEST_TARGET,
        RANK_CHANGE_LEFTOVER_ARABIC, REGISTRATION_MATCH, TWO_CURRENT_ROWS,
    ]:
        _user(uid, TENANT)
    _user(TRANSFER_NO_CURRENT_ROW, TENANT)
    _user(OTHER_TENANT_USER, OTHER_TENANT)

    # Researcher rows (Works_In.UserID FKs to Researcher, not Users) for
    # everyone EXCEPT TRANSFER_NO_CURRENT_ROW -- that one deliberately has
    # none, so the endpoint's own `ON CONFLICT DO NOTHING` upsert is what
    # creates it.
    for uid in [
        TRANSFER_SUCCESS, TRANSFER_REJECT_SAME_DEPT, TRANSFER_REJECT_BACKDATE,
        TRANSFER_REJECT_OTHER_TENANT_DEPT, TRANSFER_REJECT_EQUAL_STARTDATE,
        RANK_CHANGE_SUCCESS, RANK_CHANGE_ENGLISH_ALIAS,
        RANK_CHANGE_INVALID, DELETE_NO_PAPERS, DELETE_WITH_PAPERS, PERMISSION_TEST_TARGET,
        RANK_CHANGE_LEFTOVER_ARABIC, REGISTRATION_MATCH, TWO_CURRENT_ROWS,
    ]:
        cur.execute('INSERT INTO "Researcher" ("UserID") VALUES (%s)', [uid])

    cur.execute('UPDATE "Researcher" SET "AcademicRank" = %s WHERE "UserID" = ANY(%s)',
                ['أستاذ مساعد', [RANK_CHANGE_LEFTOVER_ARABIC, REGISTRATION_MATCH]])

    for uid in [TRANSFER_SUCCESS, TRANSFER_REJECT_SAME_DEPT, TRANSFER_REJECT_BACKDATE,
                TRANSFER_REJECT_OTHER_TENANT_DEPT, TRANSFER_REJECT_EQUAL_STARTDATE, TWO_CURRENT_ROWS]:
        cur.execute(
            'INSERT INTO "Works_In" ("UserID","DepartmentID","Role_Position","StartDate","IsCurrentPosition") '
            "VALUES (%s,%s,'Faculty','2020-01-01',TRUE)",
            [uid, DEPT_A],
        )

    cur.execute('INSERT INTO "Works_In" ("UserID","DepartmentID","StartDate","IsCurrentPosition") '
                "VALUES (%s,%s,'2022-01-01',TRUE)", [TWO_CURRENT_ROWS, DEPT_B])

    # A paper + Authors row so DELETE_WITH_PAPERS has a linked paper.
    cur.execute(
        'INSERT INTO "ResearchPaper" ("PaperID","Title","TenantID") '
        'OVERRIDING SYSTEM VALUE VALUES (%s,%s,%s)',
        [PAPER_1, 'Test Paper 9903201', TENANT],
    )
    cur.execute('INSERT INTO "Authors" ("UserID","PaperID") VALUES (%s,%s)', [DELETE_WITH_PAPERS, PAPER_1])


# -- Transfer --------------------------------------------------------------

def t_transfer_success_closes_old_row_and_opens_new_one():
    req = _req('post', f'/api/auth/users/{TRANSFER_SUCCESS}/transfer/', _admin(), {'department_id': DEPT_B})
    resp = views.transfer_user_department(req, TRANSFER_SUCCESS)
    if resp.status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute(
            'SELECT "DepartmentID","EndDate","IsCurrentPosition" FROM "Works_In" '
            'WHERE "UserID" = %s ORDER BY "StartDate"',
            [TRANSFER_SUCCESS],
        )
        rows = cur.fetchall()
    if len(rows) != 2:
        return False
    old, new = rows
    yesterday = dt_date.today() - timedelta(days=1)
    return (
        old == (DEPT_A, yesterday, False)
        and new == (DEPT_B, None, True)
    )


def t_transfer_no_current_row_just_inserts():
    req = _req('post', f'/api/auth/users/{TRANSFER_NO_CURRENT_ROW}/transfer/', _admin(), {'department_id': DEPT_A})
    resp = views.transfer_user_department(req, TRANSFER_NO_CURRENT_ROW)
    if resp.status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute(
            'SELECT "DepartmentID","IsCurrentPosition" FROM "Works_In" WHERE "UserID" = %s',
            [TRANSFER_NO_CURRENT_ROW],
        )
        rows = cur.fetchall()
        cur.execute('SELECT 1 FROM "Researcher" WHERE "UserID" = %s', [TRANSFER_NO_CURRENT_ROW])
        researcher_created = cur.fetchone() is not None
    return rows == [(DEPT_A, True)] and researcher_created


def t_transfer_reject_same_department():
    req = _req('post', f'/api/auth/users/{TRANSFER_REJECT_SAME_DEPT}/transfer/', _admin(), {'department_id': DEPT_A})
    resp = views.transfer_user_department(req, TRANSFER_REJECT_SAME_DEPT)
    return resp.status_code == 400


def t_transfer_reject_backdated_effective_date():
    req = _req(
        'post', f'/api/auth/users/{TRANSFER_REJECT_BACKDATE}/transfer/', _admin(),
        {'department_id': DEPT_B, 'effective_date': '2019-01-01'},
    )
    resp = views.transfer_user_department(req, TRANSFER_REJECT_BACKDATE)
    return resp.status_code == 400


def t_transfer_reject_effective_date_equal_to_start_date():
    """effective_date == the current row's StartDate must also be rejected
    (not just effective_date < StartDate) -- otherwise EndDate =
    effective_date - 1 day lands BEFORE that same row's own StartDate."""
    req = _req(
        'post', f'/api/auth/users/{TRANSFER_REJECT_EQUAL_STARTDATE}/transfer/', _admin(),
        {'department_id': DEPT_B, 'effective_date': '2020-01-01'},
    )
    resp = views.transfer_user_department(req, TRANSFER_REJECT_EQUAL_STARTDATE)
    return resp.status_code == 400


def t_transfer_reject_department_of_another_tenant():
    req = _req(
        'post', f'/api/auth/users/{TRANSFER_REJECT_OTHER_TENANT_DEPT}/transfer/', _admin(),
        {'department_id': OTHER_DEPT},
    )
    resp = views.transfer_user_department(req, TRANSFER_REJECT_OTHER_TENANT_DEPT)
    return resp.status_code == 400


def t_transfer_reject_user_of_another_tenant():
    req = _req('post', f'/api/auth/users/{OTHER_TENANT_USER}/transfer/', _admin(), {'department_id': DEPT_A})
    resp = views.transfer_user_department(req, OTHER_TENANT_USER)
    return resp.status_code == 404


def t_transfer_requires_permission():
    req = _req(
        'post', f'/api/auth/users/{PERMISSION_TEST_TARGET}/transfer/', _admin(perms=()),
        {'department_id': DEPT_B},
    )
    resp = views.transfer_user_department(req, PERMISSION_TEST_TARGET)
    return resp.status_code == 403


# -- Users list (department shown + transfer modal preselection) --------------

def _listed(user_id):
    resp = views.list_users(_req('get', '/api/auth/users/', _admin()))
    return next(u for u in resp.data['users'] if u['UserID'] == user_id)


def t_list_users_returns_the_current_department():
    u = _listed(TRANSFER_REJECT_SAME_DEPT)
    none = _listed(RANK_CHANGE_INVALID)
    return ((u['DepartmentID'], u['DepartmentName'], u['IsCurrentPosition']) == (DEPT_A, 'Dept A', True)
            and (none['DepartmentID'], none['DepartmentName']) == (None, None))


def t_transfer_closes_the_department_the_list_shows():
    """Two current rows: the list shows the latest one (DEPT_B), and that is
    the row transfer works on -- so DEPT_B itself is 'already there'."""
    if _listed(TWO_CURRENT_ROWS)['DepartmentID'] != DEPT_B:
        return False
    resp = views.transfer_user_department(
        _req('post', '/', _admin(), {'department_id': DEPT_B}), TWO_CURRENT_ROWS)
    return resp.status_code == 400 and 'already' in resp.data['error']


# -- Rank change -------------------------------------------------------------

def t_rank_change_arabic_input_stored_as_english_with_history():
    req = _req('patch', f'/api/auth/users/{RANK_CHANGE_SUCCESS}/rank/', _admin(), {'rank': 'أستاذ'})
    resp = views.update_researcher_rank(req, RANK_CHANGE_SUCCESS)
    if resp.status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute('SELECT "AcademicRank" FROM "Researcher" WHERE "UserID" = %s', [RANK_CHANGE_SUCCESS])
        rank = cur.fetchone()[0]
        cur.execute(
            'SELECT "OldRank","NewRank","ChangedByUserID" FROM "ResearcherRankHistory" WHERE "UserID" = %s',
            [RANK_CHANGE_SUCCESS],
        )
        hist = cur.fetchone()
    return rank == 'Professor' and hist == (None, 'Professor', ADMIN_USER)


def t_rank_change_english_alias_stored_as_canonical_english():
    req = _req(
        'patch', f'/api/auth/users/{RANK_CHANGE_ENGLISH_ALIAS}/rank/', _admin(),
        {'rank': 'AssociateProfessor'},
    )
    resp = views.update_researcher_rank(req, RANK_CHANGE_ENGLISH_ALIAS)
    if resp.status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute('SELECT "AcademicRank" FROM "Researcher" WHERE "UserID" = %s', [RANK_CHANGE_ENGLISH_ALIAS])
        rank = cur.fetchone()[0]
    return rank == 'Associate Professor'


def t_rank_change_history_uses_english_for_a_leftover_arabic_rank():
    req = _req('patch', f'/api/auth/users/{RANK_CHANGE_LEFTOVER_ARABIC}/rank/', _admin(),
               {'rank': 'Associate Professor'})
    if views.update_researcher_rank(req, RANK_CHANGE_LEFTOVER_ARABIC).status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute('SELECT "OldRank","NewRank" FROM "ResearcherRankHistory" WHERE "UserID" = %s',
                    [RANK_CHANGE_LEFTOVER_ARABIC])
        return cur.fetchall() == [('Assistant Professor', 'Associate Professor')]


def t_rank_change_invalid_value_rejected():
    req = _req('patch', f'/api/auth/users/{RANK_CHANGE_INVALID}/rank/', _admin(), {'rank': 'Not A Real Rank'})
    resp = views.update_researcher_rank(req, RANK_CHANGE_INVALID)
    if resp.status_code != 400 or set(resp.data) != {'error'} or not resp.data['error'].isascii():
        return False
    with connection.cursor() as cur:
        cur.execute('SELECT "AcademicRank" FROM "Researcher" WHERE "UserID" = %s', [RANK_CHANGE_INVALID])
        rank = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM "ResearcherRankHistory" WHERE "UserID" = %s', [RANK_CHANGE_INVALID])
        hist_count = cur.fetchone()[0]
    return rank is None and hist_count == 0


def t_rank_change_requires_permission():
    req = _req('patch', f'/api/auth/users/{RANK_CHANGE_SUCCESS}/rank/', _admin(perms=()), {'rank': 'أستاذ'})
    resp = views.update_researcher_rank(req, RANK_CHANGE_SUCCESS)
    return resp.status_code == 403


def t_rank_change_tenant_isolation():
    req = _req('patch', f'/api/auth/users/{OTHER_TENANT_USER}/rank/', _admin(), {'rank': 'أستاذ'})
    resp = views.update_researcher_rank(req, OTHER_TENANT_USER)
    return resp.status_code == 404


# -- Registration ------------------------------------------------------------

def _register(email, rank, **extra):
    """views.register() with the outgoing email stubbed out."""
    body = {'email': email, 'password': 'Zq7-long-enough-pass', 'full_name_en': 'New Person',
            'first_name': 'New', 'last_name': 'Person', 'academic_rank': rank, **extra}
    # get_rate -> None disables the throttle: settings_local_test has no rate.
    with mock.patch.object(views.AuthAnonThrottle, 'get_rate', return_value=None), \
            mock.patch.object(views, 'send_verification_email', return_value=True), \
            mock.patch.object(views, 'create_verification', return_value='000000'):
        return views.register(_req('post', '/api/auth/register/', None, body))


def t_registration_alias_and_arabic_stored_as_english():
    cases = {'AssistantProfessor': 'Assistant Professor', 'AssociateProfessor': 'Associate Professor',
             'Professor': 'Professor', 'Lecturer': 'Lecturer', 'أستاذ مشارك': 'Associate Professor'}
    for i, (sent, expected) in enumerate(cases.items()):
        resp = _register(f'reg9903{i}@example.com', sent)
        if resp.status_code != 201:
            return False
        with connection.cursor() as cur:
            cur.execute('SELECT "AcademicRank" FROM "RegistrationRequest" WHERE "RequestID" = %s',
                        [resp.data['request_id']])
            if cur.fetchone()[0] != expected:
                return False
    return True


def t_invited_registration_alias_stored_as_english():
    email = 'invited9903@example.com'
    with connection.cursor() as cur:
        cur.execute('INSERT INTO "Role" ("TenantID","Name") VALUES (%s,\'Researcher\') RETURNING "RoleID"', [TENANT])
        role_id = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "Invitation" ("InvitationID","TenantID","Token","InvitedEmail","IntendedRoleID",'
            '"IntendedUserType","ExpiresAt","InvitedByUserID") OVERRIDING SYSTEM VALUE '
            "VALUES (%s,%s,'tok-9903301',%s,%s,'Researcher',NOW() + INTERVAL '1 day',%s)",
            [INVITATION, TENANT, email, role_id, ADMIN_USER])
    resp = _register(email, 'AssistantProfessor', invite='tok-9903301')
    if resp.status_code != 201:
        print('   ', resp.status_code, resp.data)
        return False
    with connection.cursor() as cur:
        cur.execute('SELECT r."AcademicRank" FROM "Researcher" r JOIN "Users" u ON u."UserID" = r."UserID" '
                    'WHERE u."Email" = %s', [email])
        return cur.fetchone() == ('Assistant Professor',)


def _rank_mismatches(form_rank):
    result = views._lookup_existing_for_registration(
        None, None, f'test{REGISTRATION_MATCH}@example.com', academic_rank=form_rank)
    assert result['match_found']
    return [m for m in result['mismatches'] if m['field'] == 'academic_rank']


def t_registration_same_rank_in_another_spelling_is_not_a_mismatch():
    # Stored value is Arabic: 'أستاذ مساعد'.
    return not any(_rank_mismatches(r) for r in
                   ('AssistantProfessor', 'Assistant Professor', 'أستاذ مساعد', ' assistant  professor '))


def t_registration_different_rank_is_still_a_mismatch_in_english():
    found = _rank_mismatches('Professor')
    return (len(found) == 1 and found[0]['your_value'] == 'Professor'
            and found[0]['our_value'] == 'Assistant Professor')


# -- Approval ---------------------------------------------------------------

def _approve(email, rank, stored_rank='no-user'):
    """Approve a pending request; returns (response, stored rank after).
    stored_rank: AcademicRank of a pre-existing profile with that email."""
    with connection.cursor() as cur:
        if stored_rank != 'no-user':
            cur.execute('INSERT INTO "Users" ("FirstName","LastName","Email","TenantID","UserType") '
                        "VALUES ('Old','Profile',%s,%s,'Researcher') RETURNING \"UserID\"", [email, TENANT])
            cur.execute('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,%s)',
                        [cur.fetchone()[0], stored_rank])
        cur.execute('INSERT INTO "RegistrationRequest" ("TenantID","Email","FullName_En","AcademicRank",'
                    '"PasswordHash","Status") VALUES (%s,%s,%s,%s,%s,%s) RETURNING "RequestID"',
                    [TENANT, email, 'New Person', rank, 'x', 'pending'])
        request_id = cur.fetchone()[0]
    with mock.patch('accounts.email_service.send_registration_approved'), \
            mock.patch.object(views, '_kickoff_initial_sync', return_value=None):
        resp = views.approve_registration(
            _req('post', '/', _admin(perms=('approve_registrations',))), request_id)
    with connection.cursor() as cur:
        cur.execute('SELECT r."AcademicRank" FROM "Researcher" r JOIN "Users" u ON u."UserID" = r."UserID" '
                    'WHERE u."Email" = %s', [email])
        return resp, cur.fetchone()[0]


def t_approval_saves_the_requested_rank_in_english():
    for i, (sent, expected) in enumerate([('AssistantProfessor', 'Assistant Professor'), ('أستاذ', 'Professor')]):
        resp, stored = _approve(f'appr{i}@example.com', sent)
        if (resp.status_code, stored, resp.data['rank_warning']) != (200, expected, None):
            return False
    return True


def t_approval_fills_an_empty_rank_but_never_overwrites_one():
    return (_approve('null@example.com', 'Lecturer', stored_rank=None)[1] == 'Lecturer'
            and _approve('empty@example.com', 'Lecturer', stored_rank='')[1] == 'Lecturer'
            and _approve('kept@example.com', 'Professor', stored_rank='Lecturer')[1] == 'Lecturer'
            and _approve('norank@example.com', None, stored_rank='Lecturer')[1] == 'Lecturer')


def t_approval_with_unrecognized_rank_warns_and_leaves_it_empty():
    resp, stored = _approve('weird@example.com', 'Dean of Everything')
    return resp.status_code == 200 and stored is None and 'Dean of Everything' in resp.data['rank_warning']


# -- Delete guard --------------------------------------------------------

def t_delete_with_papers_unregisters_keeps_authors_and_users_row():
    """A user with Authors rows is never hard-deleted -- _delete_user()
    routes to _unregister_user(), which strips login/registration fields
    but keeps the Users row, the Authors links, and every paper."""
    req = _req('delete', f'/api/auth/users/{DELETE_WITH_PAPERS}/', _admin())
    resp = views.update_user(req, DELETE_WITH_PAPERS)
    if resp.status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute(
            'SELECT "AccountStatus","Email","PasswordHash" FROM "Users" WHERE "UserID" = %s',
            [DELETE_WITH_PAPERS],
        )
        row = cur.fetchone()
        unregistered_state = row == ('Pending', None, None)
        cur.execute('SELECT COUNT(*) FROM "Authors" WHERE "UserID" = %s', [DELETE_WITH_PAPERS])
        paper_link_intact = cur.fetchone()[0] == 1
    return unregistered_state and paper_link_intact


def t_delete_allowed_without_papers():
    req = _req('delete', f'/api/auth/users/{DELETE_NO_PAPERS}/', _admin())
    resp = views.update_user(req, DELETE_NO_PAPERS)
    if resp.status_code != 200:
        return False
    with connection.cursor() as cur:
        cur.execute('SELECT COUNT(*) FROM "Users" WHERE "UserID" = %s', [DELETE_NO_PAPERS])
        gone = cur.fetchone()[0] == 0
    return gone


def t_delete_requires_permission():
    req = _req('delete', f'/api/auth/users/{DELETE_WITH_PAPERS}/', _admin(perms=()))
    resp = views.update_user(req, DELETE_WITH_PAPERS)
    return resp.status_code == 403


def t_delete_tenant_isolation():
    req = _req('delete', f'/api/auth/users/{OTHER_TENANT_USER}/', _admin())
    resp = views.update_user(req, OTHER_TENANT_USER)
    return resp.status_code == 404


def main():
    with transaction.atomic():
        with connection.cursor() as cur:
            seed(cur)

        _run('transfer_success_closes_old_row_and_opens_new_one', t_transfer_success_closes_old_row_and_opens_new_one)
        _run('transfer_no_current_row_just_inserts', t_transfer_no_current_row_just_inserts)
        _run('transfer_reject_same_department', t_transfer_reject_same_department)
        _run('transfer_reject_backdated_effective_date', t_transfer_reject_backdated_effective_date)
        _run('transfer_reject_effective_date_equal_to_start_date', t_transfer_reject_effective_date_equal_to_start_date)
        _run('transfer_reject_department_of_another_tenant', t_transfer_reject_department_of_another_tenant)
        _run('transfer_reject_user_of_another_tenant', t_transfer_reject_user_of_another_tenant)
        _run('transfer_requires_permission', t_transfer_requires_permission)

        for fn in (t_list_users_returns_the_current_department,
                   t_transfer_closes_the_department_the_list_shows,
                   t_approval_saves_the_requested_rank_in_english,
                   t_approval_fills_an_empty_rank_but_never_overwrites_one,
                   t_approval_with_unrecognized_rank_warns_and_leaves_it_empty,
                   t_rank_change_arabic_input_stored_as_english_with_history,
                   t_rank_change_english_alias_stored_as_canonical_english,
                   t_rank_change_history_uses_english_for_a_leftover_arabic_rank,
                   t_registration_alias_and_arabic_stored_as_english,
                   t_invited_registration_alias_stored_as_english,
                   t_registration_same_rank_in_another_spelling_is_not_a_mismatch,
                   t_registration_different_rank_is_still_a_mismatch_in_english):
            _run(fn.__name__[2:], fn)
        _run('rank_change_invalid_value_rejected', t_rank_change_invalid_value_rejected)
        _run('rank_change_requires_permission', t_rank_change_requires_permission)
        _run('rank_change_tenant_isolation', t_rank_change_tenant_isolation)

        _run('delete_with_papers_unregisters_keeps_authors_and_users_row',
             t_delete_with_papers_unregisters_keeps_authors_and_users_row)
        _run('delete_allowed_without_papers', t_delete_allowed_without_papers)
        _run('delete_requires_permission', t_delete_requires_permission)
        _run('delete_tenant_isolation', t_delete_tenant_isolation)

        transaction.set_rollback(True)

    print('\n=== RESULTS ===')
    for name, ok in RESULTS.items():
        print(f"  {'PASS' if ok else 'FAIL'}: {name}")

    if all(RESULTS.values()):
        print('\nVERDICT: RESEARCHER ADMIN UPDATES -- ALL TESTS PASSED')
        sys.exit(0)
    else:
        print('\nVERDICT: RESEARCHER ADMIN UPDATES -- FAILURES PRESENT')
        sys.exit(1)


if __name__ == '__main__':
    main()
