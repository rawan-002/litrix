"""Automatic links need strong evidence; everything else goes to a person.

    cd backend
    python test_author_linking.py

Only on ::1:5433/litrix_mt_test. Every test runs in one transaction that is
rolled back, schema changes included. No network: Crossref is a dict.
"""
import json
import os
import re
import sys
import unittest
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

# Several scripts re-wrap the console when imported, and dropping the wrapper
# before closes it. Import them here, one by one, and keep every wrapper.
_streams = []
for _name in ('orcid', 'scholar_new_papers', 'author_affiliation', 'author_evidence', 'scopus_attribution_fix'):
    _streams += [sys.stdout, sys.stderr]
    __import__(_name)
_streams += [sys.stdout, sys.stderr]
sys.modules['author_affiliation'].ensure_albaha_detector()
import orcid  # noqa: E402
import scholar_new_papers  # noqa: E402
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
        p = patch.object(al, 'fetch_crossref', self._crossref)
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

    def test_rule5_scholar_and_file_imports_are_blocked_too(self):
        by_hand, excluded, unknown, free = self.paper(), self.paper(excluded='wrong_author'), self.paper(), self.paper()
        self.author(by_hand, None, f'unlinked_20261225_was_user_{self.uid}')
        self.author(unknown, None, 'unlinked_20261225')
        self.assertEqual([al.link_blocked(self.cur, p, self.uid) for p in (by_hand, excluded, unknown, free)],
                         ['unlinked_by_hand', 'excluded_wrong_author', 'unlinked_by_hand', None])
        run = self.import_run('SCHOLAR')
        for paper, status in ((by_hand, 'blocked'), (excluded, 'blocked'), (free, 'linked_existing')):
            title = self.one('SELECT "Title" FROM "ResearchPaper" WHERE "PaperID" = %s', paper)
            norm = self.one('SELECT "NormalizedTitle" FROM "ResearchPaper" WHERE "PaperID" = %s', paper)
            got = scholar_new_papers.process_article(self.cur, {'title': title, 'authors': 'S Harbi'}, title, norm,
                                                     self.uid, self.tenant, run, f'scholar:{paper}')
            self.assertEqual((got, self.linked(paper)), (status, [self.uid] if status != 'blocked' else []))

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


if __name__ == '__main__':
    unittest.main(verbosity=1)
