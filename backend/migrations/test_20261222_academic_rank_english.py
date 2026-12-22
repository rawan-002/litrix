# Applies, verifies, re-applies and rolls back
# 20261222_academic_rank_english.sql for real on ::1:5433/litrix_mt_test.
#
# The migration commits, so do NOT run this at the same time as another
# DB suite: it would convert that suite's Arabic-rank fixtures too. Fixture
# rows are deleted afterwards, and the two backup tables are dropped if this
# run created them.
#
# How to run this file:
#   cd backend
#   python migrations/test_20261222_academic_rank_english.py
import os
import re
import subprocess
import sys
import unittest

TEST_DSN = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

import psycopg2  # noqa: E402

import academic_rank  # noqa: E402

BASE = '20261222_academic_rank_english'
BACKUPS = ('AcademicRankBackup20261222', 'RankHistoryBackup20261222')
TENANT = 9905001
ADMIN = 9905100
# UserID -> stored rank before the migration
RANKS = {
    9905101: 'أستاذ', 9905102: 'أستاذ مشارك', 9905103: ' أستاذ  مساعد ', 9905104: 'محاضر', 9905105: 'معيد',
    9905106: 'AssistantProfessor', 9905107: 'Professor', 9905108: 'أستاذ زائر', 9905109: None, 9905110: '',
}
EXPECTED = {
    9905101: 'Professor', 9905102: 'Associate Professor', 9905103: 'Assistant Professor', 9905104: 'Lecturer',
    9905105: 'Teaching Assistant', 9905106: 'Assistant Professor', 9905107: 'Professor',
    9905108: 'أستاذ زائر', 9905109: None, 9905110: '',
}
REQUESTS = {9905201: 'AssociateProfessor', 9905202: 'أستاذ مساعد', 9905203: 'Dean of Everything'}
EXPECTED_REQUESTS = {9905201: 'Associate Professor', 9905202: 'Assistant Professor', 9905203: 'Dean of Everything'}
# HistoryID -> (UserID, OldRank, NewRank, ChangedByUserID)
HISTORY = {
    9905301: (9905102, 'AssociateProfessor', 'أستاذ مشارك', None),    # spelling only -> removed
    9905302: (9905103, 'AssistantProfessor', 'أستاذ مساعد', None),    # spelling only -> removed
    9905303: (9905101, 'أستاذ مشارك', 'أستاذ', None),                  # a real change -> kept
    9905304: (9905102, 'AssociateProfessor', 'أستاذ مشارك', ADMIN),   # written by an admin -> kept
    9905305: (9905104, None, 'محاضر', None),                          # first rank -> kept
}


def raw_conn():
    return psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')


def read(suffix=''):
    with open(os.path.join(HERE, f'{BASE}{suffix}.sql'), encoding='utf-8') as f:
        return f.read()


class RankMigrationTests(unittest.TestCase):
    def setUp(self):
        self.conn = raw_conn()
        self.conn.autocommit = True  # the files carry their own BEGIN/COMMIT
        self.cur = self.conn.cursor()
        self.created = [t for t in BACKUPS if not self.exists(t)]
        self.addCleanup(self.cleanup)
        self.cur.execute('INSERT INTO "Tenant" ("TenantID","Slug","Name") OVERRIDING SYSTEM VALUE '
                         "VALUES (%s,'rank-migration-test','Rank migration test')", [TENANT])
        for uid in [ADMIN, *RANKS]:
            self.cur.execute('INSERT INTO "Users" ("UserID","FirstName","LastName","Email","TenantID","UserType") '
                             "OVERRIDING SYSTEM VALUE VALUES (%s,'T','U',%s,%s,'Researcher')",
                             [uid, f't{uid}@example.com', TENANT])
        for uid, rank in RANKS.items():
            self.cur.execute('INSERT INTO "Researcher" ("UserID","AcademicRank") VALUES (%s,%s)', [uid, rank])
        for rid, rank in REQUESTS.items():
            self.cur.execute('INSERT INTO "RegistrationRequest" ("RequestID","TenantID","Email","AcademicRank") '
                             'VALUES (%s,%s,%s,%s)', [rid, TENANT, f'r{rid}@example.com', rank])
        for hid, (uid, old, new, by) in HISTORY.items():
            self.cur.execute('INSERT INTO "ResearcherRankHistory" ("HistoryID","TenantID","UserID","OldRank",'
                             '"NewRank","EffectiveDate","ChangedByUserID") VALUES (%s,%s,%s,%s,%s,%s,%s)',
                             [hid, TENANT, uid, old, new, '2026-12-21', by])

    def cleanup(self):
        self.conn.rollback()
        self.cur.execute('DELETE FROM "ResearcherRankHistory" WHERE "TenantID" = %s', [TENANT])
        self.cur.execute('DELETE FROM "RegistrationRequest" WHERE "TenantID" = %s', [TENANT])
        self.cur.execute('DELETE FROM "Researcher" WHERE "UserID" = ANY(%s)', [list(RANKS)])
        self.cur.execute('DELETE FROM "Users" WHERE "TenantID" = %s', [TENANT])
        self.cur.execute('DELETE FROM "Tenant" WHERE "TenantID" = %s', [TENANT])
        for table in self.created:
            self.cur.execute(f'DROP TABLE IF EXISTS "{table}"')
        self.conn.close()

    def exists(self, table):
        self.cur.execute('SELECT to_regclass(%s) IS NOT NULL', [f'public."{table}"'])
        return self.cur.fetchone()[0]

    def fetch(self, sql, *params):
        self.cur.execute(sql, params)
        return self.cur.fetchall()

    def state(self):
        """Everything the migration may touch, for whole-state comparisons."""
        return {
            'ranks': dict(self.fetch('SELECT "UserID","AcademicRank" FROM "Researcher" WHERE "UserID" = ANY(%s)',
                                     list(RANKS))),
            'requests': dict(self.fetch('SELECT "RequestID","AcademicRank" FROM "RegistrationRequest" '
                                        'WHERE "TenantID" = %s', TENANT)),
            'history': self.fetch('SELECT * FROM "ResearcherRankHistory" WHERE "TenantID" = %s '
                                  'ORDER BY "HistoryID"', TENANT),
        }

    def backups(self):
        return [self.fetch(f'SELECT * FROM "{t}" ORDER BY 1, 2') for t in BACKUPS]

    def verify(self):
        """The _verify file through the tool it is meant for; {n: output}."""
        out = subprocess.run(
            [sys.executable, os.path.join(BACKEND, 'tools', 'run_readonly_sql.py'),
             os.path.join(HERE, f'{BASE}_verify.sql')],
            env={**os.environ, 'DATABASE_URL': TEST_DSN, 'PYTHONIOENCODING': 'utf-8'},
            capture_output=True, encoding='utf-8')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        parts = re.split(r'=== Statement (\d+):', out.stdout)
        return dict(zip(map(int, parts[1::2]), parts[2::2]))

    def test_apply_verify_reapply_rollback(self):
        before = self.state()
        self.cur.execute(read())
        after = self.state()
        self.assertEqual(after['ranks'], EXPECTED)
        self.assertEqual(after['requests'], EXPECTED_REQUESTS)
        self.assertEqual([h[0] for h in after['history']], [9905303, 9905304, 9905305])  # nothing logged either

        # Only changed rows are backed up, with their exact old value.
        ranks = self.fetch('SELECT "SourceTable","RowID","OldRank" FROM "AcademicRankBackup20261222" '
                           'WHERE "RowID" BETWEEN 9905000 AND 9905999')
        self.assertEqual(set(ranks),
                         {('Researcher', u, r) for u, r in RANKS.items() if r != EXPECTED[u]}
                         | {('RegistrationRequest', q, r) for q, r in REQUESTS.items() if r != EXPECTED_REQUESTS[q]})

        out = self.verify()
        self.assertEqual(len(out), 6)
        self.assertIn('(0 rows)', out[1])
        self.assertIn('9905108', out[2])
        self.assertIn('9905203', out[2])
        self.assertNotIn('9905109', out[2])
        self.assertIn('9905301', out[5])
        self.assertIn('9905302', out[5])

        saved = self.backups()
        self.cur.execute(read())  # idempotent: neither the data nor the backups move
        self.assertEqual((self.state(), self.backups()), (after, saved))

        self.cur.execute(read('_rollback'))
        self.assertEqual(self.state(), before)  # byte-exact, HistoryID and ChangedAt included
        self.cur.execute(read('_rollback'))     # safe twice
        self.assertEqual(self.state(), before)

        self.cur.execute(read())                # and can be applied again
        self.assertEqual(self.state(), after)

    def test_rollback_keeps_a_rank_changed_since(self):
        self.cur.execute(read())
        self.cur.execute('UPDATE "Researcher" SET "AcademicRank" = \'Professor\' WHERE "UserID" = 9905102')
        self.cur.execute(read('_rollback'))
        ranks = self.state()['ranks']
        self.assertEqual(ranks[9905102], 'Professor')
        self.assertEqual(ranks[9905101], 'أستاذ')

    def test_verify_reports_a_rank_that_is_not_converted(self):
        self.cur.execute(read())
        self.cur.execute('UPDATE "Researcher" SET "AcademicRank" = %s WHERE "UserID" = 9905101', ['أستاذ'])
        self.assertIn('9905101', self.verify()[1])

    def test_label_map_matches_academic_rank_py(self):
        pairs = re.findall(r"^    \('([^']+)',\s+'([^']+)'\)[,;]$", read(), re.M)
        self.assertEqual(dict(pairs), academic_rank.CANONICAL_RANK_LABELS)
        self.assertEqual(set(academic_rank.CANONICAL_RANK_LABELS.values()), set(academic_rank.ALLOWED_RANK_LABELS))
        for key in academic_rank.CANONICAL_RANK_LABELS:
            self.assertEqual(read('_verify').count(f"'{key}'"), 2, key)

    def test_one_transaction_per_file(self):
        for suffix in ('', '_rollback'):
            sql = read(suffix)
            self.assertEqual((len(re.findall(r'^BEGIN;$', sql, re.M)), len(re.findall(r'^COMMIT;$', sql, re.M))),
                             (1, 1))


if __name__ == '__main__':
    unittest.main(verbosity=2)
