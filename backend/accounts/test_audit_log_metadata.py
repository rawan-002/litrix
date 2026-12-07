# Regression test -- raw-cursor jsonb-as-str footgun (json_utils.as_json()):
# accounts.views.list_audit_log()'s "Metadata" field must be a real dict in
# the actual DRF response, not a JSON-encoded string. Before this fix the
# frontend's audit page (audit.component.ts's formatMeta()) silently
# double-stringified every non-empty Metadata value instead of pretty-
# printing it, because Object.keys() on a JS string returns its character
# indices rather than throwing -- a quiet display bug, not a crash, which is
# exactly why it went unnoticed.
#
# How to run this file:
#   cd backend
#   python accounts/test_audit_log_metadata.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env. Same Django
# bootstrap as the sibling accounts/analytics test files.
import os
import sys
import json

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402
from accounts import views  # noqa: E402
from accounts.common import audit  # noqa: E402

MARKER = "[TEST-AUDITLOG-META]"

TABLES = ["AuditLog", "Users"]


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def snapshot_counts(conn):
    cur = conn.cursor()
    out = {}
    for t in TABLES:
        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = cur.fetchone()[0]
    cur.close()
    return out


class FakeUser:
    def __init__(self, user_id, tenant_id):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True

    def has_litrix_perm(self, perm):
        return perm == 'view_audit_log'


def main():
    conn = raw_conn()
    cur = conn.cursor()

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    cur.execute('''
        INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
        VALUES (%s, 'User', 'Researcher', %s, 1) RETURNING "UserID"
    ''', (MARKER, "Lit-AUDITMETA1"))
    user_id = cur.fetchone()[0]
    conn.commit()

    audit(user_id, 1, f'{MARKER}.test_action', target_type='Users', target_id=user_id,
          metadata={'reason': 'regression test', 'count': 3})
    conn.commit()

    rf = RequestFactory()
    req = rf.get('/api/auth/audit-log/')
    req.user = FakeUser(user_id, 1)
    resp = views.list_audit_log(req)

    row = next((r for r in resp.data['logs'] if r['Action'] == f'{MARKER}.test_action'), None)
    t1_pass = (
        resp.status_code == 200 and row is not None
        and isinstance(row['Metadata'], dict)
        and row['Metadata'] == {'reason': 'regression test', 'count': 3}
    )
    results = {'1_list_audit_log_metadata_is_a_real_dict': t1_pass}
    print(f"\nTest 1 (list_audit_log Metadata is a real dict): "
          f"metadata={row['Metadata'] if row else None!r} -> {'PASS' if t1_pass else 'FAIL'}")

    print("\n=== Cleanup ===")
    cur.execute('DELETE FROM "AuditLog" WHERE "UserID" = %s', (user_id,))
    cur.execute('DELETE FROM "Users" WHERE "UserID" = %s', (user_id,))
    conn.commit()

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER cleanup ===")
    for t in TABLES:
        print(f"  {t}: {after[t]}")
    counts_match = (before == after)
    print(f"\nCounts identical to pre-run snapshot: {counts_match}")

    cur.close()
    conn.close()

    print(f"\n=== RESULTS ===\n{json.dumps(results, indent=2)}")
    all_pass = all(results.values()) and counts_match
    print(f"\nVERDICT: {'PASSED' if all_pass else 'FAILED'}")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
