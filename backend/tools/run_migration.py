import os
import sys
import io
import argparse
from dotenv import load_dotenv
import psycopg2

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
except Exception:
    pass

load_dotenv()


# db() lives in litrix_db.py at the repo root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from litrix_db import db, guard_host, require_explicit_local, resolve_host

_TEST_DSN = dict(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sql_file")
    ap.add_argument("--target-test", action="store_true",
                     help="Force ::1:5433/litrix_mt_test regardless of DATABASE_URL/.env")
    ap.add_argument("--local", action="store_true",
                     help="Allow running against local DB_* Postgres when DATABASE_URL is empty")
    args = ap.parse_args()

    if not args.target_test:
        require_explicit_local(args.local)

    if not os.path.exists(args.sql_file):
        print(f"File not found: {args.sql_file}")
        sys.exit(1)

    with open(args.sql_file, encoding='utf-8') as f:
        sql = f.read()

    if args.target_test:
        connect = lambda: psycopg2.connect(connect_timeout=20, **_TEST_DSN)
        print(f"Connected to: {_TEST_DSN['host']}:{_TEST_DSN['port']}/{_TEST_DSN['dbname']} (--target-test)")
    else:
        guard_host(resolve_host())
        connect = db
        print(f"Connected to: {os.getenv('DATABASE_URL', 'LOCAL').split('@')[-1].split('/')[0]}")
    print(f"Running: {args.sql_file}\n")

    conn = connect()
    cur = conn.cursor()
    try:
        cur.execute(sql)
        conn.commit()
        print("Migration applied successfully")
    except Exception as e:
        conn.rollback()
        print(f"Migration failed: {e}")
        sys.exit(1)
    finally:
        cur.close()
        conn.close()

    cur = connect().cursor()
    print("\n=== Verification ===")
    for table in ['Tenant', 'Role', 'Permission', 'RolePermission',
                  'EmailVerification', 'RegistrationRequest', 'Notification',
                  'AuditLog', 'RefreshToken']:
        cur.execute(f'SELECT COUNT(*) FROM "{table}"')
        n = cur.fetchone()[0]
        print(f"  {table}: {n} rows")

    cur.execute('SELECT "Name", "TenantID" FROM "Tenant"')
    for r in cur.fetchall():
        print(f"\n  Tenant #{r[1]}: {r[0]}")

    cur.execute('''
        SELECT r."Name", COUNT(rp."PermissionID") AS perms
        FROM "Role" r
        LEFT JOIN "RolePermission" rp ON rp."RoleID" = r."RoleID"
        GROUP BY r."RoleID", r."Name"
        ORDER BY r."RoleID"
    ''')
    print("\n  Roles:")
    for r in cur.fetchall():
        print(f"    {r[0]:12s} {r[1]} permissions")


if __name__ == "__main__":
    main()
