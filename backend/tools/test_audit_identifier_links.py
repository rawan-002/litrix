# Tests for tools/audit_identifier_links.py. Fixture rows are committed and
# deleted per test. No network: requests.get is always replaced.
#
# Hard requirement: DATABASE_URL is pinned to ::1:5433/litrix_mt_test before
# anything is imported -- never production, never Neon, never .env.
#
# How to run this file:
#   cd backend
#   python tools/test_audit_identifier_links.py
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

TEST_DSN = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DATABASE_URL'] = TEST_DSN

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(BACKEND, 'tools'), BACKEND):
    sys.path.insert(0, _p)

import psycopg2  # noqa: E402

import audit_identifier_links as tool  # noqa: E402
import author_linking  # noqa: E402
import litrix_db  # noqa: E402

TENANT, OTHER_TENANT = 9906001, 9906002
SAMI, OMAR, OUTSIDER = USERS = [9906101, 9906102, 9906103]
(P_STRONG, P_WEAK_LAST, P_WEAK_SHARED, P_BOTH_WEAK, P_NO_ADDRESS, P_UNDECIDED, P_NO_DOI, P_SCHOLAR, P_EXCLUDED,
 P_UNLINKED, P_OUTSIDE) = PAPERS = list(range(9906201, 9906212))
SAMI_ORCID, OMAR_ORCID = '0000-0001-1111-1111', '0000-0002-2222-2222'
OURS = 'Faculty of Computing and Information, Al-Baha University, Saudi Arabia'
ELSEWHERE = 'King Saud University, Riyadh, Saudi Arabia'


def ship(name, *addresses, profile=None):
    return {'author': {'id': 'https://openalex.org/A9', 'display_name': name, 'orcid': profile},
            'raw_author_name': name, 'raw_orcid': None, 'raw_affiliation_strings': list(addresses),
            'institutions': [{'id': 'https://openalex.org/I52207611'}]}


SAMI_ELSEWHERE = ship('Sami Harbi', ELSEWHERE, profile=SAMI_ORCID)
OPENALEX = {
    P_STRONG: [ship('Sami Harbi', OURS, profile=SAMI_ORCID)],
    P_WEAK_LAST: [SAMI_ELSEWHERE],
    P_WEAK_SHARED: [SAMI_ELSEWHERE],
    P_BOTH_WEAK: [SAMI_ELSEWHERE, ship('Omar Khan', ELSEWHERE, profile=OMAR_ORCID)],
    P_NO_ADDRESS: [ship('Sami Harbi', profile=SAMI_ORCID)],
    P_UNDECIDED: [SAMI_ELSEWHERE],
    P_NO_DOI: [ship('Omar Khan', OURS, profile=OMAR_ORCID)],
}
CROSSREF = {P_WEAK_SHARED: [{'given': 'Sami', 'family': 'Harbi', 'affiliation': []}]}


def answer(status, body=None, **headers):
    return mock.Mock(status_code=status, headers=headers, json=mock.Mock(return_value=body))


class FakeWeb:
    """Stands in for requests.get. `rules` maps a PaperID to a canned answer."""

    def __init__(self, **rules):
        self.calls, self.rules = [], rules

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, params, headers))
        source = 'openalex' if 'openalex.org' in url else 'crossref'
        if source in self.rules:
            canned = self.rules[source](url, sum(source in c[0] for c in self.calls))
            if canned is not None:
                return canned
        pid = P_NO_DOI if url.endswith('/W77') else int(url.rsplit('-', 1)[-1])
        if source == 'openalex':
            return answer(200, {'authorships': OPENALEX[pid]}) if pid in OPENALEX else answer(404)
        return answer(200, {'message': {'author': CROSSREF[pid]}}) if pid in CROSSREF else answer(404)


class AuditTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.conn = psycopg2.connect(host='::1', port=5433, dbname='litrix_mt_test', user='postgres')
        self.cur = self.conn.cursor()
        self.addCleanup(self.cleanup)
        run = self.cur.execute
        for tid, slug in ((TENANT, 'identifier-links-test'), (OTHER_TENANT, 'identifier-links-other')):
            run('INSERT INTO "Tenant" ("TenantID","Slug","Name","Status") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,'active')", [tid, slug, slug])
        for uid, name, orcid, tenant in ((SAMI, 'Sami Harbi', SAMI_ORCID, TENANT), (OMAR, 'Omar Khan', OMAR_ORCID, TENANT),
                                         (OUTSIDER, 'Outside Tenant', None, OTHER_TENANT)):
            run('INSERT INTO "Users" ("UserID","ScholarDisplayName","FirstName","LastName","Email","TenantID",'
                '"UserType","IsActive","Litrix_ID","Orcid_ID") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,%s,%s,'Researcher',TRUE,%s,%s)",
                [uid, name, *name.split(), f't{uid}@example.com', tenant, f'T-{uid}', orcid])
        scholar, by_orcid, by_id = 'scholar_id_verified', 'orcid_lookup', 'openalex_author_id'
        for pid, verified, excluded, links in (
                (P_STRONG, True, None, [(SAMI, by_orcid)]),
                (P_WEAK_LAST, True, None, [(SAMI, by_id), (OUTSIDER, by_id)]),
                (P_WEAK_SHARED, True, None, [(SAMI, by_orcid), (OMAR, scholar)]),
                (P_BOTH_WEAK, True, None, [(SAMI, by_orcid), (OMAR, by_orcid)]),
                (P_NO_ADDRESS, True, None, [(SAMI, by_orcid)]),
                (P_UNDECIDED, None, None, [(SAMI, 'openalex_match')]),
                (P_NO_DOI, True, None, [(OMAR, 'scopus_lookup')]),
                (P_SCHOLAR, True, None, [(SAMI, scholar)]),
                (P_EXCLUDED, True, 'wrong_author', [(SAMI, by_orcid)]),
                (P_UNLINKED, True, None, [(None, 'wos_import')]),
                (P_OUTSIDE, True, None, [(OUTSIDER, by_orcid)])):
            run('INSERT INTO "ResearchPaper" ("PaperID","Title","DOI","OpenAlexWorkID","PubYear","TenantID","Source",'
                '"AffiliationVerified","ExcludedReason") OVERRIDING SYSTEM VALUE '
                "VALUES (%s,%s,%s,%s,2025,%s,'OpenAlex',%s,%s)",
                [pid, f'Identifier links {pid}', None if pid == P_NO_DOI else f'10.9999/links-{pid}',
                 'https://openalex.org/W77' if pid == P_NO_DOI else None,
                 OTHER_TENANT if pid == P_OUTSIDE else TENANT, verified, excluded])
            for order, (uid, criteria) in enumerate(links, 1):
                run('INSERT INTO "Authors" ("PaperID","UserID","AuthorOrder","AuthorNameRaw","MappingCriteria") '
                    "VALUES (%s,%s,%s,'As linked',%s)", [pid, uid, order, criteria])
        run('INSERT INTO "ImportRun" ("TenantID","ImportType","Status") VALUES (%s,\'SCHOLAR\',\'COMPLETED\') '
            'RETURNING "ImportRunID"', [TENANT])
        self.run_id = self.cur.fetchone()[0]
        run('INSERT INTO "PaperImportRecord" ("ImportRunID","TenantID","ResearcherID","PaperID","OperationType") '
            "VALUES (%s,%s,%s,%s,'SKIPPED')", [self.run_id, TENANT, SAMI, P_WEAK_SHARED])
        run('INSERT INTO "PaperWosRecord" ("TenantID","PaperID","WosID","MemberAddresses") VALUES (%s,%s,%s,%s)',
            [TENANT, P_WEAK_LAST, 'WOS:9906', json.dumps([
                {'user_id': SAMI, 'printed_name': 'Harbi, S', 'addresses': ['Riyadh']},
                {'user_id': OMAR, 'printed_name': 'Khan, O', 'addresses': ['Jeddah']}])])
        self.conn.commit()

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        env = {k: v for k, v in os.environ.items()
               if k not in ('CONTACT_EMAIL', 'LITRIX_CONTACT_EMAIL', 'OPENALEX_API_KEY')}
        self.sleep = mock.Mock()
        for patcher in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tool.time, 'sleep', self.sleep),
                        mock.patch.object(litrix_db, '_load_dotenv_once')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cleanup(self):
        self.conn.rollback()
        for sql, ids in (('DELETE FROM "PaperWosRecord" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "PaperImportRecord" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "ImportRun" WHERE "TenantID" = ANY(%s)', [TENANT]),
                         ('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', PAPERS),
                         ('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', USERS),
                         ('DELETE FROM "Tenant" WHERE "TenantID" = ANY(%s)', [TENANT, OTHER_TENANT])):
            self.cur.execute(sql, [ids])
        self.conn.commit()
        self.conn.close()

    def run_tool(self, web, *argv):
        """(exit code, printed text)."""
        out, code = io.StringIO(), 0
        with mock.patch.object(tool.requests, 'get', web), redirect_stdout(out), \
                mock.patch.object(sys, 'argv', ['x', '--tenant-slug', 'identifier-links-test', *argv]):
            try:
                tool.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def reports(self):
        return sorted(d for d in os.listdir('reports') if not d.endswith('_v2')) if os.path.isdir('reports') else []

    def read(self, name, folder=None):
        with open(os.path.join('reports', folder or self.reports()[0], name), encoding='utf-8-sig', newline='') as f:
            return json.load(f) if name.endswith('.json') else list(csv.DictReader(f))

    def test_lists(self):
        code, out = self.run_tool(FakeWeb())
        self.assertEqual(code, 0, out)
        rows = self.read('links.csv')
        self.assertEqual(
            [(int(r['PaperID']), int(r['UserID']), r['Verdict'], r['Evidence'], r['Reason'], r['LastMember'],
              r['NoMemberLeftIfWeakRemoved']) for r in rows],
            [(P_WEAK_LAST, SAMI, 'official', 'weak', 'hint_not_albaha', 'yes', 'yes'),
             (P_BOTH_WEAK, SAMI, 'official', 'weak', 'hint_not_albaha', 'no', 'yes'),
             (P_BOTH_WEAK, OMAR, 'official', 'weak', 'hint_not_albaha', 'no', 'yes'),
             (P_WEAK_SHARED, SAMI, 'official', 'weak', 'hint_not_albaha', 'no', 'no'),
             (P_NO_ADDRESS, SAMI, 'official', 'no_data', 'no_address', 'yes', 'no'),
             (P_STRONG, SAMI, 'official', 'strong', 'hint_name_address', 'yes', 'no'),
             (P_NO_DOI, OMAR, 'official', 'strong', 'hint_name_address', 'yes', 'no'),
             (P_UNDECIDED, SAMI, 'undecided', 'weak', 'hint_not_albaha', 'yes', 'yes')])
        first, shared = rows[0], rows[3]
        self.assertEqual((first['PrintedName'], first['PrintedAddress'], first['ProfileORCID'], first['PrintedORCID'],
                          first['MatchedHints'], first['Source'], first['LinkCriteria']),
                         ('Sami Harbi', ELSEWHERE, SAMI_ORCID, '', 'profile_orcid', 'openalex', 'openalex_author_id'))
        self.assertEqual((first['WosPrintedName'], first['WosAddresses'], first['ScholarImport']),
                         ('Harbi, S', 'Riyadh', ''))
        self.assertEqual((shared['ScholarImport'], shared['Source'], shared['OtherMembers']),
                         ('yes', 'openalex+crossref', '1'))

        sami, omar = self.read('members.csv')
        self.assertEqual([sami[k] for k in ('UserID', 'Links', 'OfficialWeak', 'OfficialWeakLastMember', 'Weak',
                                            'NoData', 'Strong', 'WeakNotAlBaha')],
                         [str(SAMI), '6', '3', '1', '4', '1', '1', '4'])
        self.assertEqual((omar['UserID'], omar['OfficialWeak'], omar['Strong']), (str(OMAR), '1', '1'))

        summary = self.read('summary.json')
        self.assertEqual((summary['official_papers'], summary['official_papers_without_linked_member']), (8, 1))
        self.assertEqual([summary['official'][k] for k in (
            'weak', 'no_data', 'strong', 'weak_last_member', 'papers_with_no_member_left_if_weak_removed')],
            [4, 1, 2, 1, 2])
        self.assertIn('Official papers with no linked member: 1.', out)

    def test_session_is_read_only_and_closed_before_the_network(self):
        sessions = []

        def db_spy():
            sessions.append(litrix_db.db())
            return sessions[-1]

        web = FakeWeb()

        def get(*args, **kwargs):
            self.assertTrue(sessions[0].closed)
            return web(*args, **kwargs)

        tables = ('ResearchPaper', 'Authors', 'AuthorReviewQueue', 'Users', 'PaperImportRecord')

        def fingerprint():
            found = []
            for t in tables:
                self.cur.execute(f'SELECT count(*), md5(string_agg(t::text, \'|\' ORDER BY t::text)) FROM "{t}" t')
                found.append(self.cur.fetchone())
            self.conn.commit()
            return found

        before = fingerprint()
        with mock.patch.object(tool, 'db', db_spy):
            self.assertEqual(self.run_tool(get)[0], 0)
        self.assertEqual([s.readonly for s in sessions], [True])
        self.assertEqual(fingerprint(), before)

    def test_limit_reached_reports_nothing_then_resumes(self):
        def third_refused(_url, n):
            return answer(429, **{'Retry-After': '40000'}) if n > 2 else None

        first = FakeWeb(openalex=third_refused)
        code, out = self.run_tool(first)
        self.assertEqual((code, self.reports()), (2, []))
        self.assertIn('run the same command again', out)
        self.assertIn('2 of 7 lookups done', out)
        self.assertEqual(sum('openalex' in c[0] for c in first.calls), 3)  # a long wait is not retried

        second = FakeWeb()
        code, _ = self.run_tool(second)
        self.assertEqual((code, len(self.reports())), (0, 1))
        self.assertEqual(sum('openalex' in c[0] for c in second.calls), 5)
        self.assertEqual(sum('crossref' in c[0] for c in second.calls), 0)  # all answered in the first run

        third = FakeWeb()
        self.assertEqual((self.run_tool(third)[0], third.calls), (0, []))

    def test_a_short_wait_is_retried(self):
        web = FakeWeb(crossref=lambda _url, n: answer(429, **{'Retry-After': '7'}) if n == 1 else None)
        self.assertEqual(self.run_tool(web)[0], 0)
        self.sleep.assert_any_call(7)

    def test_failed_lookups_are_not_cached_and_not_called_weak(self):
        def broken(url, _n):
            return answer(503) if url.endswith(str(P_WEAK_LAST)) else None

        code, out = self.run_tool(FakeWeb(crossref=broken))
        self.assertEqual((code, self.reports()), (2, []))
        self.assertIn('1 lookups failed', out)
        code, _ = self.run_tool(FakeWeb(crossref=broken), '--accept-missing')
        self.assertEqual(code, 0)
        row, = [r for r in self.read('links.csv') if r['PaperID'] == str(P_WEAK_LAST)]
        self.assertEqual((row['Evidence'], row['Reason']), ('no_data', 'lookup_failed'))

    def test_a_dead_source_stops_early(self):
        web = FakeWeb(openalex=lambda _url, _n: answer(500))
        self.assertEqual(self.run_tool(web)[0], 2)
        self.assertEqual(sum('openalex' in c[0] for c in web.calls), tool.MAX_FAILURES_IN_A_ROW * tool.ATTEMPTS)

    def test_user_and_limit(self):
        web = FakeWeb()
        self.assertEqual(self.run_tool(web, '--user', str(OMAR))[0], 0)
        folder, = self.reports()
        self.assertTrue(folder.endswith(f'_user{OMAR}'))
        rows = self.read('links.csv')
        # Only this member's rows, but the paper's other link was judged too.
        self.assertEqual([(int(r['PaperID']), int(r['UserID']), r['NoMemberLeftIfWeakRemoved']) for r in rows],
                         [(P_BOTH_WEAK, OMAR, 'yes'), (P_NO_DOI, OMAR, 'no')])
        self.assertEqual(len(web.calls), 3)  # two OpenAlex, one Crossref: the other paper has no DOI

        self.assertEqual(self.run_tool(FakeWeb(), '--limit', '2')[0], 0)
        limited = next(f for f in self.reports() if f.endswith('_limit2'))
        self.assertEqual({int(r['PaperID']) for r in self.read('links.csv', limited)}, {P_STRONG, P_WEAK_LAST})

    def test_scholar_links(self):
        self.cur.execute('INSERT INTO "Journals" ("JournalName") VALUES (%s) RETURNING "JournalID"', ['Fog Computing Letters'])
        journal = self.cur.fetchone()[0]
        self.addCleanup(self.conn.commit)  # after cleanup() was registered, so it runs before it
        self.addCleanup(self.cur.execute, 'DELETE FROM "Journals" WHERE "JournalID" = %s', [journal])
        self.addCleanup(self.cur.execute, 'UPDATE "ResearchPaper" SET "JournalID" = NULL WHERE "JournalID" = %s', [journal])
        self.cur.execute('UPDATE "ResearchPaper" SET "JournalID" = %s WHERE "PaperID" = %s', [journal, P_SCHOLAR])
        self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s WHERE "PaperID" = %s',
                         [json.dumps({'publication': 'Annals of Medicine 12 (3), 2025'}), P_WEAK_SHARED])
        self.conn.commit()
        self.assertEqual(self.run_tool(FakeWeb())[0], 0)
        default, = self.reports()
        with open(os.path.join('reports', default, 'links.csv'), 'rb') as f:
            before = f.read()

        web = FakeWeb()
        code, out = self.run_tool(web, '--scholar')
        self.assertEqual(code, 0, out)
        folder, = set(self.reports()) - {default}
        self.assertEqual(folder, f'{default}_scholar')
        rows = self.read('links.csv', folder)
        self.assertEqual([(int(r['PaperID']), int(r['UserID']), r['LinkCriteria'], r['Evidence'], r['Venue']) for r in rows],
                         [(P_WEAK_SHARED, OMAR, 'scholar_id_verified', 'weak', 'Annals of Medicine 12 (3), 2025'),
                          (P_SCHOLAR, SAMI, 'scholar_id_verified', 'no_data', 'Fog Computing Letters')])
        self.assertEqual(len(web.calls), 2)  # P_WEAK_SHARED was already in the shared cache
        self.assertIn('does not mean wrong', out)
        summary = self.read('summary.json', folder)
        self.assertEqual((summary['links'], summary['official']['weak']), (2, 1))
        # Nothing in the output reads like a plan to unlink.
        everything = out + json.dumps(summary) + ''.join(rows[0])
        self.assertNotRegex(everything.lower(), 'unlink(?!ed member|ed_member)|remov|no linked member left')
        with open(os.path.join('reports', default, 'links.csv'), 'rb') as f:
            self.assertEqual(f.read(), before)

        self.assertEqual(self.run_tool(FakeWeb(), '--scholar', '--user', str(OMAR), '--limit', '5')[0], 0)
        self.assertIn(f'{default}_user{OMAR}_limit5_scholar', self.reports())

    def test_the_default_output_has_the_same_columns_as_before(self):
        self.assertEqual(self.run_tool(FakeWeb())[0], 0)
        with open(os.path.join('reports', self.reports()[0], 'links.csv'), encoding='utf-8-sig') as f:
            self.assertEqual(f.readline().strip(), (
                'PaperID,Title,DOI,PubYear,Verdict,UserID,Member,Evidence,Reason,ReasonText,LastMember,'
                'NoMemberLeftIfWeakRemoved,OtherMembers,PrintedName,PrintedAddress,AddressStatus,PrintedORCID,MemberORCID,'
                'ProfileORCID,ProfileOpenAlexID,MemberOpenAlexID,MatchedHints,Source,ScholarImport,WosPrintedName,'
                'WosAddresses,LinkCriteria,LinkedName,PaperSource,VerificationSource'))
        self.assertIn('papers_with_no_member_left_if_weak_removed', self.read('summary.json')['official'])

    def test_old_caches_are_neither_read_nor_changed(self):
        old = os.path.join('reports', 'author_identity_cache')
        os.makedirs(old)
        path = os.path.join(old, f'10.9999%2Flinks-{P_WEAK_LAST}.json')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('[{"old": true}]')
        self.assertEqual(self.run_tool(FakeWeb())[0], 0)
        self.assertEqual(os.listdir(old), [os.path.basename(path)])
        with open(path, encoding='utf-8') as f:
            self.assertEqual(f.read(), '[{"old": true}]')

    def test_cache_keeps_absent_apart_from_null_and_drops_the_institution_guess(self):
        self.run_tool(FakeWeb())
        cached = tool._cached('openalex', f'10.9999/links-{P_STRONG}')
        self.assertEqual(set(cached[0]), {'author', 'raw_author_name', 'raw_orcid', 'raw_affiliation_strings'})

    def test_no_contact_address_unless_configured(self):
        web = FakeWeb()
        self.run_tool(web)
        self.assertTrue(web.calls)
        self.assertEqual([p for _, p, _ in web.calls if p], [])
        self.assertNotIn('@', str([c[2] for c in web.calls]) + ''.join(c[0] for c in web.calls))


class GuardTests(unittest.TestCase):
    def run_main(self, dsn):
        clean = {k: v for k, v in os.environ.items() if k not in ('LITRIX_ALLOW_PROD', 'RENDER', 'GITHUB_ACTIONS')}
        with mock.patch.dict(os.environ, {**clean, 'DATABASE_URL': dsn}, clear=True), \
                mock.patch.object(sys, 'argv', ['x', '--tenant-slug', 'x']), \
                mock.patch.object(litrix_db, '_load_dotenv_once'), \
                mock.patch.object(litrix_db.psycopg2, 'connect') as connect, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(litrix_db.ProductionGuardError):
                tool.main()
        connect.assert_not_called()

    def test_empty_and_remote_targets_are_refused(self):
        self.run_main('')
        self.run_main('postgresql://u@db.example.invalid/x')

    def test_every_reason_has_a_text(self):
        import re
        with open(os.path.join(BACKEND, 'author_evidence.py'), encoding='utf-8') as f:
            source = f.read()
        used = set(re.findall(r"(?:STRONG|WEAK|NO_DATA), '(\w+)'(?!:)", source)) | set(re.findall(r"'reason': '(\w+)'", source))
        self.assertGreater(len(used), 10)
        # The others come from author_linking.py itself, the paper ones from the rules for new papers.
        self.assertEqual(used | {'lookup_failed', 'unlinked_by_hand', 'decided_in_review', 'scholar_profile_only',
                                 'researcher_id_other_name', 'researcher_id_differs', 'identifier_conflict',
                                 'middle_initial_differs', 'identifier_not_albaha', 'identifier_other_college',
                                 *author_linking.PAPER_REASONS}, set(tool.REASONS))


if __name__ == '__main__':
    unittest.main(verbosity=1)
