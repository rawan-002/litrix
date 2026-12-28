"""Automatic links need strong evidence; everything else goes to a person.

    cd backend
    python test_author_linking.py

Only on ::1:5433/litrix_mt_test. Every test runs in one transaction that is
rolled back, schema changes included. No network: Crossref is a dict.
"""
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [BACKEND, os.path.join(BACKEND, 'scrapers'), os.path.join(BACKEND, 'tools')]
# Explicit target first; some imported modules read a .env, so that is off.
os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'
os.environ.setdefault('SERP_API_KEY', 'not-a-key')  # the Scholar script exits without one; it is never called
import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False

import django  # noqa: E402
django.setup()
from django.db import connection, transaction  # noqa: E402
from rest_framework.test import APIRequestFactory, force_authenticate  # noqa: E402

import author_linking as al  # noqa: E402
import crossref_dates  # noqa: E402

# Several scripts re-wrap the console when imported, and dropping the wrapper
# before closes it. Import them here, one by one, and keep every wrapper.
_streams = []
for _name in ('orcid', 'scholar_new_papers', 'scrape_via_serpapi', 'author_affiliation', 'author_evidence', 'scopus_attribution_fix'):
    _streams += [sys.stdout, sys.stderr]
    __import__(_name)
_streams += [sys.stdout, sys.stderr]
sys.modules['author_affiliation'].ensure_albaha_detector()
import orcid  # noqa: E402
import scholar  # noqa: E402
import openalex_new_papers  # noqa: E402
import scholar_new_papers  # noqa: E402
import scrape_via_serpapi  # noqa: E402
from analytics import paper_submission_service, reconciliation_views as views  # noqa: E402
from analytics.disambiguation import pipeline  # noqa: E402

OURS = 'Faculty of Computing and Information, Al-Baha University, Al-Baha, Saudi Arabia'
MEDICINE = 'Faculty of Medicine, Al-Baha University, Al-Baha, Saudi Arabia'
CAIRO = 'Faculty of Computers, Cairo University, Egypt'
MINE, OTHER = '0000-0001-5109-3700', '0000-0002-1825-0097'
MIGRATION = os.path.join(BACKEND, 'migrations', '20261226_author_review_queue_members')


def ship(name, address=None, printed=None, profile=None, oa_id=None):
    return {'author': {'display_name': name, 'orcid': profile and f'https://orcid.org/{profile}',
                       'id': oa_id and f'https://openalex.org/{oa_id}'},
            'raw_author_name': name, 'raw_orcid': printed and f'https://orcid.org/{printed}',
            'raw_affiliation_strings': [address] if address else []}


class DbTest(unittest.TestCase):
    def setUp(self):
        self.atomic = transaction.atomic()
        self.atomic.__enter__()
        self.addCleanup(self._rollback)
        self.cur = connection.cursor()
        self.one('SELECT current_database(), inet_server_port()')
        self.assertEqual(self.row, ('litrix_mt_test', 5433))
        self.cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY 1 LIMIT 2')
        self.tenant, self.tenant2 = [r[0] for r in self.cur.fetchall()]
        self.crossref = {}
        self.n = 0
        self.openalex, self.titles, self.asked = {}, {}, []
        for name, fake in (('fetch_crossref', self._crossref), ('fetch_openalex', self._openalex),
                           ('search_crossref', self._titles)):
            p = patch.object(al, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.issue_years, self.works = {}, {}     # DOI: issue year / whole Crossref work

        def ask(doi):
            year = self.issue_years.get(doi)
            return self.works.get(doi, {'published-print': {'date-parts': [[year]]}} if year else None)
        p = patch.object(crossref_dates._lookup, 'ask', ask)
        p.start()
        self.addCleanup(p.stop)
        self.uid = self.user('Sami Harbi', MINE, 'A5000000001')

    def _rollback(self):
        transaction.set_rollback(True)
        self.atomic.__exit__(None, None, None)
        connection.close()

    def _crossref(self, doi):
        answer = self.crossref.get(doi, ())
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _openalex(self, key):
        self.asked.append(key)
        answer = self.openalex.get(key, {})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _titles(self, title):
        self.asked.append(title)
        answer = self.titles.get(title, [])
        if isinstance(answer, Exception):
            raise answer
        return answer

    def one(self, sql, *params):
        self.cur.execute(sql, params)
        self.row = self.cur.fetchone()
        return self.row[0] if self.row and len(self.row) == 1 else self.row

    def user(self, name, orcid_id=None, oa_id=None, tenant=None, user_type='Researcher'):
        self.n += 1
        uid = self.one('''INSERT INTO "Users" ("FirstName", "LastName", "ScholarDisplayName", "UserType", "Litrix_ID",
                                               "TenantID", "Orcid_ID", "AccountStatus")
                          VALUES (%s, %s, %s, %s, %s, %s, %s, 'Active') RETURNING "UserID"''',
                       name.split()[0], name.split()[-1], name, user_type, f'Lit-ALTST{self.n:02d}',
                       tenant or self.tenant, orcid_id)
        self.cur.execute('INSERT INTO "Researcher" ("UserID", "OpenAlex_AuthorID") VALUES (%s, %s)', [uid, oa_id])
        return uid

    def paper(self, tenant=None, excluded=None, source=None, details=None, verified=None, ships=None):
        self.n += 1
        return self.one('''INSERT INTO "ResearchPaper" ("TenantID", "Title", "NormalizedTitle", "DOI", "ExcludedReason",
                               "VerificationSource", "VerificationDetails", "AffiliationVerified", "RawData_Log")
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING "PaperID"''',
                        tenant or self.tenant, f'Linking test paper {self.n}', f'linking test paper {self.n}',
                        f'10.9999/link-{self.n}', excluded, source, details and json.dumps(details), verified,
                        json.dumps({'authorships': ships}) if ships else None)

    def author(self, paper, user=None, criteria='openalex_author_id', name='Sami Harbi'):
        return self.one('''INSERT INTO "Authors" ("UserID", "PaperID", "MappingCriteria", "AuthorNameRaw",
                               "MappingConfidence", "IsCorrespondingAuthor")
                           VALUES (%s, %s, %s, %s, 1, FALSE) RETURNING "AuthorLinkID"''', user, paper, criteria, name)

    def queue(self, paper, user, status='PENDING', reason='name_only', name='Sami Harbi'):
        return self.one('''INSERT INTO "AuthorReviewQueue" ("PaperID", "ScrapedName", "SuggestedUserID",
                               "SuggestedConfidence", "SuggestedCriteria", "Status")
                           VALUES (%s, %s, %s, 0, %s, %s) RETURNING "ReviewID"''', paper, name, user, reason, status)

    def work(self, *ships, paper=None):
        self.n += 1
        n = self.n
        doi = self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', paper) if paper \
            else f'10.9999/link-{n}'
        return {'title': f'Linking test paper {n}', 'doi': f'https://doi.org/{doi}', 'publication_year': 2026,
                'id': f'https://openalex.org/W99{n}', 'authorships': list(ships), 'primary_location': {}}

    def sync(self, work, user=None, **kw):
        member = al.load_member(connection.connection, user or self.uid)
        return orcid.sync_work(self.cur, work, member, 'openalex_author_id', tenant_id=self.tenant, **kw)

    def import_run(self, kind):
        return self.one('''INSERT INTO "ImportRun" ("TenantID", "ImportType", "Status") VALUES (%s, %s, 'RUNNING')
                           RETURNING "ImportRunID"''', self.tenant, kind)

    def linked(self, paper):
        self.cur.execute('SELECT "UserID" FROM "Authors" WHERE "PaperID" = %s AND "UserID" IS NOT NULL ORDER BY 1', [paper])
        return [r[0] for r in self.cur.fetchall()]

    def queued(self, paper):
        self.cur.execute('SELECT "SuggestedUserID", "Status", "SuggestedCriteria" FROM "AuthorReviewQueue" '
                         'WHERE "PaperID" = %s ORDER BY "ReviewID"', [paper])
        return self.cur.fetchall()

    def lock(self, paper):
        return self.one('SELECT "VerificationSource", "VerificationDetails" ? \'link_review\', "ExcludedReason" '
                        'FROM "ResearchPaper" WHERE "PaperID" = %s'.replace('?', 'OPERATOR(pg_catalog.?)'), paper)


STRONG = dict(address=OURS, printed=MINE)


class RuleTests(DbTest):
    def test_rule1_strong_evidence_links_with_the_real_author_order(self):
        for s in (ship('Sami Harbi', CAIRO, printed=MINE), ship('Sami Harbi', OURS, profile=MINE),
                  ship('S. Harbi', OURS, oa_id='A5000000001')):
            r = self.sync(self.work(ship('First Person', CAIRO), ship('Second Person', CAIRO), s))
            self.assertEqual((r['action'], self.linked(r['paper_id']), self.queued(r['paper_id'])),
                             ('linked', [self.uid], []))
            self.assertEqual(self.one('SELECT "AuthorOrder" FROM "Authors" WHERE "PaperID" = %s', r['paper_id']), 3)
            self.assertIsNone(self.lock(r['paper_id'])[0])

    def test_rule2_weak_and_not_albaha_is_not_stored(self):
        run = self.import_run('OPENALEX')
        for s in (ship('Sami Harbi', CAIRO, profile=MINE, oa_id='A5000000001'), ship('Sami Harbi', CAIRO)):
            work = self.work(s)
            for _ in range(2):  # the REJECTED record never stops a later evaluation
                r = self.sync(work, import_run_id=run, source_record_id=f'doi:{self.n}-{_}')
                self.assertEqual((r['action'], r['paper_id'], r['report']['printed_address']), ('report_only', None, CAIRO))
            self.assertIsNone(orcid.find_existing_paper(self.cur, work))
            better = {**work, 'authorships': [ship('Sami Harbi', **STRONG)]}
            self.assertEqual(self.sync(better)['action'], 'linked')
        self.assertEqual(self.one('SELECT COUNT(*) FROM "PaperImportRecord" WHERE "ImportRunID" = %s AND '
                                  '"OperationType" = \'REJECTED\' AND "PaperID" IS NULL', run), 4)

    def test_rule3_weak_or_no_data_is_stored_unlinked_and_queued(self):
        for ships, reason in (([ship('Sami Harbi', OURS)], 'name_only'),
                              ([ship('Sami Harbi', MEDICINE, profile=MINE)], 'hint_other_unit'),
                              ([ship('Sami Harbi', profile=MINE)], 'no_address'),
                              ([], 'no_author_list')):
            with self.subTest(reason=reason):
                r = self.sync(self.work(*ships))
                paper = r['paper_id']
                self.assertEqual((r['action'], self.linked(paper)), ('review', []))
                self.assertEqual(self.queued(paper), [(self.uid, 'PENDING', reason)])
                self.assertEqual(self.lock(paper), ('manual-review', True, None))
        # No author list: the member's own name is not passed off as printed.
        self.assertEqual(self.one('SELECT "ScrapedName" FROM "AuthorReviewQueue" WHERE "PaperID" = %s', paper), '')

    def test_rule4_link_coauthors_queues_a_name_and_links_strong(self):
        namesake, strong = self.user('Omar Zahrani'), self.user('Laila Ghamdi', OTHER)
        paper = self.paper(ships=[ship('Sami Harbi', CAIRO, printed=MINE), ship('Omar Zahrani', OURS),
                                  ship('Laila Ghamdi', OURS, printed=OTHER), ship('Some Stranger', CAIRO)])
        self.author(paper, self.uid)
        for expected in ((1, 1), (0, 0)):
            stats = pipeline.link_coauthors_for_paper(self.cur, paper, self.uid)
            self.assertEqual((stats['linked'], stats['queued']), expected)
        self.assertEqual(self.linked(paper), sorted([self.uid, strong]))
        self.assertEqual(self.queued(paper), [(namesake, 'PENDING', 'name_only')])
        self.assertEqual(self.one('SELECT "AuthorOrder" FROM "Authors" WHERE "UserID" = %s', strong), 3)
        self.assertEqual(self.one('SELECT string_agg("FullName", \',\') FROM "ExternalAuthors" WHERE "PaperID" = %s', paper),
                         'Some Stranger')

    def test_rule4_link_coauthors_ignores_a_namesake_elsewhere(self):
        self.user('Omar Zahrani')
        paper = self.paper(ships=[ship('Omar Zahrani', CAIRO)])
        stats = pipeline.link_coauthors_for_paper(self.cur, paper, 0)
        self.assertEqual((stats['linked'], stats['queued'], self.queued(paper)), (0, 0, []))

    def test_rule5_second_run_never_relinks_a_member_unlinked_by_hand(self):
        work = self.work(ship('Sami Harbi', **STRONG))
        paper = self.sync(work)['paper_id']
        self.cur.execute('UPDATE "Authors" SET "UserID" = NULL, "MappingCriteria" = %s WHERE "PaperID" = %s',
                         [f'unlinked_20261225_was_user_{self.uid}', paper])
        r = self.sync(work)
        self.assertEqual((r['action'], r['report']['reason'], self.linked(paper), self.queued(paper)),
                         ('blocked', 'unlinked_by_hand', [], []))
        self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s WHERE "PaperID" = %s',
                         [json.dumps({'authorships': work['authorships']}), paper])
        pipeline.link_coauthors_for_paper(self.cur, paper, 0)
        self.assertEqual((self.linked(paper), self.queued(paper)), ([], []))

    def test_rule5_another_member_may_still_be_linked(self):
        other = self.user('Omar Zahrani')
        paper = self.paper()
        self.author(paper, None, f'unlinked_20261225_was_user_{other}')
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', **STRONG), paper=paper))['action'], 'linked')

    def test_rule5_unlinked_row_without_a_member_sends_everyone_to_review(self):
        paper = self.paper()
        self.author(paper, None, 'unlinked_20261225')
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', **STRONG), paper=paper))['action'], 'review')
        self.assertEqual(self.linked(paper), [])

    def test_rule5_wrong_author_paper_is_never_linked_or_cleared(self):
        paper = self.paper(excluded='wrong_author')
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', **STRONG), paper=paper))['action'], 'review')
        self.assertEqual((self.linked(paper), self.lock(paper)[2]), ([], 'wrong_author'))
        self.assertEqual(self.queued(paper), [(self.uid, 'PENDING', 'printed_orcid')])

    def test_rule5_file_imports_are_blocked_too(self):
        by_hand, excluded, unknown, free = self.paper(), self.paper(excluded='wrong_author'), self.paper(), self.paper()
        self.author(by_hand, None, f'unlinked_20261225_was_user_{self.uid}')
        self.author(unknown, None, 'unlinked_20261225')
        self.assertEqual([al.link_blocked(self.cur, p, self.uid) for p in (by_hand, excluded, unknown, free)],
                         ['unlinked_by_hand', 'excluded_wrong_author', 'unlinked_by_hand', None])

    def middle(self, name):
        self.cur.execute('UPDATE "Users" SET "MiddleName" = %s WHERE "UserID" = %s', [name, self.uid])

    def test_another_middle_initial_waits_for_a_person(self):
        self.middle('Yahya')
        for s in (ship('S. I. Harbi', CAIRO, printed=MINE), ship('Sami I. Harbi', OURS, profile=MINE),
                  ship('Sami I. Harbi', OURS, oa_id='A5000000001')):
            with self.subTest(s['raw_author_name'], printed=s['raw_orcid']):
                r = self.sync(self.work(s))
                paper, waiting = r['paper_id'], [(self.uid, 'PENDING', 'middle_initial_differs')]
                self.assertEqual((r['action'], self.linked(paper), self.queued(paper)), ('review', [], waiting))
                self.assertEqual(self.lock(paper), ('manual-review', True, None))
                # Later the name is printed without the initial, or with the right one.
                for name in ('Sami Harbi', 'Sami Y. Harbi'):
                    self.assertEqual(self.sync(self.work(ship(name, **STRONG), paper=paper))['action'], 'review')
                    self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s WHERE "PaperID" = %s',
                                     [json.dumps({'authorships': [ship(name, **STRONG)]}), paper])
                    pipeline.link_coauthors_for_paper(self.cur, paper, 0)
                    self.assertEqual((self.linked(paper), self.queued(paper)), ([], waiting))
                self.assertEqual(al.link_blocked(self.cur, paper, self.uid), 'middle_initial_differs')
                self.assertIsNone(al.link_blocked(self.cur, paper, self.uid + 1))

    def test_no_or_the_same_middle_initial_links_as_before(self):
        for mine, printed in ((None, 'Sami I. Harbi'), ('Yahya', 'Sami Harbi'), ('Yahya', 'S. Y. Harbi')):
            with self.subTest(mine=mine, printed=printed):
                self.middle(mine)
                self.assertEqual(self.sync(self.work(ship(printed, **STRONG)))['action'], 'linked')

    def test_another_middle_initial_in_link_coauthors(self):
        self.middle('Yahya')
        paper = self.paper(ships=[ship('Sami I. Harbi', **STRONG)])
        stats = pipeline.link_coauthors_for_paper(self.cur, paper, 0)
        self.assertEqual((stats['linked'], stats['queued'], self.linked(paper)), (0, 1, []))
        self.assertEqual(self.queued(paper), [(self.uid, 'PENDING', 'middle_initial_differs')])

    def test_another_middle_initial_changes_a_waiting_suggestion_only(self):
        self.middle('Yahya')
        differs = ship('Sami I. Harbi', **STRONG)
        for reason, after in (('name_only', 'middle_initial_differs'), ('similar_title', 'similar_title')):
            paper = self.paper()
            self.queue(paper, self.uid, reason=reason)
            for s in (differs, ship('Sami Harbi', **STRONG)):
                self.assertEqual(self.sync(self.work(s, paper=paper))['action'], 'review')
            self.assertEqual((self.linked(paper), self.queued(paper)), ([], [(self.uid, 'PENDING', after)]))
        rejected, linked = self.paper(), self.paper()
        self.queue(rejected, self.uid, 'REJECTED')
        self.author(linked, self.uid, 'old_rule')
        self.assertEqual([self.sync(self.work(differs, paper=p))['action'] for p in (rejected, linked)],
                         ['blocked', 'already_linked'])
        self.assertEqual((self.queued(rejected), self.queued(linked), self.linked(linked)),
                         ([(self.uid, 'REJECTED', 'name_only')], [], [self.uid]))

    def test_rule6_existing_links_stay_as_they_are(self):
        paper = self.paper()
        link = self.author(paper, self.uid, 'old_rule')
        for s in (ship('Sami Harbi', CAIRO), ship('Sami Harbi', **STRONG)):
            self.assertEqual(self.sync(self.work(s, paper=paper))['action'], 'already_linked')
        self.assertEqual(self.one('SELECT "UserID", "MappingCriteria", "AuthorOrder" FROM "Authors" '
                                  'WHERE "AuthorLinkID" = %s', link), (self.uid, 'old_rule', None))
        self.assertEqual(self.queued(paper), [])

    def test_rule7_orcid_id_is_the_main_one(self):
        self.cur.execute('UPDATE "Researcher" SET "ORCID_ID" = %s WHERE "UserID" = %s', [OTHER, self.uid])
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', CAIRO, printed=MINE)))['action'], 'linked')
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', CAIRO, printed=OTHER)))['action'], 'report_only')

    def test_same_name_with_another_university_is_not_linked(self):
        paper = self.paper()
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', CAIRO, profile=MINE), paper=paper))['action'], 'report_only')
        self.assertEqual((self.linked(paper), self.queued(paper)), ([], []))

    def test_profile_orcid_with_a_different_printed_orcid_is_not_linked(self):
        r = self.sync(self.work(ship('Sami Harbi', OURS, printed=OTHER, profile=MINE)))
        self.assertEqual((r['action'], self.linked(r['paper_id'])), ('review', []))
        # The printed one may be known to Crossref only.
        work = self.work(ship('Sami Harbi', OURS, profile=MINE))
        self.crossref[work['doi'][16:]] = ({'given': 'Sami', 'family': 'Harbi', 'ORCID': OTHER},)
        r = self.sync(work)
        self.assertEqual((r['action'], self.linked(r['paper_id'])), ('review', []))

    def test_crossref_down_decides_nothing_for_a_profile_match(self):
        work = self.work(ship('Sami Harbi', OURS, profile=MINE))
        self.crossref[work['doi'][16:]] = al.LookupFailed('timeout')
        r = self.sync(work)
        self.assertEqual((r['action'], r['paper_id'], r['report']['reason']), ('report_only', None, 'lookup_failed'))
        self.crossref.clear()
        self.assertEqual(self.sync(work)['action'], 'linked')

    def test_two_members_with_one_name_are_both_suggested(self):
        twin = self.user('Sami Harbi')
        work = self.work(ship('Sami Harbi', OURS))
        paper = self.sync(work)['paper_id']
        self.sync(work, user=twin)
        self.assertEqual([q[0] for q in self.queued(paper)], [self.uid, twin])

    def test_a_decided_item_is_final_for_scripts(self):
        for status in ('REJECTED', 'SKIPPED'):
            paper = self.paper()
            self.queue(paper, self.uid, status)
            for s in (ship('Sami Harbi', OURS), ship('S. Harbi', OURS), ship('Sami Harbi', **STRONG)):
                self.assertEqual(self.sync(self.work(s, paper=paper))['action'], 'blocked')
            self.assertEqual((self.linked(paper), len(self.queued(paper))), ([], 1))

    def test_later_strong_link_releases_only_our_lock(self):
        for details, source in (({'link_review': {}}, None), ({'reason': 'doi'}, 'manual-review'), (None, 'manual-review')):
            paper = self.paper(source='manual-review', details=details)
            self.queue(paper, self.uid)
            self.assertEqual(self.sync(self.work(ship('Sami Harbi', **STRONG), paper=paper))['action'], 'linked')
            self.assertEqual(self.lock(paper)[0], source)
            self.assertFalse(self.lock(paper)[1])
            self.assertEqual(self.queued(paper)[0][1], 'CONFIRMED')

    def test_dry_run_decides_the_same_and_writes_nothing(self):
        for s, action in ((ship('Sami Harbi', **STRONG), 'linked'), (ship('Sami Harbi', OURS), 'review'),
                          (ship('Sami Harbi', CAIRO), 'report_only')):
            work = self.work(s)
            self.assertEqual(self.sync(work, apply=False)['action'], action)
            self.assertIsNone(orcid.find_existing_paper(self.cur, work))

    def test_member_of_another_tenant_is_not_suggested(self):
        paper = self.paper(tenant=self.tenant2)
        self.assertEqual(self.sync(self.work(ship('Sami Harbi', OURS), paper=paper))['action'], 'report_only')
        self.assertEqual(self.queued(paper), [])

    def test_doi_conflict_takes_over_our_lock(self):
        """After the DOI check flags the paper, Confirm must not release it."""
        paper = self.paper(source='manual-review', details={'link_review': {}})
        self.author(paper, self.user('Omar Zahrani'), name='Omar Zahrani')
        doi = self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', paper)
        self.assertTrue(paper_submission_service.detect_doi_identity_conflict(self.cur, doi, {
            'paper_title': 'Soil chemistry of volcanic islands', 'year': 1987,
            'authors': [{'name': 'Greta Lindqvist', 'position': 1}]}))
        self.assertEqual(self.lock(paper)[:2], ('manual-review', None))
        self.assertFalse(al.release_link_review_lock(self.cur, paper))

    def test_scopus_file_import_is_blocked(self):
        import scopus_attribution_fix as fix
        from psycopg2.extras import RealDictCursor
        blocked, free = self.paper(), self.paper()
        self.author(blocked, None, f'unlinked_20261225_was_user_{self.uid}')
        with connection.connection.cursor(cursor_factory=RealDictCursor) as cur:
            got = [fix.upsert_author_link(cur, self.uid, p, 'S Harbi', 1, False) for p in (blocked, free)]
        self.assertEqual((got, self.linked(blocked)), (['blocked', 'inserted'], []))

    def test_claiming_an_unlinked_row_keeps_who_was_unlinked(self):
        paper = self.paper()
        row = self.author(paper, None, f'unlinked_20261225_was_user_{self.uid}')
        al.keep_unlink_record(self.cur, row)
        self.assertEqual(self.queued(paper), [(self.uid, 'REJECTED', 'unlinked_by_hand')])


class QueueSchemaTests(DbTest):
    """Every insert into AuthorReviewQueue, before and after the migration."""

    def script(self, suffix):
        with open(MIGRATION + suffix, encoding='utf-8') as f:
            self.cur.execute(re.sub(r'(?m)^(BEGIN|COMMIT);$', '', f.read()))

    def test_every_insert_before_and_after_the_migration(self):
        twin = self.user('Sami Harbi')
        for suffix, twins in (('_rollback.sql', 1), ('.sql', 2), ('_rollback.sql', 1), ('.sql', 2)):
            with self.subTest(schema=suffix):
                self.script(suffix)
                paper = self.sync(self.work(ship('Sami Harbi', OURS + ' ' + 'x' * 400)))['paper_id']
                printed = self.one('SELECT LENGTH("ScrapedAffiliation") FROM "AuthorReviewQueue" WHERE "PaperID" = %s', paper)
                self.assertEqual(printed, 255 if twins == 1 else len(OURS) + 401)
                for _ in range(2):
                    al.enqueue(self.cur, paper, twin, 'name_only', {'name': 'Sami Harbi'})
                self.assertEqual(len(self.queued(paper)), twins)
                coauthors = self.paper(ships=[ship('Sami Harbi', OURS)])
                pipeline.link_coauthors_for_paper(self.cur, coauthors, 0)
                self.assertEqual(len(self.queued(coauthors)), twins)
                claimed = self.paper()
                al.keep_unlink_record(self.cur, self.author(claimed, None, f'unlinked_20261225_was_user_{twin}'))
                self.assertEqual(len(self.queued(claimed)), 1)
                self.cur.execute('DELETE FROM "AuthorReviewQueue" WHERE "PaperID" = ANY(%s)', [[paper, coauthors, claimed]])

    def test_rollback_refuses_to_drop_a_suggestion(self):
        self.script('.sql')
        paper = self.paper()
        self.queue(paper, self.uid)
        self.queue(paper, self.user('Sami Harbi'))
        with self.assertRaisesRegex(Exception, 'Rollback refused'), transaction.atomic():
            self.script('_rollback.sql')
        self.assertEqual(len(self.queued(paper)), 2)


class EndpointTests(DbTest):
    def setUp(self):
        super().setUp()
        self.admin_id = self.user('Page Admin', user_type='Admin')

    def call(self, view, method='get', data=None, tenant=None, user_type='Admin', **kw):
        request = getattr(APIRequestFactory(), method)('/x', data or {}, **({'format': 'json'} if method == 'post' else {}))
        force_authenticate(request, SimpleNamespace(
            user_id=self.admin_id, tenant_id=tenant or self.tenant, user_type=user_type, is_authenticated=True,
            is_active=True, has_permission=lambda *a: True))
        r = view(request, **kw)
        return r.status_code, r.data

    def decide(self, review, decision, **kw):
        return self.call(views.review_queue_decide, 'post', {'decision': decision}, review_id=review, **kw)

    def items(self, paper, status='PENDING', **kw):
        code, data = self.call(views.review_queue_list, data={'status': status, 'limit': 200}, **kw)
        self.assertEqual(code, 200)
        return [i for i in data['items'] if i['paperId'] == paper]

    def snapshot(self, paper):
        return (self.one('SELECT q::text FROM "AuthorReviewQueue" q WHERE "PaperID" = %s', paper),
                self.one('SELECT rp::text FROM "ResearchPaper" rp WHERE "PaperID" = %s', paper), self.linked(paper))

    def pending_for_verifier(self, paper):
        import affiliation_verifier as v
        return bool(v.fetch_pending_papers(connection.connection, None, None, False, False, paper_ids=[paper]))

    def test_confirm_links_and_the_verifier_sees_the_paper_again(self):
        paper = self.sync(self.work(ship('Sami Harbi', OURS)))['paper_id']
        self.assertFalse(self.pending_for_verifier(paper))
        item, = self.items(paper)
        self.assertEqual((item['scrapedName'], item['scrapedAffiliation'], item['suggestedUserId'], item['pubYear'],
                          item['reason']), ('Sami Harbi', OURS, self.uid, 2026, al.REASONS['name_only']))
        code, data = self.decide(item['reviewId'], 'CONFIRMED')
        self.assertEqual((code, data['verification'], self.linked(paper)), (200, 'will_verify', [self.uid]))
        self.assertEqual(self.lock(paper), (None, None, None))
        self.assertTrue(self.pending_for_verifier(paper))

    def test_confirm_leaves_a_lock_that_is_not_ours(self):
        paper = self.paper(source='manual-review', details={'doi_conflict': 1})
        code, data = self.decide(self.queue(paper, self.uid), 'CONFIRMED')
        self.assertEqual((code, data['verification'], self.lock(paper)[0]), (200, 'needs_manual_review', 'manual-review'))
        self.assertEqual(self.linked(paper), [self.uid])

    def test_confirm_never_touches_an_existing_verdict(self):
        paper = self.paper(source='manual-review', details={'link_review': {}}, verified=True)
        self.assertEqual(self.decide(self.queue(paper, self.uid), 'CONFIRMED')[1]['verification'], 'unchanged')
        self.assertEqual(self.lock(paper)[0], 'manual-review')

    def test_confirm_without_a_suggested_member_changes_nothing(self):
        for user in (None, self.user('Foreign Member', tenant=self.tenant2)):
            paper = self.paper(source='manual-review', details={'link_review': {}})
            review = self.queue(paper, user)
            before = self.snapshot(paper)
            code, data = self.decide(review, 'CONFIRMED')
            self.assertEqual((code, data['error']), (400, 'no_suggested_user'))
            self.assertEqual(self.snapshot(paper), before)

    def test_reject_excludes_only_a_paper_nobody_is_linked_to(self):
        alone, shared = self.paper(), self.paper()
        self.author(shared, self.user('Omar Zahrani'))
        for paper, excluded in ((alone, True), (shared, False)):
            code, data = self.decide(self.queue(paper, self.uid), 'REJECTED')
            self.assertEqual((code, data['paperExcluded'], self.lock(paper)[2]),
                             (200, excluded, 'wrong_author' if excluded else None))
            self.assertNotIn(self.uid, self.linked(paper))

    def test_skip_then_confirm_but_a_confirmed_item_is_closed(self):
        review = self.queue(self.paper(), self.uid)
        self.assertEqual([self.decide(review, d)[0] for d in ('SKIPPED', 'CONFIRMED', 'REJECTED')], [200, 200, 409])

    def test_wrong_author_items_are_listed_and_confirm_clears_the_exclusion(self):
        paper = self.paper(excluded='wrong_author')
        review = self.queue(paper, self.uid)
        self.assertTrue(self.items(paper)[0]['excludedAsWrongAuthor'])
        self.assertEqual(self.decide(review, 'CONFIRMED')[0], 200)
        self.assertEqual((self.linked(paper), self.lock(paper)[2]), ([self.uid], None))

    def test_other_exclusions_stay_hidden_and_cannot_be_decided(self):
        paper = self.paper(excluded='preprint')
        review = self.queue(paper, self.uid)
        self.assertEqual((self.items(paper), self.decide(review, 'CONFIRMED')[0]), ([], 404))
        self.assertEqual((self.linked(paper), self.queued(paper)[0][1]), ([], 'PENDING'))

    def test_no_author_list_shows_no_printed_name(self):
        item, = self.items(self.sync(self.work())['paper_id'])
        self.assertEqual((item['hasAuthorList'], item['scrapedName'], item['suggestedName']), (False, None, 'Sami Harbi'))

    def test_a_link_removed_by_hand_can_be_restored_by_an_admin(self):
        paper = self.paper(excluded='wrong_author')
        row = self.author(paper, None, f'unlinked_20261225_was_user_{self.uid}')
        item, = self.items(paper, 'REJECTED')
        self.assertEqual((item['authorLinkId'], item['status'], item['suggestedUserId']), (row, 'UNLINKED', self.uid))
        self.assertEqual(self.call(views.review_unlinked_confirm, 'post', author_link_id=row, tenant=self.tenant2)[0], 404)
        self.assertEqual(self.call(views.review_unlinked_confirm, 'post', author_link_id=row)[0], 200)
        self.assertEqual(self.one('SELECT "AuthorLinkID", "UserID" FROM "Authors" WHERE "PaperID" = %s', paper), (row, self.uid))
        self.assertIsNone(self.lock(paper)[2])
        self.assertEqual(self.items(paper, 'REJECTED'), [])

    def test_confirming_a_queue_item_reuses_the_unlinked_row(self):
        paper = self.paper()
        self.author(paper, None, f'unlinked_20261225_was_user_{self.uid}')
        self.decide(self.queue(paper, self.uid, 'REJECTED'), 'CONFIRMED')
        self.assertEqual(self.one('SELECT COUNT(*), MAX("UserID") FROM "Authors" WHERE "PaperID" = %s', paper), (1, self.uid))

    def test_admin_only_and_own_tenant_only(self):
        paper = self.paper()
        review = self.queue(paper, self.uid)
        row = self.author(paper, None, f'unlinked_20261225_was_user_{self.uid}')
        for role in ('Researcher', 'Dean', 'HoD', 'SuperAdmin'):  # has_permission() says yes to everything
            self.assertEqual([self.call(views.review_queue_list, user_type=role)[0],
                              self.call(views.review_queue_stats, user_type=role)[0],
                              self.decide(review, 'CONFIRMED', user_type=role)[0],
                              self.call(views.review_unlinked_confirm, 'post', author_link_id=row, user_type=role)[0]],
                             [403] * 4)
        self.assertEqual(self.items(paper, 'ALL', tenant=self.tenant2), [])
        before = self.snapshot(paper)
        self.assertEqual(self.decide(review, 'CONFIRMED', tenant=self.tenant2)[0], 404)
        self.assertEqual(self.snapshot(paper), before)

    # -- paging ---------------------------------------------------------------

    def page(self, status, cursor=None, tenant=None, **data):
        if cursor is not None:
            data['cursor'] = cursor
        code, body = self.call(views.review_queue_list, data={'status': status, **data}, tenant=tenant)
        self.assertEqual(code, 200, body)
        self.assertEqual(set(body), {'items', 'nextCursor'})
        return [('q', i['reviewId']) if i['reviewId'] else ('u', i['authorLinkId']) for i in body['items']], body['nextCursor']

    def pages(self, status, between=None, **kw):
        """Every page until nextCursor is null. between(page) runs after each one."""
        out, cursor = [], None
        while True:
            got, cursor = self.page(status, cursor, **kw)
            out.append(got)
            if not cursor:
                return out
            self.assertLess(len(out), 20)
            if between:
                between(got)

    def fill(self, queued, status='PENDING', unlinked=0):
        """An otherwise empty tenant's lists, newest first."""
        self.cur.execute('DELETE FROM "AuthorReviewQueue"')
        rows = [('q', self.queue(self.paper(), self.uid, status)) for _ in range(queued)]
        links = [('u', self.author(self.paper(), None, f'unlinked_20261225_was_user_{self.uid}')) for _ in range(unlinked)]
        return rows[::-1] + links[::-1]

    def test_pages_of_20_without_a_gap_or_a_repeat(self):
        expected = self.fill(45)
        pages = self.pages('PENDING')
        self.assertEqual([len(p) for p in pages], [20, 20, 5])
        self.assertEqual(sum(pages, []), expected)

    def test_deciding_items_between_pages_skips_nothing(self):
        expected = self.fill(45)

        def decide_some(page):
            for (_, review), decision in zip(page[::2] + page[-1:], ['CONFIRMED', 'REJECTED', 'SKIPPED'] * 7):
                self.assertEqual(self.decide(review, decision)[0], 200)
        # 11 decisions per page, the item the cursor points at included.
        self.assertEqual(sum(self.pages('PENDING', decide_some), []), expected)

    def test_new_items_do_not_disturb_the_next_page(self):
        expected = self.fill(25)
        got = self.pages('PENDING', lambda _: self.queue(self.paper(), self.uid))
        self.assertEqual(sum(got, []), expected)

    def test_one_page_crosses_from_queue_rows_to_unlinked_rows(self):
        for status in ('REJECTED', 'ALL'):
            expected = self.fill(25, 'REJECTED', unlinked=40) if status == 'REJECTED' else expected
            pages = self.pages(status)
            self.assertEqual([len(p) for p in pages], [20, 20, 20, 5])
            self.assertEqual([kind for kind, _ in pages[1]], ['q'] * 5 + ['u'] * 15)
            self.assertEqual(sum(pages, []), expected)

    def test_linking_unlinked_members_again_between_pages_skips_nothing(self):
        expected = self.fill(5, 'REJECTED', unlinked=40)

        def relink(page):
            for kind, link in page[-3:]:
                self.assertEqual((kind, self.call(views.review_unlinked_confirm, 'post', author_link_id=link)[0]), ('u', 200))
        self.assertEqual(sum(self.pages('REJECTED', relink), []), expected)

    def test_exact_multiples_of_20_have_no_empty_last_page(self):
        self.fill(40)
        self.assertEqual([len(p) for p in self.pages('PENDING')], [20, 20])
        expected = self.fill(20, 'REJECTED', unlinked=20)  # the first part ends exactly with the page
        first, cursor = self.page('REJECTED')
        self.assertEqual((len(first), cursor), (20, f'q-{first[-1][1]}'))
        self.assertEqual(sum(self.pages('REJECTED'), []), expected)
        self.assertEqual([len(p) for p in self.pages('PENDING')], [0])

    def test_invalid_cursor_is_refused(self):
        for status, cursor in [('REJECTED', c) for c in ('', 'x', '5', 'q-', 'q-0', 'q--1', 'q-1 ', 'q-1\n', 'z-1', 'q-٣',
                                                         'q-2147483648', "q-1' OR 1=1", 'Q-1')] + [('PENDING', 'u-1')]:
            with self.subTest(status=status, cursor=cursor):
                code, body = self.call(views.review_queue_list, data={'status': status, 'cursor': cursor})
                self.assertEqual((code, body), (400, {'error': 'invalid_cursor'}))

    def test_a_cursor_never_opens_another_tenant_or_a_non_admin(self):
        self.fill(25, 'REJECTED', unlinked=5)
        _, cursor = self.page('REJECTED')
        for c in (None, cursor, 'q-2147483647', 'u-2147483647'):
            self.assertEqual(self.page('REJECTED', c, tenant=self.tenant2), ([], None))
            data = {'status': 'REJECTED', **({'cursor': c} if c else {})}
            self.assertEqual(self.call(views.review_queue_list, data=data, user_type='Dean')[0], 403)

    def test_stats_count_wrong_author_items(self):
        before = self.call(views.review_queue_stats)[1]['pending']
        self.queue(self.paper(excluded='wrong_author'), self.uid)
        self.queue(self.paper(excluded='preprint'), self.uid)
        self.assertEqual(self.call(views.review_queue_stats)[1]['pending'], before + 1)


class SharedConnection:
    """The test's own connection for a script that opens, commits and closes
    its own, so everything is still rolled back."""

    def cursor(self):
        return connection.connection.cursor()

    def commit(self):
        pass

    rollback = close = commit


def everything(test):
    """Row count and content of every table an importer writes to."""
    return [test.one(f'SELECT count(*), md5(string_agg(t::text, \'|\' ORDER BY t::text)) FROM "{t}" t')
            for t in ('ResearchPaper', 'Authors', 'AuthorReviewQueue', 'ImportRun', 'PaperImportRecord', 'Researcher',
                      'PaperFieldProvenance', 'Journals')]


NON_PAPERS = ('software', 'dataset', 'paratext', 'supplementary-materials', 'peer-review', 'erratum', 'retraction', 'study-registration')


class NonPaperTests(DbTest):
    """Works whose OpenAlex type says they are not a paper."""

    def typed(self, kind, *ships, doi=None, **kw):
        work = {**self.work(*(ships or [ship('Sami Harbi', **STRONG)]), **kw), 'type': kind}
        if doi:
            work['doi'] = f'https://doi.org/{doi}'
        if kind is None:
            del work['type']
        return work

    def stored_row(self, work):
        return self.one('SELECT rp::text FROM "ResearchPaper" rp WHERE LOWER("DOI") = %s', orcid.work_doi(work))

    def test_each_type_is_not_stored(self):
        before = everything(self)
        for kind in NON_PAPERS:
            with self.subTest(type=kind):
                work = self.typed(kind, doi=f'10.5281/zenodo.{kind}')
                for apply in (False, True):
                    r = self.sync(work, apply=apply)
                    self.assertEqual((r['action'], r['reason'], r['paper_id'], r['was_new']),
                                     ('skipped', 'openalex_type', None, False))
                self.assertEqual(orcid.upsert_work(self.cur, work, self.uid), (None, False))
        self.assertEqual(everything(self), before)

    def test_zenodo_article_and_missing_type_are_stored_as_before(self):
        for n, kind in enumerate(('article', None, 'something-new')):
            with self.subTest(type=kind):
                work = self.typed(kind, doi=f'10.5281/zenodo.99{n}')
                r = self.sync(work)
                self.assertEqual((r['action'], r['was_new'], self.linked(r['paper_id'])), ('linked', True, [self.uid]))
                self.assertIsNone(self.lock(r['paper_id'])[2])
                paper, new = orcid.upsert_work(self.cur, self.typed(kind), self.uid)
                self.assertTrue(paper and new)

    def test_a_stored_paper_stays_as_it_is(self):
        for kind in NON_PAPERS:
            with self.subTest(type=kind):
                paper = self.paper()  # no abstract, journal or OpenAlex ID: a sync would fill them
                work = {**self.typed(kind, paper=paper), 'cited_by_count': 7, 'abstract_inverted_index': {'Text': [0]}}
                before = everything(self)
                r = self.sync(work)
                self.assertEqual((r['action'], r['paper_id']), ('skipped', paper))
                self.assertEqual(orcid.upsert_work(self.cur, work, self.uid), (paper, False))
                self.assertEqual(everything(self), before)
                self.assertEqual(self.sync({**work, 'type': 'article'})['action'], 'linked')  # the same work as a paper
                self.assertNotEqual(everything(self), before)

    def test_same_title_never_gives_a_stored_paper_the_software_doi(self):
        paper = self.paper()
        title = self.one('UPDATE "ResearchPaper" SET "DOI" = NULL WHERE "PaperID" = %s RETURNING "Title"', paper)
        self.assertEqual(self.sync({**self.typed('software'), 'title': title})['paper_id'], paper)
        self.assertIsNone(self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', paper))

    def run_openalex(self, works, *mode):
        shared, out = SharedConnection(), io.StringIO()
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(out), \
                patch.multiple(openalex_new_papers, db=lambda: shared, REPORTS_DIR=Path(folder),
                               openalex_get=lambda *a, **k: {'works_count': len(works)},
                               openalex_works_with_status=lambda a: (works, openalex_new_papers.PAGINATION_COMPLETE)), \
                patch.object(openalex_new_papers.import_provenance, 'create_and_commit_import_run_psycopg2',
                             lambda *a, **k: self.import_run('OPENALEX')), \
                patch.object(openalex_new_papers.import_provenance, 'close_import_run_with_aggregate_counts_psycopg2'), \
                patch.object(sys, 'argv', ['x', *mode, '--user', str(self.uid)]):
            openalex_new_papers.main()
            report, = Path(folder).glob('*.json')
            return json.loads(report.read_text(encoding='utf-8'))['runs'][0], out.getvalue()

    def test_openalex_run_lists_skipped_and_new_works(self):
        stored = self.paper()
        works = [self.typed('article', doi='10.9999/first'),
                 self.typed('article', ship('Sami Harbi', OURS)), self.typed(None, ship('Sami Harbi', CAIRO)),
                 self.typed('software', doi='10.5281/zenodo.2'), {**self.typed('article'), 'title': 'Table of Contents'},
                 self.typed('dataset', paper=stored), self.typed('article', paper=self.paper())]
        for work, title in zip(works, ('Honey of the south', 'Rain over mountains', 'A bridge in Cairo')):
            work['title'] = title  # very similar titles would be held
        expected = [('linked', 'article'), ('review', 'article'), ('report_only', None), ('skipped', 'software'),
                    ('skipped', 'article')]
        before = everything(self)
        dry, printed = self.run_openalex(works, '--dry-run')
        self.assertEqual(everything(self), before)

        self.assertEqual([(n['decision'], n['type']) for n in dry['new_works']], expected)
        self.assertEqual(dry['new_works'][0], {'title': works[0]['title'], 'doi': '10.9999/first', 'year': 2026,
                                               'type': 'article', 'decision': 'linked', 'reason': None})
        self.assertEqual((dry['papers_new'], dry['papers_updated'], dry['papers_skipped']), (2, 1, 3))
        self.assertEqual([(s['title'], s['doi'], s['type'], s['reason'], s['paper_id']) for s in dry['skipped_works']], [
            (works[3]['title'], '10.5281/zenodo.2', 'software', 'openalex_type', None),
            ('Table of Contents', orcid.work_doi(works[4]), 'article', 'title_pattern', None),
            (works[5]['title'], orcid.work_doi(works[5]), 'dataset', 'openalex_type', stored)])
        for text in ('New works: 5', 'Skipped works: 3', '10.5281/zenodo.2 | type software', f'PaperID {stored} is stored'):
            self.assertIn(text, printed)

        applied, printed = self.run_openalex(works, '--apply')
        self.assertEqual((applied['papers_new'], applied['papers_skipped'], applied['papers_failed'],
                          applied['skipped_works']), (2, 3, 0, dry['skipped_works']))
        self.assertIn('Skipped works: 3', printed)
        self.assertEqual([bool(self.stored_row(w)) for w in works], [True, True, False, False, False, True, True])

    def test_orcid_sync_lists_skipped_works(self):
        shared, out = SharedConnection(), io.StringIO()
        works = [self.typed('software', doi='10.5281/zenodo.3'), self.typed('article')]
        with patch.object(orcid, 'db', lambda: shared), redirect_stdout(out):
            orcid.mode_sync(works, self.uid, 'orcid_lookup', orcid=MINE)
        self.assertIn('10.5281/zenodo.3 | type software', out.getvalue())
        self.assertIn('new=1 existing=0 linked=1 failed=0 duplicate_in_run=0 skipped_non_paper=1', out.getvalue())
        self.assertEqual([bool(self.stored_row(w)) for w in works], [False, True])


class ScholarMemberTests(DbTest):
    """openalex_new_papers.py --include-scholar-members. OpenAlex is a dict of
    works per author ID; only the members made here are in the run."""

    def setUp(self):
        super().setUp()
        self.cur.execute('UPDATE "Users" SET "Scholar_ID" = %s, "IsActive" = TRUE WHERE "UserID" = %s',
                         ['both-ids', self.uid])
        self.only_openalex = self.user('Omar Zahrani', OTHER, 'A5000000002')
        self.inactive = self.user('Laila Ghamdi', None, 'A5000000003')
        self.no_openalex = self.user('Huda Omari')
        self.cur.execute('UPDATE "Users" SET "IsActive" = ("UserID" <> %s) WHERE "UserID" IN (%s, %s, %s)',
                         [self.inactive, self.only_openalex, self.inactive, self.no_openalex])
        self.mine = {self.uid, self.only_openalex, self.inactive, self.no_openalex}
        self.works = {}

    def eligible(self, *args):
        return {r[0] for r in openalex_new_papers._eligible_researchers(self.cur, *args)} & self.mine

    def article(self, title, *ships, doi=None):
        work = {**self.work(*(ships or [ship('Sami Harbi', **STRONG)])), 'title': title, 'type': 'article'}
        work['doi'] = doi and f'https://doi.org/{doi}'
        return work

    def scholar_paper(self, title, link=True, excluded=None):
        """As the Scholar importer stores one: no DOI, no OpenAlex ID."""
        paper = self.paper(excluded=excluded)
        self.cur.execute('UPDATE "ResearchPaper" SET "Title" = %s, "NormalizedTitle" = %s, "DOI" = NULL, '
                         '"Source" = \'Scholar\' WHERE "PaperID" = %s', [title, orcid.normalize_title(title), paper])
        if link:
            self.author(paper, self.uid, al.SCHOLAR)
        return paper

    def run_script(self, *mode):
        """(the whole JSON report, output). Other rows of the test database are left out."""
        shared, out, real = SharedConnection(), io.StringIO(), openalex_new_papers._eligible_researchers
        op = openalex_new_papers
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(out), \
                patch.multiple(op, db=lambda: shared, REPORTS_DIR=Path(folder), INTER_RESEARCHER_SLEEP=0,
                               _eligible_researchers=lambda *a: [r for r in real(*a) if r[0] in self.mine],
                               openalex_get=lambda path, *a, **k: {'works_count': len(self.works.get(path[8:], []))},
                               openalex_works_with_status=lambda a: (self.works.get(a, []), op.PAGINATION_COMPLETE)), \
                patch.object(op.import_provenance, 'create_and_commit_import_run_psycopg2',
                             lambda *a, **k: self.import_run('OPENALEX')), \
                patch.object(op.import_provenance, 'close_import_run_with_aggregate_counts_psycopg2'), \
                patch.object(sys, 'argv', ['x', *mode]):
            op.main()
            report, = Path(folder).glob('*.json')
            return json.loads(report.read_text(encoding='utf-8')), out.getvalue()

    FLAG = '--include-scholar-members'

    def test_a_member_with_both_ids_is_covered_only_with_the_flag(self):
        self.assertEqual(self.eligible(), {self.only_openalex, self.inactive})  # as before the flag
        self.assertEqual(self.eligible(None, True), {self.uid, self.only_openalex})
        self.assertEqual((self.eligible(self.uid), self.eligible(self.uid, True)), (set(), {self.uid}))
        self.assertEqual(self.eligible(self.inactive, True), set())

        self.works = {'A5000000001': [self.article('A paper only OpenAlex knows', doi='10.9999/both-1')]}
        user = ('--user', str(self.uid))
        for mode in ('--dry-run', '--apply'):
            self.assertEqual(self.run_script(mode)[0]['runs'][0]['researcher_id'], self.only_openalex)
            self.assertEqual(self.run_script(mode, *user)[0]['runs'], [])
        self.assertIsNone(orcid.find_existing_paper(self.cur, self.works['A5000000001'][0]))
        report, _ = self.run_script('--apply', self.FLAG, *user)
        self.assertEqual([(r['researcher_id'], r['papers_new']) for r in report['runs']], [(self.uid, 1)])
        paper = orcid.find_existing_paper(self.cur, self.works['A5000000001'][0])[0]
        self.assertEqual(self.linked(paper), [self.uid])

    def test_a_scholar_paper_without_a_doi_is_matched_by_title(self):
        paper = self.scholar_paper('Deep Learning for Crop Yields: A Review')
        self.works = {'A5000000001': [self.article('Deep learning for crop yields - a review', doi='10.9999/crop'),
                                      self.article('DEEP LEARNING FOR CROP YIELDS: A REVIEW', doi='10.9999/crop')]}
        # The first differs in punctuation that leaves two spaces, so only a person can say it is the same.
        dry, _ = self.run_script('--dry-run', self.FLAG)
        self.assertEqual([n['title'] for n in dry['new_works']], ['Deep learning for crop yields - a review'])
        self.assertEqual([(s['paper_id'], s['similarity']) for h in dry['held_works'] for s in h['similar']],
                         [(paper, 1.0)])
        self.works['A5000000001'].pop(0)
        self.assertEqual(self.run_script('--dry-run', self.FLAG)[0]['new_works'], [])
        applied, _ = self.run_script('--apply', self.FLAG)
        mine, = [r for r in applied['runs'] if r['researcher_id'] == self.uid]
        self.assertEqual((mine['papers_new'], mine['papers_updated']), (0, 1))
        self.assertEqual(orcid.find_existing_paper(self.cur, self.works['A5000000001'][0])[0], paper)
        self.assertEqual(self.linked(paper), [self.uid])

    def test_excluded_and_unlinked_papers_stay_as_they_are(self):
        excluded = self.scholar_paper('An excluded paper about water', excluded='not_a_paper')
        wrong = self.scholar_paper('Somebody else wrote this one', link=False, excluded='wrong_author')
        unlinked = self.scholar_paper('A paper unlinked by hand', link=False)
        self.author(unlinked, None, f'unlinked_20261225_was_user_{self.uid}')
        papers = [excluded, wrong, unlinked]
        self.works = {'A5000000001': [self.article(t) for t in (
            'An excluded paper about water', 'Somebody else wrote this one', 'A paper unlinked by hand')]}

        def state():
            self.cur.execute('SELECT "PaperID", "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID" = ANY(%s) '
                             'ORDER BY 1', [papers])
            return self.cur.fetchall(), [self.linked(p) for p in papers], self.one('SELECT count(*) FROM "ResearchPaper"')

        before = state()
        for mode in ('--dry-run', '--apply', '--apply'):
            report, _ = self.run_script(mode, self.FLAG)
            mine, = [r for r in report['runs'] if r['researcher_id'] == self.uid]
            self.assertEqual((mine['papers_new'], mine['papers_blocked'], mine['papers_failed']), (0, 1, 0))
            self.assertEqual(state(), before)
        self.assertEqual(self.queued(unlinked), [])

    def test_similar_new_works_are_held_and_listed_with_the_paper_id(self):
        near = self.scholar_paper('Machine learning methods for predicting water quality in arid region')
        cut = self.scholar_paper('A comprehensive survey of blockchain', excluded='preprint')
        by_hand = self.scholar_paper('Effects of altitude on honey production in Al-Baha', link=False)
        self.author(by_hand, None, f'unlinked_20261225_was_user_{self.uid}')
        waiting = self.scholar_paper('Smart irrigation using low cost sensors', link=False)
        self.queue(waiting, self.uid)
        elsewhere = self.scholar_paper('Security of wireless body area networks', link=False)
        self.author(elsewhere, self.only_openalex)
        titles = ['Machine-learning methods for predicting water quality in arid regions',
                  'A comprehensive survey of blockchain: consensus, privacy and applications',
                  'Effect of altitude on honey production in Al-Baha', 'Smart irrigation using low-cost sensors',
                  'Security of wireless body area network', 'Something else entirely']
        self.works = {'A5000000001': [self.article(t) for t in titles]}
        count = self.one('SELECT count(*) FROM "ResearchPaper"')
        dry, printed = self.run_script('--dry-run', self.FLAG)
        self.assertEqual([n['decision'] for n in dry['new_works']], ['held'] * 4 + ['linked'] * 2)
        applied, applied_printed = self.run_script('--apply', self.FLAG)
        for report, text in ((dry, printed), (applied, applied_printed)):
            self.assertEqual([(h['title'], [s['paper_id'] for s in h['similar']]) for h in report['held_works']],
                             list(zip(titles, [[near], [cut], [by_hand], [waiting]])))
            self.assertEqual({(h['user_id'], h['member']) for h in report['held_works']}, {(self.uid, 'Sami Harbi')})
            self.assertEqual(report['held_works'][1]['similar'][0]['excluded_reason'], 'preprint')
            mine = report['runs'][0]
            self.assertEqual((mine['papers_new'], mine['papers_held'], mine['papers_failed']), (2, 4, 0))
            for paper in (near, cut, by_hand, waiting):
                self.assertIn(f'PaperID {paper} (', text)
            self.assertNotIn(f'PaperID {elsewhere} (', text)
        self.assertEqual(self.one('SELECT count(*) FROM "ResearchPaper"'), count + 2)
        self.assertEqual(self.records(), {'CREATED': 2, 'DUPLICATE_CANDIDATE': 4})

    def records(self):
        """{OperationType: rows} of the last run."""
        self.cur.execute('SELECT "OperationType", count(*) FROM "PaperImportRecord" WHERE "ImportRunID" = '
                         '(SELECT max("ImportRunID") FROM "ImportRun") GROUP BY 1')
        return dict(self.cur.fetchall())

    def both_modes(self, *mode):
        """The dry run and then --apply, after checking that they say the same."""
        dry, _ = self.run_script('--dry-run', *mode)
        applied, _ = self.run_script('--apply', *mode)
        for a, b in zip(dry['runs'], applied['runs'], strict=True):
            for key in ('researcher_id', 'papers_new', 'papers_updated', 'papers_to_review', 'papers_report_only',
                        'papers_blocked', 'papers_skipped', 'papers_held', 'papers_failed'):
                self.assertEqual(a[key], b[key], (a['researcher_id'], key))
            self.assertEqual([h['title'] for h in a['held_works']], [h['title'] for h in b['held_works']])
            self.assertEqual([(f['new_doi'], f['stored_title']) for f in a['doi_fills']],
                             [(f['new_doi'], f['stored_title']) for f in b['doi_fills']])
        return dry, applied

    def shared_paper(self, title, omar=None, sami=None, **kw):
        return self.article(title, sami or ship('Sami Harbi', OURS, printed=MINE, oa_id='A5000000001'),
                            omar or ship('Omar Zahrani', OURS, printed=OTHER, oa_id='A5000000002'), **kw)

    def test_two_members_on_one_new_paper_are_both_judged(self):
        for n, (mode, topic) in enumerate((((self.FLAG,), 'desert plants'), ((), 'network security'))):  # flag on, off
            with self.subTest(mode=mode):
                if not mode:
                    self.cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL WHERE "UserID" = %s', [self.uid])
                strong = self.shared_paper(f'Alpha study of {topic}', doi=f'10.9999/two-{n}')
                review = self.shared_paper(f'Beta survey, {topic} revisited', ship('Omar Zahrani', OURS))
                second_only = self.shared_paper(f'Gamma report about {topic} in Cairo',
                                                sami=ship('Sami Harbi', CAIRO))
                works = [strong, review, second_only]
                # A repeat in one member's own list is still skipped.
                self.works = {'A5000000001': works + [strong], 'A5000000002': works}
                before = everything(self)
                self.run_script('--dry-run', *mode)
                self.assertEqual(everything(self), before)
                dry, applied = self.both_modes(*mode)
                s, o = self.uid, self.only_openalex
                self.assertEqual([(x['user_id'], x['title'][:4], x['decision']) for x in dry['new_works']], [
                    (s, 'Alph', 'linked'), (s, 'Beta', 'linked'), (s, 'Gamm', 'report_only'),
                    (o, 'Alph', 'linked'), (o, 'Beta', 'review'), (o, 'Gamm', 'linked')])
                papers = [orcid.find_existing_paper(self.cur, w)[0] for w in works]
                self.assertEqual([self.linked(p) for p in papers], [[s, o], [s], [o]])
                self.assertEqual(self.queued(papers[1]), [(o, 'PENDING', 'name_only')])
                self.assertEqual([(r['papers_new'], r['papers_updated'], r['papers_failed']) for r in applied['runs']
                                  if r['researcher_id'] in (s, o)], [(2, 0, 0), (1, 2, 0)])
                # One record per member and work, every SourceRecordID once.
                self.assertEqual(self.records(), {'CREATED': 3, 'REJECTED': 1, 'SKIPPED': 2})
                self.assertEqual(self.one('SELECT count(*) FROM "PaperImportRecord" WHERE "SourceRecordID" = %s',
                                          f'doi:10.9999/two-{n}|user:{o}'), 1)

    def test_a_failure_for_the_second_member_does_not_hang(self):
        """The failure is recorded on a connection of its own; under the first
        member's SourceRecordID it would wait for ever."""
        work = self.shared_paper('A shared paper that fails once', doi='10.9999/fails')
        self.works = {'A5000000001': [work], 'A5000000002': [work]}
        failed, real = [], orcid.link_author

        def link(cur, user_id, *args, **kw):
            if user_id == self.only_openalex:
                raise RuntimeError('injected')
            return real(cur, user_id, *args, **kw)

        with patch.object(openalex_new_papers, 'link_author', link), \
                patch.object(openalex_new_papers.import_provenance, 'record_failure_independently_psycopg2',
                             lambda db, run, tenant, user, source, *a: failed.append((user, source))):
            report, _ = self.run_script('--apply', self.FLAG)
        self.assertEqual(failed, [(self.only_openalex, f'doi:10.9999/fails|user:{self.only_openalex}')])
        self.assertEqual([r['papers_failed'] for r in report['runs']], [0, 1])
        self.assertEqual(self.linked(orcid.find_existing_paper(self.cur, work)[0]), [self.uid])

    def test_two_similar_new_works_in_one_run(self):
        first = self.shared_paper('Predicting rainfall in the south west of the Kingdom', doi='10.9999/rain-1')
        again = self.shared_paper('Predicting rainfall in the south-west of the Kingdom', doi='10.9999/rain-2')
        # The second one is only in the other member's list, and only the first member's paper is like it.
        self.works = {'A5000000001': [first, again], 'A5000000002': [again]}
        dry, applied = self.both_modes(self.FLAG)
        self.assertEqual([(n['user_id'], n['decision']) for n in dry['new_works']],
                         [(self.uid, 'linked'), (self.uid, 'held'), (self.only_openalex, 'held')])
        paper = orcid.find_existing_paper(self.cur, first)[0]
        self.assertIsNone(orcid.find_existing_paper(self.cur, again))
        self.assertEqual([h['similar'][0]['paper_id'] for h in applied['held_works']], [paper, paper])
        self.assertEqual([h['similar'][0]['paper_id'] for h in dry['held_works']], [None, None])
        self.assertEqual({h['similar'][0]['title'] for h in dry['held_works']}, {first['title']})

    def test_the_order_of_the_members_does_not_matter_for_a_duplicate(self):
        """The similar paper is linked only to the member who comes second."""
        paper = self.scholar_paper('Honey bees and mountain flowers of Al-Baha', link=False)
        self.author(paper, self.only_openalex, al.SCHOLAR)
        work = self.shared_paper('Honey-bees and mountain flowers of Al-Baha', doi='10.9999/bees')
        self.works = {'A5000000001': [work], 'A5000000002': [work]}
        _, applied = self.both_modes(self.FLAG)
        self.assertEqual([(h['user_id'], h['similar'][0]['paper_id']) for h in applied['held_works']],
                         [(self.uid, paper), (self.only_openalex, paper)])
        self.assertIsNone(orcid.find_existing_paper(self.cur, work))

    def doi(self, paper):
        return self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', paper)

    def test_a_preprint_never_gives_a_published_paper_its_doi(self):
        cases = [('10.48550/arxiv.2601.1', 'article', 2026), ('10.5281/zenodo.77', 'article', 2026),
                 ('10.9999/repository', 'preprint', 2026), ('10.9999/too-early', 'article', 2024),
                 ('10.9999/too-late', 'article', 2028), ('10.9999/year-before', 'article', 2025),
                 ('10.9999/no-year', 'article', None), ('10.9999/same-year', None, 2026)]
        works, papers = [], []
        for n, (doi, kind, year) in enumerate(cases):
            papers.append(self.scholar_paper(f'{"abcdefgh"[n] * 9} published paper'))
            self.cur.execute('UPDATE "ResearchPaper" SET "PubYear" = 2026 WHERE "PaperID" = %s', [papers[-1]])
            works.append({**self.article(f'{"abcdefgh"[n] * 9} published paper', doi=doi), 'type': kind,
                          'publication_year': year})
        self.works = {'A5000000001': works}
        filled = [p if n > 4 else None for n, p in enumerate(papers)]
        dry, _ = self.both_modes(self.FLAG)
        self.assertEqual(dry['doi_fills'][0], {
            'paper_id': papers[5], 'stored_title': 'fffffffff published paper', 'stored_year': 2026,
            'new_doi': '10.9999/year-before', 'type': 'article', 'year': 2025})
        self.assertEqual([f['paper_id'] for f in dry['doi_fills']], papers[5:])
        for _ in range(2):  # the next run matches by OpenAlex ID, with the same result
            self.assertEqual([self.doi(p) for p in papers], [c[0] if f else None for c, f in zip(cases, filled)])
            self.assertEqual(self.run_script('--apply', self.FLAG)[0]['runs'][0]['doi_fills'], [])
        # Every caller of upsert_work(): the other importers have no RunPapers.
        paper = self.scholar_paper('Called by another importer')
        work = self.article('Called by another importer', doi='10.21203/rs.3.rs-1')
        self.assertEqual((orcid.upsert_work(self.cur, work, self.uid), self.doi(paper)), ((paper, False), None))
        self.sync(work)
        self.assertIsNone(self.doi(paper))
        orcid.upsert_work(self.cur, {**work, 'doi': 'https://doi.org/10.9999/journal'}, self.uid)
        self.assertEqual(self.doi(paper), '10.9999/journal')

    def test_new_repository_records_are_held(self):
        for mode in ((self.FLAG,), ()):
            with self.subTest(mode=mode):
                if not mode:
                    self.cur.execute('UPDATE "Users" SET "Scholar_ID" = NULL WHERE "UserID" = %s', [self.uid])
                stored = self.scholar_paper(f'A stored deposit {len(mode)}', link=False)
                self.cur.execute('UPDATE "ResearchPaper" SET "DOI" = %s WHERE "PaperID" = %s',
                                 [f'10.5281/zenodo.{len(mode)}', stored])
                before = self.one('SELECT to_jsonb(rp) - \'RawData_Log\' - \'OpenAlexWorkID\' FROM "ResearchPaper" rp '
                                  'WHERE "PaperID" = %s', stored)
                works = [self.article('A self-deposited report', doi=f'10.5281/zenodo.88{len(mode)}'),
                         {**self.article('Handbook of nothing', doi=f'10.5281/zenodo.99{len(mode)}'), 'type': 'book'},
                         self.article('Known by its DOI', doi=f'10.5281/zenodo.{len(mode)}'),
                         self.article('Deposit from Cairo', ship('Sami Harbi', CAIRO), doi='10.5281/zenodo.5')]
                self.works = {'A5000000001': works}
                dry, applied = self.both_modes(*mode)
                self.assertEqual([(n['decision'], n['reason']) for n in dry['new_works']],
                                 [('held', 'repository')] * 2 + [('report_only', 'name_only')])
                self.assertEqual([(h['title'], h['reason'], h['similar']) for h in applied['held_works']],
                                 [(w['title'], 'repository', []) for w in works[:2]])
                self.assertEqual(self.records(), {'REJECTED': 3, 'SKIPPED': 1})
                self.assertEqual([bool(orcid.find_existing_paper(self.cur, w)) for w in works], [False, False, True, False])
                self.assertEqual(self.linked(stored), [self.uid])
                self.assertEqual(before, self.one(
                    'SELECT to_jsonb(rp) - \'RawData_Log\' - \'OpenAlexWorkID\' FROM "ResearchPaper" rp '
                    'WHERE "PaperID" = %s', stored))
        # The other importers store it as before.
        self.assertEqual(self.sync(works[0])['action'], 'linked')

    def test_a_peerj_preprint_is_stored_excluded(self):
        work = {**self.article('Microbes of the desert', doi='10.7287/peerj.preprints.3344v1'), 'type': 'preprint',
                'primary_location': {'source': {'display_name': 'PeerJ Preprints'}}}
        self.works = {'A5000000001': [work]}
        self.both_modes(self.FLAG)
        paper = orcid.find_existing_paper(self.cur, work)[0]
        self.assertEqual((self.lock(paper)[2], self.linked(paper)), ('preprint', [self.uid]))

    def test_a_preprint_fills_only_the_abstract(self):
        journal = self.one('INSERT INTO "Journals" ("JournalName") VALUES (\'Journal or server\') RETURNING "JournalID"')

        def row(paper):
            return self.one('SELECT "DOI", "JournalID", "OpenAlexWorkID", "Abstract" FROM "ResearchPaper" '
                            'WHERE "PaperID" = %s', paper)

        cases = (('10.48550/arxiv.1', 'article'), ('10.5281/zenodo.2', 'article'), ('10.7287/peerj.3', 'article'),
                 ('10.9999/repo', 'preprint'), (None, 'preprint'))
        works = []
        for n, (doi, kind) in enumerate(cases):
            title = f'{"abcde"[n] * 9} matched by title'
            self.scholar_paper(title)
            works.append({**self.article(title, doi=doi), 'type': kind, 'abstract_inverted_index': {'Text': [0]},
                          'primary_location': {'source': {'display_name': 'Journal or server'}}})
        # The ID of a preprint does not lead to the stored paper later in the run, in either mode.
        same_id = {**works[4], 'title': 'Another name for it', 'authorships': [ship('Omar Zahrani', OURS, printed=OTHER)]}
        self.works = {'A5000000001': works, 'A5000000002': [same_id]}
        dry, _ = self.both_modes(self.FLAG)
        self.assertEqual([(n['title'], n['decision']) for n in dry['new_works']], [('Another name for it', 'linked')])
        papers = [orcid.find_existing_paper(self.cur, {'title': w['title']})[0] for w in works]
        self.assertEqual([row(p) for p in papers], [(None, None, None, 'Text')] * 5)
        self.assertEqual(self.one('SELECT count(*) FROM "PaperFieldProvenance" WHERE "PaperID" = ANY(%s) '
                                  'AND "FieldName" <> \'Abstract\'', papers), 0)
        # The published record fills them later, for any importer.
        published = {**works[0], 'doi': 'https://doi.org/10.9999/published'}
        orcid.upsert_work(self.cur, published, self.uid)
        self.assertEqual(row(papers[0]), ('10.9999/published', journal, published['id'].rsplit('/', 1)[-1], 'Text'))

    def test_the_dry_run_lists_each_doi_once(self):
        paper = self.scholar_paper('A paper that two records match')
        works = [self.article('A paper that two records match', doi='10.9999/one'),
                 self.article('A paper that two records match', doi='10.9999/two')]
        self.works = {'A5000000001': works, 'A5000000002': works}
        dry, _ = self.both_modes(self.FLAG)
        self.assertEqual([(f['paper_id'], f['new_doi']) for f in dry['doi_fills']], [(paper, '10.9999/one')])
        self.assertEqual(self.doi(paper), '10.9999/one')
        self.assertIn('=== Stored papers without a DOI that would get one: 0 ===',
                      self.run_script('--dry-run', self.FLAG)[1])

    def test_citations_and_last_synced(self):
        """With the flag stored citations stay, and so does LastSyncedAt of a member with a Scholar ID."""
        members = [self.uid, self.only_openalex]

        def state(paper):
            self.cur.execute('SELECT "LastSyncedAt" IS NOT NULL FROM "Researcher" WHERE "UserID" = ANY(%s) '
                             'ORDER BY "UserID"', [members])
            return [r[0] for r in self.cur.fetchall()], self.one(
                'SELECT "RawData_Log"::text FROM "ResearchPaper" WHERE "PaperID" = %s', paper)

        stored = self.paper()
        self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s WHERE "PaperID" = %s',
                         ['{"cited_by_count": 40}', stored])
        no_log = self.paper()
        new = {**self.article('A new paper with citations', doi='10.9999/cited'), 'cited_by_count': 9}
        works = [{**self.work(ship('Omar Zahrani', OURS, printed=OTHER), paper=p), 'cited_by_count': 7}
                 for p in (stored, no_log)] + [new]
        self.works = {'A5000000001': works, 'A5000000002': works}
        self.cur.execute('UPDATE "Researcher" SET "LastSyncedAt" = NULL WHERE "UserID" = ANY(%s)', [members])
        self.run_script('--apply', self.FLAG)
        self.assertEqual(state(stored), ([False, True], '{"cited_by_count": 40}'))
        self.assertIsNone(state(no_log)[1])
        self.assertEqual(json.loads(state(orcid.find_existing_paper(self.cur, new)[0])[1])['cited_by_count'], 9)
        self.run_script('--apply')  # as before the flag
        self.assertEqual(state(stored), ([False, True], '{"cited_by_count": 7}'))

    def test_different_titles_are_not_similar(self):
        similar = lambda a, b: openalex_new_papers.title_similarity(*map(openalex_new_papers._title_words, (a, b)))
        for a, b in (('Introduction', 'Introduction to algebra'), ('', ''), ('Water quality', 'Air quality'),
                     ('Machine learning for water quality', 'Deep learning for soil quality in farms')):
            self.assertEqual(similar(a, b), 0, (a, b))
        self.assertEqual(similar('<i>In vitro</i> study of honey', 'In Vitro Study of Honey'), 1)

    def test_one_list_of_all_new_works_and_the_dry_run_writes_nothing(self):
        self.scholar_paper('A stored paper about sensors and farms')
        self.works = {
            'A5000000001': [self.article('First new paper', doi='10.9999/all-1'),
                            self.article('A stored paper about sensor and farms'),
                            self.article('Weak evidence only', ship('Sami Harbi', OURS)),
                            self.article('Written in Cairo', ship('Sami Harbi', CAIRO)),
                            {**self.article('Code of the first paper'), 'type': 'software'}],
            'A5000000002': [self.article('A paper by Omar', ship('Omar Zahrani', OURS, printed=OTHER))]}
        before = everything(self)
        dry, printed = self.run_script('--dry-run', self.FLAG)
        self.assertEqual(everything(self), before)
        self.assertEqual(dry['new_works'][0], {
            'user_id': self.uid, 'member': 'Sami Harbi', 'title': 'First new paper', 'doi': '10.9999/all-1',
            'year': 2026, 'type': 'article', 'decision': 'linked', 'reason': None})
        self.assertEqual([(n['user_id'], n['title'], n['decision'], n['reason']) for n in dry['new_works'][1:]], [
            (self.uid, 'A stored paper about sensor and farms', 'held', 'similar_title'),
            (self.uid, 'Weak evidence only', 'review', 'name_only'),
            (self.uid, 'Written in Cairo', 'report_only', 'name_only'),
            (self.uid, 'Code of the first paper', 'skipped', 'openalex_type'),
            (self.only_openalex, 'A paper by Omar', 'linked', None)])
        self.assertIn('=== All new works, one line per member: 6 ===', printed)
        self.assertIn(f'{self.uid} | Sami Harbi | First new paper | 10.9999/all-1 | 2026 | article | linked | '
                      'strong evidence', printed)
        self.assertGreater(printed.index('=== All new works'), printed.index(f'(UID {self.only_openalex}'))

        applied, printed = self.run_script('--apply', self.FLAG)  # the preview was right
        self.assertEqual([r['papers_new'] for r in applied['runs']], [2, 1])
        self.assertNotIn('new_works', applied)
        self.assertNotIn('All new works', printed)


SCHOLAR_ID = 'scholar-test-id'


class ScholarTests(DbTest):
    """The three scripts that start from a Google Scholar profile."""

    def setUp(self):
        super().setUp()
        self.cur.execute('UPDATE "Users" SET "Scholar_ID" = %s WHERE "UserID" = %s', [SCHOLAR_ID, self.uid])
        self.searches = 0

    def article(self, n=1, year=2024):
        return {'title': f'A long enough Scholar test title {n}', 'authors': 'S Harbi', 'year': str(year),
                'cites_id': f'c{n}', 'cited_by': {'value': 3}}

    def stored(self, article, doi=None, source='OpenAlex', year=2024, **kw):
        paper = self.paper(**kw)
        self.cur.execute('UPDATE "ResearchPaper" SET "Title" = %s, "NormalizedTitle" = %s, "DOI" = %s, "PubYear" = %s, '
                         '"Source" = %s WHERE "PaperID" = %s',
                         [article['title'], article['title'].lower(), doi, year, source, paper])
        return paper

    def known(self, article, *ships, doi='10.9999/sch-1', year=2024, wid='W1'):
        """OpenAlex has this work: by DOI, by ID and in a title search."""
        work = {'id': f'https://openalex.org/{wid}', 'title': article['title'], 'publication_year': year,
                'doi': doi and f'https://doi.org/{doi}', 'authorships': list(ships)}
        self.openalex[f'doi:{doi}'] = self.openalex[wid] = work
        self.found.append(work)
        return work

    @property
    def found(self):
        return self.__dict__.setdefault('_found', [])

    def search(self, title, per_page=5):
        self.searches += 1
        return {'results': [w for w in self.found if w['title'] == title]}

    def run_script(self, script, *articles, apply=True):
        """Run a whole script for the member. Returns what it printed."""
        shared, out = SharedConnection(), io.StringIO()
        db = lambda: shared  # noqa: E731
        no_wait = SimpleNamespace(sleep=lambda s: None)
        page = lambda sid, start, sort=None: (list(articles), {})  # noqa: E731
        with patch.object(scholar._oa_client, 'search_by_title', self.search), \
                patch.object(scholar._serp_client, 'searches_left', lambda: 999), redirect_stdout(out):
            if script == 'scholar':
                with patch.multiple(scholar, db=db, serp_page=page, time=no_wait), \
                        patch.object(sys, 'argv', ['x', SCHOLAR_ID, str(self.uid), '--force']):
                    scholar.main()
            elif script == 'new_papers':
                with patch.multiple(scholar_new_papers, db=db, serp_page=page, time=no_wait), \
                        patch.object(sys, 'argv', ['x', '--apply' if apply else '--dry-run', '--user', str(self.uid)]):
                    scholar_new_papers.main()
            else:
                with patch.object(scrape_via_serpapi, '_fetch_all_articles',
                                  lambda key, sid: ({'name': 'Sami Harbi'}, list(articles))):
                    scrape_via_serpapi.scrape_one('not-a-key', SCHOLAR_ID, apply)
        self.assertNotIn('FAILED', out.getvalue())
        return out.getvalue()

    def older_paper(self):
        """scholar_new_papers.py starts from the member's newest stored year."""
        paper = self.paper()
        self.cur.execute('UPDATE "ResearchPaper" SET "PubYear" = 2020 WHERE "PaperID" = %s', [paper])
        self.author(paper, self.uid)

    def state(self, article):
        """(paper, link, queue, lock) of the article."""
        paper = self.one('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" = %s', article['title'])
        self.cur.execute('SELECT "UserID", "MappingCriteria", "AuthorNameRaw", "AuthorOrder" FROM "Authors" '
                         'WHERE "PaperID" = %s AND "UserID" IS NOT NULL', [paper])
        links = self.cur.fetchall()
        self.cur.execute('SELECT "SuggestedCriteria", "Status", "ScrapedName", "ScrapedAffiliation" '
                         'FROM "AuthorReviewQueue" WHERE "PaperID" = %s', [paper])
        queue = self.cur.fetchall()
        lock = self.one('SELECT "VerificationSource", jsonb_exists("VerificationDetails", \'link_review\') '
                        'FROM "ResearchPaper" WHERE "PaperID" = %s', paper)
        return paper, links, queue, lock

    def everything(self):
        found = []
        for t in ('ResearchPaper', 'Authors', 'AuthorReviewQueue', 'ImportRun', 'PaperImportRecord', 'Researcher',
                  'PaperFieldProvenance'):
            found.append(self.one(f'SELECT count(*), md5(string_agg(t::text, \'|\' ORDER BY t::text)) FROM "{t}" t'))
        return found

    LINKED = ('scholar_id_verified', 'Sami Harbi', 1)

    def test_openalex_knows_the_new_article_only_as_a_non_paper(self):
        n = 0
        for script in ('scholar', 'new_papers'):
            self.older_paper()
            for kind in NON_PAPERS:
                with self.subTest(script=script, type=kind):
                    n += 1
                    art = self.article(n)
                    self.known(art, ship('Sami Harbi', **STRONG), doi=f'10.5281/zenodo.{n}', wid=f'W{n}')['type'] = kind
                    counts = [r[0] for r in everything(self)[:3]]
                    printed = self.run_script(script, art)
                    self.assertEqual([r[0] for r in everything(self)[:3]], counts)
                    self.assertIsNone(self.one('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" = %s', art['title']))
                    self.assertIn(f'10.5281/zenodo.{n} | type {kind}', printed)
                    self.assertRegex(printed, r'Skipped \((non-paper|not a paper)\): 1\b')

    def test_another_middle_initial_is_not_linked_from_a_profile(self):
        self.cur.execute('UPDATE "Users" SET "MiddleName" = %s WHERE "UserID" = %s', ['Yahya', self.uid])
        for n, script in enumerate(('scholar', 'new_papers', 'serpapi'), 1):
            with self.subTest(script=script):
                self.older_paper()
                art = self.article(n)
                if script == 'serpapi':
                    self.stored(art, doi=f'10.9999/sch-{n}')
                self.known(art, ship('Sami I. Harbi', **STRONG), doi=f'10.9999/sch-{n}', wid=f'W{n}')
                self.run_script(script, art)
                _, links, queue, _ = self.state(art)
                self.assertEqual((links, [q[:2] for q in queue]), ([], [('middle_initial_differs', 'PENDING')]))

    def test_a_paper_wins_over_its_own_software_record(self):
        for n, script in enumerate(('scholar', 'new_papers'), 1):
            with self.subTest(script=script):
                self.older_paper()
                art, mine = self.article(n), ship('Sami Harbi', **STRONG)
                self.known(art, mine, doi=f'10.5281/zenodo.{n}', wid=f'W{n}')['type'] = 'software'
                self.known(art, mine, doi=f'10.9999/sch-{n}', wid=f'W1{n}')['type'] = 'article'
                self.assertNotIn('Skipped works', self.run_script(script, art))
                paper, links, _, _ = self.state(art)
                self.assertEqual(len(links), 1)
                self.assertEqual(self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', paper),
                                 f'10.9999/sch-{n}')

    def test_stored_article_or_another_year_is_not_skipped(self):
        stored, later = self.article(1), self.article(2)
        self.known(stored, ship('Sami Harbi', **STRONG), doi='10.5281/zenodo.1', wid='W1')['type'] = 'software'
        self.known(later, ship('Sami Harbi', **STRONG), doi='10.5281/zenodo.2', wid='W2', year=2025)['type'] = 'erratum'
        paper = self.stored(stored)
        self.assertNotIn('Skipped works', self.run_script('scholar', stored, later))
        for art in (stored, later):
            self.assertEqual(self.one('SELECT "DOI", "ExcludedReason" FROM "ResearchPaper" WHERE "Title" = %s',
                                      art['title']), (None, None))
        self.assertEqual(self.state(stored)[0], paper)

    def test_strong_link_in_every_script(self):
        for n, script in enumerate(('scholar', 'new_papers', 'serpapi'), 1):
            with self.subTest(script=script):
                self.older_paper()
                art = self.article(n)
                self.known(art, ship('Sami Harbi', OURS, profile=MINE), doi=f'10.9999/sch-{n}', wid=f'W{n}')
                if script == 'serpapi':  # links to stored papers only
                    self.stored(art, doi=f'10.9999/sch-{n}')
                self.run_script(script, art)
                _, links, queue, lock = self.state(art)
                self.assertEqual((links, queue, lock), ([(self.uid, *self.LINKED)], [], (None, None)))

    def test_namesake_with_another_address_goes_to_review(self):
        for n, script in enumerate(('scholar', 'new_papers', 'serpapi'), 1):
            with self.subTest(script=script):
                self.older_paper()
                art = self.article(n)
                self.known(art, ship('Sami Harbi', CAIRO, profile=MINE), doi=f'10.9999/sch-{n}', wid=f'W{n}')
                if script == 'serpapi':
                    self.stored(art, doi=f'10.9999/sch-{n}')
                self.run_script(script, art)
                _, links, queue, lock = self.state(art)
                self.assertEqual((links, queue), ([], [('scholar_profile_only', 'PENDING', 'Sami Harbi', CAIRO)]))
                # Only a paper this run created is locked.
                self.assertEqual(lock, (None, None) if script == 'serpapi' else ('manual-review', True))
        code, body = views_list(self)
        self.assertEqual(code, 200)
        self.assertEqual({i['reason'] for i in body['items'] if i['paperTitle'].startswith('A long enough')},
                         {"Listed on the member's Google Scholar profile, but the paper does not prove it is the same person"})

    def test_reviewed_new_paper_is_released_when_a_person_confirms(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', CAIRO))
        self.run_script('scholar', art)
        paper = self.state(art)[0]
        review = self.one('SELECT "ReviewID" FROM "AuthorReviewQueue" WHERE "PaperID" = %s', paper)
        request = APIRequestFactory().post('/x', {'decision': 'CONFIRMED'}, format='json')
        admin = self.user('Ada Admin', user_type='Admin')
        force_authenticate(request, SimpleNamespace(user_id=admin, tenant_id=self.tenant, user_type='Admin',
                                                    is_authenticated=True, is_active=True))
        self.assertEqual(views.review_queue_decide(request, review_id=review).status_code, 200)
        self.assertEqual((self.linked(paper), self.state(art)[3][0]), ([self.uid], None))

    def test_no_doi_needs_the_same_title_and_year(self):
        mine = ship('Sami Harbi', OURS, profile=MINE)
        for n, (stored_year, work_year, linked) in enumerate(((2024, 2024, True), (2024, 2023, False),
                                                              (None, 2024, False)), 1):
            with self.subTest(stored=stored_year, work=work_year):
                art = {**self.article(n), 'year': stored_year and str(stored_year)}
                work = self.known(art, mine, doi=None, year=work_year, wid=f'W{n}')
                self.run_script('scholar', art)
                _, links, queue, _ = self.state(art)
                self.assertEqual((len(links), [q[0] for q in queue]),
                                 (1, []) if linked else (0, ['scholar_profile_only']))
                self.assertEqual(work['doi'], None)

    def test_a_doi_found_by_title_needs_the_same_year_too(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', OURS, profile=MINE), year=2019)
        for _ in range(2):  # the second run finds the DOI already stored
            self.run_script('scholar', art)
            paper, links, queue, _ = self.state(art)
            self.assertEqual((links, [q[:2] for q in queue]), ([], [('scholar_profile_only', 'PENDING')]))
            self.assertEqual(self.one('SELECT "DOI" FROM "ResearchPaper" WHERE "PaperID" = %s', paper), '10.9999/sch-1')

    def test_a_doi_from_another_source_is_enough(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', OURS, profile=MINE), year=2019)
        self.stored(art, doi='10.9999/sch-1', source='ORCID')
        self.run_script('serpapi', art)
        self.assertEqual(len(self.state(art)[1]), 1)

    def test_crossref_answers_when_openalex_does_not_know_the_work(self):
        by_doi, by_title, short = self.article(1), self.article(2), {**self.article(3), 'title': 'Introduction'}
        self.stored(by_doi, doi='10.9999/sch-1')
        for art in (by_title, short):
            self.stored(art)
            self.titles[art['title']] = [{'title': art['title'], 'year': 2020, 'doi': '10.9999/other'},
                                         {'title': f"<i>{art['title']}</i>", 'year': 2024, 'doi': '10.9999/SCH-2'}]
        for doi in ('10.9999/sch-1', '10.9999/sch-2'):
            self.crossref[doi] = ({'given': 'Sami', 'family': 'Harbi', 'ORCID': MINE},)
        self.run_script('serpapi', by_doi, by_title, short)
        self.assertEqual([len(self.state(a)[1]) for a in (by_doi, by_title, short)], [1, 1, 0])
        self.assertEqual(self.searches, 0)  # this script never makes a paid search

    def test_no_author_list(self):
        art = self.article()
        self.run_script('scholar', art)
        _, links, queue, lock = self.state(art)
        self.assertEqual((links, queue, lock), ([], [('no_author_list', 'PENDING', '', None)], ('manual-review', True)))

    def test_a_source_that_does_not_answer(self):
        art = self.article()
        good = self.known(art, ship('Sami Harbi', OURS, profile=MINE))
        self.crossref['10.9999/sch-1'] = al.LookupFailed('timeout')
        self.run_script('scholar', art)
        _, links, queue, _ = self.state(art)
        self.assertEqual((links, [q[:2] for q in queue]), ([], [('lookup_failed', 'PENDING')]))
        self.crossref.clear()
        self.openalex['doi:10.9999/sch-1'] = self.openalex['W1'] = al.LookupFailed('HTTP 429')
        self.titles[art['title']] = al.LookupFailed('HTTP 503')
        self.run_script('scholar', art)
        self.assertEqual(self.state(art)[1], [])
        self.openalex['doi:10.9999/sch-1'] = good
        self.run_script('scholar', art)
        _, links, queue, lock = self.state(art)
        self.assertEqual((len(links), [q[1] for q in queue], lock[0]), (1, ['CONFIRMED'], None))

    def test_printed_orcid_of_someone_else_keeps_its_own_reason(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', OURS, printed=OTHER, profile=MINE))
        self.run_script('scholar', art)
        self.assertEqual([q[0] for q in self.state(art)[2]], ['printed_orcid_differs'])

    def test_unlinked_by_hand_and_decided_stay_final(self):
        by_hand, decided, wrong = arts = [self.article(n) for n in (1, 2, 3)]
        papers = []
        for n, art in enumerate(arts, 1):
            self.known(art, ship('Sami Harbi', OURS, printed=MINE), doi=f'10.9999/sch-{n}', wid=f'W{n}')
            papers.append(self.stored(art, doi=f'10.9999/sch-{n}', excluded='wrong_author' if art is wrong else None))
        self.author(papers[0], None, f'unlinked_20261225_was_user_{self.uid}')
        self.queue(papers[1], self.uid, 'REJECTED')
        self.older_paper()
        for script in ('scholar', 'new_papers', 'serpapi'):
            self.run_script(script, *arts)
            self.assertEqual([self.linked(p) for p in papers], [[], [], []])
        self.assertEqual([[q[:2] for q in self.state(a)[2]] for a in arts],
                         [[], [('name_only', 'REJECTED')], [('printed_orcid', 'PENDING')]])
        self.assertEqual(self.one('SELECT "ExcludedReason" FROM "ResearchPaper" WHERE "PaperID" = %s', papers[2]),
                         'wrong_author')

    def test_existing_links_are_not_changed_or_looked_up(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', CAIRO))
        link = self.author(self.stored(art, doi='10.9999/sch-1'), self.uid, 'old_rule', 'As it was')
        before = self.one('SELECT a::text FROM "Authors" a WHERE "AuthorLinkID" = %s', link)
        self.run_script('serpapi', art)
        self.assertEqual(self.one('SELECT a::text FROM "Authors" a WHERE "AuthorLinkID" = %s', link), before)
        self.assertEqual((self.state(art)[2], self.asked), ([], []))

    def test_a_second_run_adds_nothing(self):
        self.older_paper()
        arts = [self.article(n) for n in (1, 2, 3)]
        self.known(arts[0], ship('Sami Harbi', OURS, profile=MINE), doi='10.9999/sch-1', wid='W1')
        self.known(arts[1], ship('Sami Harbi', CAIRO), doi='10.9999/sch-2', wid='W2')

        def rows():
            return [self.one(f'SELECT count(*), md5(string_agg(t::text, \'|\' ORDER BY t::text)) FROM "{t}" t')
                    for t in ('ResearchPaper', 'Authors', 'AuthorReviewQueue')]
        self.run_script('scholar', *arts)
        self.assertEqual([len(self.state(a)[1]) for a in arts], [1, 0, 0])
        before = rows()
        for script in ('scholar', 'new_papers', 'serpapi'):
            self.run_script(script, *arts)
            self.assertEqual(rows(), before, script)

    def test_dry_run_writes_nothing(self):
        self.older_paper()
        strong, weak = self.article(1), self.article(2)
        self.known(strong, ship('Sami Harbi', OURS, profile=MINE), doi='10.9999/sch-1', wid='W1')
        self.known(weak, ship('Sami Harbi', CAIRO), doi='10.9999/sch-2', wid='W2')
        self.stored(strong, doi='10.9999/sch-1')
        self.stored(weak, doi='10.9999/sch-2')
        before = self.everything()
        out = self.run_script('serpapi', strong, weak, apply=False)
        self.assertRegex(out, r'matched \(will link\) +: 1\n +to review +: 1\n')
        self.run_script('new_papers', strong, weak, self.article(3), apply=False)
        self.assertEqual(self.everything(), before)
        self.assertEqual(self.searches, 0)

    def test_another_tenants_paper_is_only_reported(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', CAIRO))
        self.stored(art, doi='10.9999/sch-1', tenant=self.tenant2)
        self.assertIn('report_only', self.run_script('scholar', art))
        self.assertEqual(self.state(art)[1:3], ([], []))

    def test_one_paid_search_per_article(self):
        art = self.article()
        self.known(art, ship('Sami Harbi', OURS, profile=MINE), doi=None)
        self.run_script('scholar', art)
        self.assertEqual((self.searches, len(self.state(art)[1])), (1, 1))


def views_list(test):
    request = APIRequestFactory().get('/x', {'limit': 200})
    force_authenticate(request, SimpleNamespace(user_id=1, tenant_id=test.tenant, user_type='Admin',
                                                is_authenticated=True, is_active=True))
    r = views.review_queue_list(request)
    return r.status_code, r.data


class LookupTests(unittest.TestCase):
    """The requests themselves, with a fake web."""

    def ask(self, function, key, status=200, body=None):
        import requests
        function.cache_clear()
        self.addCleanup(function.cache_clear)
        with patch.object(requests, 'get') as get, patch.dict(os.environ, {'OPENALEX_API_KEY': '', 'CONTACT_EMAIL': '',
                                                                           'LITRIX_CONTACT_EMAIL': ''}):
            get.return_value = SimpleNamespace(status_code=status, json=lambda: body)
            try:
                return function(key), get.call_args
            except al.LookupFailed as e:
                return str(e), get.call_args

    def test_openalex_asks_for_one_work_and_never_searches(self):
        got, call = self.ask(al.fetch_openalex, 'doi:10.1/a(b)', body={'id': 'W1'})
        self.assertEqual((got, call.args[0], call.kwargs['params']),
                         ({'id': 'W1'}, 'https://api.openalex.org/works/doi:10.1/a%28b%29', {}))
        self.assertEqual(self.ask(al.fetch_openalex, 'W1', 404)[0], {})
        self.assertEqual(self.ask(al.fetch_openalex, 'W1', 429)[0], 'HTTP 429')

    def test_crossref(self):
        self.assertEqual(self.ask(al.fetch_crossref, '10.1/a', body={'message': {'author': [{'family': 'X'}]}})[0],
                         ({'family': 'X'},))
        self.assertEqual(self.ask(al.fetch_crossref, '10.1/a', 404)[0], ())
        items = [{'DOI': '10.1/A', 'title': ['T'], 'issued': {'date-parts': [[2024, 5]]}},
                 {'DOI': '10.1/b', 'issued': {'date-parts': [[None]]}}]
        self.assertEqual(self.ask(al.search_crossref, 'T', body={'message': {'items': items}})[0],
                         [{'title': 'T', 'doi': '10.1/A', 'year': 2024}, {'title': '', 'doi': '10.1/b', 'year': None}])


if __name__ == '__main__':
    unittest.main(verbosity=1)
