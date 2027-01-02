"""openalex_new_papers.py --institution: the works of the university, for papers
that OpenAlex put on another author profile than the member's.

    cd backend
    python test_openalex_institution.py

Only on ::1:5433/litrix_mt_test, rolled back after every test. OpenAlex is a
list of works and Crossref a dict. Names are invented, except the first example.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_author_linking as base  # noqa: E402  (pins the test database, disables .env)

import openalex_works  # noqa: E402
from test_openalex_works import FakeOpenAlex  # noqa: E402

al, op, orcid, ship = base.al, base.openalex_new_papers, base.orcid, base.ship
MINE, OURS, MEDICINE, CAIRO = base.MINE, base.OURS, base.MEDICINE, base.CAIRO
NO_COLLEGE = 'Al-Baha University, Albaha, Saudi Arabia'
SCIENCE = 'Department of Biology, Faculty of Science, Al-Baha University, Al-Baha, Saudi Arabia'
COMPUTER_SCIENCE, MEDICAL_TOPIC = 'https://openalex.org/fields/17', 'https://openalex.org/fields/27'
LAST_YEAR = date.today().year - 1


class InstitutionTests(base.DbTest):
    def setUp(self):
        super().setUp()
        self.mine = [self.uid]
        self.cur.execute('UPDATE "Users" SET "IsActive" = TRUE, "Scholar_ID" = \'sami\' WHERE "UserID" = %s', [self.uid])
        self.assertEqual(self.one('SELECT "Slug" FROM "Tenant" WHERE "TenantID" = %s', self.tenant), op.ALBAHA_TENANT_SLUG)
        p = patch.object(openalex_works.time, 'sleep')
        p.start()
        self.addCleanup(p.stop)

    def member(self, name, orcid_id=None, oa_id=None, tenant=None, active=True):
        uid = self.user(name, orcid_id, oa_id, tenant)
        self.cur.execute('UPDATE "Users" SET "IsActive" = %s WHERE "UserID" = %s', [active, uid])
        self.mine.append(uid)
        return uid

    def article(self, title, *ships, field=COMPUTER_SCIENCE, paper=None, kind='article', day=f'{LAST_YEAR}-06-01', doi=None):
        work = {**self.work(*ships, paper=paper), 'title': title, 'type': kind, 'publication_date': day,
                'primary_topic': {'field': {'id': field}}}
        if doi:
            work['doi'] = f'https://doi.org/{doi}'
        return work

    def run_script(self, works, mode='--apply', fail=(), code=0):
        """(the JSON report, output, stderr). Other members of the test database are left out."""
        shared, out, err, real = base.SharedConnection(), io.StringIO(), io.StringIO(), op.institution_members
        self.api = FakeOpenAlex(works, fail)

        def members(conn):
            found, patterns, tenant = real(conn)
            return [m for m in found if m['UserID'] in self.mine], patterns, tenant
        got = 0
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(out), redirect_stderr(err), \
                patch.multiple(op, db=lambda: shared, REPORTS_DIR=Path(folder), institution_members=members,
                               openalex_get=self.api), \
                patch.object(orcid, 'openalex_get', side_effect=AssertionError('no other request')), \
                patch.object(op.import_provenance, 'create_and_commit_import_run_psycopg2',
                             lambda *a, **k: self.import_run('OPENALEX')), \
                patch.object(op.import_provenance, 'close_import_run_with_aggregate_counts_psycopg2') as self.closed, \
                patch.object(sys, 'argv', ['x', mode, '--institution']):
            try:
                op.main()
            except SystemExit as e:
                got = e.code
            report, = Path(folder).glob('openalex_institution_papers_*.json')
            report = json.loads(report.read_text(encoding='utf-8'))
        self.assertEqual(got, code, err.getvalue())
        self.assertEqual([r['papers_failed'] for r in report['runs']], [0] * len(report['runs']), out.getvalue())
        self.assertEqual([r['error'] for r in report['runs']], [None] * len(report['runs']))
        for f in self.api.filters:
            self.assertRegex(f, r'^institutions\.id:I52207611,from_publication_date:\d{4}-\d\d-\d\d(,to_publication_date:|$)')
            self.assertGreaterEqual(f.split(':')[2][:10], f'{LAST_YEAR}-01-01')
        return report, out.getvalue(), err.getvalue()

    def stored(self, work):
        found = orcid.find_existing_paper(self.cur, work)
        return found and found[0]

    def official(self, paper):
        return self.one('SELECT "AffiliationVerified" IS TRUE FROM "ResearchPaper" WHERE "PaperID" = %s', paper)

    def budiarto(self):
        uid = self.member('Rahmat Budiarto', oa_id='A5000000077')
        return uid, self.article(
            'Mitigating Man-in-the-Middle Attacks: A Rapid-Response Framework', ship('Adi Hermansyah', CAIRO),
            ship('Rahmad Budiarto', NO_COLLEGE, oa_id='A5143510811'), kind='conference-paper',
            doi='10.1109/icsmech69390.2026.11647118')

    def test_the_example_goes_to_review_and_is_not_official(self):
        uid, work = self.budiarto()
        report, _, _ = self.run_script([work])
        paper = self.stored(work)
        self.assertEqual((self.linked(paper), self.queued(paper)), ([], [(uid, 'PENDING', 'name_spelling')]))
        self.assertEqual(self.one('SELECT "ScrapedName", "ScrapedAffiliation" FROM "AuthorReviewQueue" '
                                  'WHERE "PaperID" = %s', paper), ('Rahmad Budiarto', NO_COLLEGE))
        self.assertEqual(self.lock(paper)[:2], ('manual-review', True))      # the affiliation check skips it
        self.assertFalse(self.official(paper))
        self.assertEqual(self.one('SELECT "VerificationDetails" -> \'link_review\' ->> \'source\' FROM "ResearchPaper" '
                                  'WHERE "PaperID" = %s', paper), 'openalex_institution')
        self.assertEqual([(r['researcher_id'], r['papers_new'], r['papers_to_review']) for r in report['runs']], [(uid, 1, 1)])
        # The second run leaves it as it is, and so does a person's decision.
        before = base.everything(self)[:3]
        self.assertEqual(self.run_script([work])[0]['runs'], [])
        self.assertEqual(base.everything(self)[:3], before)

    def test_a_name_that_is_only_spelled_alike_is_never_linked(self):
        """Even when Crossref prints the member's own ORCID beside the right name."""
        uid = self.member('Rahmat Budiarto', base.OTHER)
        work = self.article('A paper with two spellings of one name', ship('Rahmad Budiarto', OURS))
        self.crossref[orcid.work_doi(work)] = ({'given': 'Rahmat', 'family': 'Budiarto', 'ORCID': base.OTHER,
                                                'affiliation': [{'name': OURS}]},)
        self.run_script([work])
        paper = self.stored(work)
        self.assertEqual((self.linked(paper), self.queued(paper)), ([], [(uid, 'PENDING', 'name_spelling')]))

    def test_a_name_alone_goes_to_review(self):
        work = self.article('Only the name agrees here', ship('Sami Harbi', OURS))
        self.run_script([work])
        paper = self.stored(work)
        self.assertEqual((self.linked(paper), self.queued(paper), self.lock(paper)[0]),
                         ([], [(self.uid, 'PENDING', 'name_only')], 'manual-review'))

    def test_a_printed_orcid_and_our_college_is_linked(self):
        self.cur.execute('UPDATE "Researcher" SET "LastSyncedAt" = NULL WHERE "UserID" = %s', [self.uid])
        work = self.article('The member printed an ORCID', ship('First Person', CAIRO), ship('S. Harbi', OURS, printed=MINE))
        self.run_script([work])
        paper = self.stored(work)
        self.assertEqual((self.linked(paper), self.queued(paper), self.lock(paper)[0]), ([self.uid], [], None))
        self.assertEqual(self.one('SELECT "MappingCriteria", "AuthorNameRaw", "AuthorOrder" FROM "Authors" '
                                  'WHERE "PaperID" = %s', paper), ('openalex_institution', 'S. Harbi', 2))
        self.assertFalse(self.official(paper))      # the affiliation check decides that
        self.assertIsNone(self.one('SELECT "LastSyncedAt" FROM "Researcher" WHERE "UserID" = %s', self.uid))

    def test_who_is_not_a_candidate(self):
        self.member('Laila Ghamdi', active=False)
        works = [self.article(title, *ships, field=field) for title, field, *ships in (
            ('A namesake in medicine', COMPUTER_SCIENCE, ship('Sami Harbi', MEDICINE)),
            ('A namesake in another college', COMPUTER_SCIENCE, ship('Sami Harbi', SCIENCE)),
            ('No college and another topic', MEDICAL_TOPIC, ship('Sami Harbi', NO_COLLEGE)),
            ('No college and no topic', '', ship('Sami Harbi', NO_COLLEGE)),
            ('The address of a co-author', COMPUTER_SCIENCE, ship('Sami Harbi', CAIRO), ship('Omar Zahrani', OURS)),
            ('No printed address at all', COMPUTER_SCIENCE, ship('Sami Harbi')),
            ('Another person of our college', COMPUTER_SCIENCE, ship('Khalid Omari', OURS)),
            ('A member who left', COMPUTER_SCIENCE, ship('Laila Ghamdi', OURS)))]
        works[3]['primary_topic'] = None
        before = base.everything(self)
        self.assertEqual(self.run_script(works, '--dry-run')[0]['new_works'], [])
        self.assertEqual(self.run_script(works)[0]['runs'], [])
        self.assertEqual(base.everything(self)[:3], before[:3])
        # The same address with a computing topic, and our college with any topic.
        for title, address, field in (('The topic is computing', NO_COLLEGE, COMPUTER_SCIENCE),
                                      ('Our college is printed', OURS, MEDICAL_TOPIC)):
            work = self.article(title, ship('Sami Harbi', address), field=field)
            self.run_script([work])
            self.assertEqual(len(self.queued(self.stored(work))), 1)

    def test_two_members_who_fit_one_author_are_both_sent_to_review(self):
        other = self.member('Sami Alharbi', oa_id='A5000000088')
        for name, author in (('name', ship('Sami Harbi', OURS)), ('orcid', ship('Sami Harbi', OURS, printed=MINE))):
            with self.subTest(name):
                work = self.article(f'Which of the two wrote this, by {name}', author)
                self.run_script([work])
                paper = self.stored(work)
                self.assertEqual(self.linked(paper), [])
                self.assertEqual({q[:2] for q in self.queued(paper)}, {(self.uid, 'PENDING'), (other, 'PENDING')})
                self.assertEqual({q[2] for q in self.queued(paper)} - {'printed_orcid_differs'}, {'several_members'})
                self.assertEqual(self.lock(paper)[0], 'manual-review')

    def test_two_members_as_two_authors_are_judged_each_for_themselves(self):
        omar = self.member('Omar Zahrani', base.OTHER)
        work = self.article('Two members on one paper', ship('Sami Harbi', OURS, printed=MINE), ship('Omar Zahrani', OURS))
        report, _, _ = self.run_script([work])
        paper = self.stored(work)
        self.assertEqual((self.linked(paper), self.queued(paper)), ([self.uid], [(omar, 'PENDING', 'name_only')]))
        self.assertEqual([r['papers_new'] for r in report['runs']], [1, 0])

    def test_stored_papers_are_left_untouched_in_any_state(self):
        strong = ship('Sami Harbi', OURS, printed=MINE)
        other_tenant = self.paper(tenant=self.tenant2)
        papers = [self.paper(), self.paper(excluded='not_a_paper'), self.paper(excluded='wrong_author'),
                  self.paper(source='manual-review', details={'link_review': {}}), self.paper(verified=False), other_tenant]
        works = [self.article('Another title', strong, paper=p) for p in papers]
        by_title = self.article('A title that is stored', strong)
        self.cur.execute('UPDATE "ResearchPaper" SET "Title" = %s, "NormalizedTitle" = %s, "DOI" = NULL WHERE "PaperID" = %s',
                         [by_title['title'], by_title['title'].lower(), self.paper()])
        before = base.everything(self)[:3]
        report, printed, _ = self.run_script(works + [by_title])
        self.assertEqual(report['runs'], [])
        self.assertIn('already stored, left as they are: 7 | new with a fitting member: 0', printed)
        self.assertEqual(base.everything(self)[:3], before)

    def test_another_tenant_is_never_touched(self):
        theirs = self.member('Nora Otaibi', '0000-0003-1415-9269', 'A5000000099', tenant=self.tenant2)
        work = self.article('Written by a member of another tenant',
                            ship('Nora Otaibi', OURS, printed='0000-0003-1415-9269', oa_id='A5000000099'))
        before = base.everything(self)[:3]
        self.assertEqual(self.run_script([work])[0]['runs'], [])
        self.assertEqual(base.everything(self)[:3], before)
        both = self.article('Written with a member of another tenant', ship('Nora Otaibi', OURS),
                            ship('Sami Harbi', OURS, printed=MINE))
        self.run_script([both])
        paper = self.stored(both)
        self.assertEqual((self.linked(paper), self.queued(paper)), ([self.uid], []))
        self.assertEqual(self.one('SELECT "TenantID" FROM "ResearchPaper" WHERE "PaperID" = %s', paper), self.tenant)
        self.assertNotIn(theirs, self.linked(paper))

    def test_other_works_are_treated_as_in_the_author_mode(self):
        near = self.paper()
        title = 'Machine learning methods for predicting water quality in arid region'
        self.cur.execute('UPDATE "ResearchPaper" SET "Title" = %s, "NormalizedTitle" = %s WHERE "PaperID" = %s',
                         [title, title.lower(), near])
        omar = self.member('Omar Zahrani', base.OTHER)
        self.author(near, omar)
        strong = ship('Sami Harbi', OURS, printed=MINE)
        software = self.article('A tool for reading maps', strong, kind='software')
        preprint = self.article('Early results about honey', strong, kind='preprint', doi='10.48550/arxiv.2601.1')
        deposit = self.article('Slides of a talk about rain', strong, doi='10.5281/zenodo.77')
        similar = self.article(title + 's', strong, ship('Omar Zahrani', OURS))
        report, _, _ = self.run_script([software, preprint, deposit, similar])
        self.assertEqual([bool(self.stored(w)) for w in (software, preprint, deposit, similar)], [False, True, False, False])
        self.assertEqual(self.lock(self.stored(preprint))[2], 'preprint')
        self.assertEqual(report['runs'][0]['papers_skipped'], 1)
        # Held for both members, also for the one who does not have the similar paper.
        self.assertEqual([(h['user_id'], h['reason'], [s['paper_id'] for s in h['similar']]) for h in report['held_works']],
                         [(self.uid, 'repository', []), (self.uid, 'similar_title', [near]), (omar, 'similar_title', [near])])

    def test_the_dry_run_writes_nothing_and_says_the_same(self):
        uid, example = self.budiarto()
        linked = self.article('The member printed an ORCID', ship('Sami Harbi', OURS, printed=MINE))
        before = base.everything(self)
        report, printed, _ = self.run_script([example, linked], '--dry-run')
        self.assertEqual(base.everything(self), before)
        self.assertEqual(sorted((n['user_id'], n['printed_name'], n['printed_address'], n['decision'], n['reason'])
                                for n in report['new_works']),
                         sorted([(uid, 'Rahmad Budiarto', NO_COLLEGE, 'review', 'name_spelling'),
                                 (self.uid, 'Sami Harbi', OURS, 'linked', None)]))
        for text in (f'| printed: Rahmad Budiarto | {NO_COLLEGE}', f'{uid} | Rahmat Budiarto | Mitigating', 'DRY RUN'):
            self.assertIn(text, printed)
        applied, _, _ = self.run_script([example, linked])
        for key in ('researcher_id', 'papers_new', 'papers_to_review', 'papers_held', 'papers_skipped'):
            self.assertEqual([r[key] for r in report['runs']], [r[key] for r in applied['runs']], key)

    def test_a_list_that_is_not_complete_is_an_error_but_is_used(self):
        mine = self.article('The member printed an ORCID', ship('Sami Harbi', OURS, printed=MINE), day=f'{LAST_YEAR}-01-01')
        others = [{'id': f'https://openalex.org/W5{n}', 'publication_date': f'{LAST_YEAR}-01-01'} for n in range(250)]
        _, _, err = self.run_script([mine] + others, code=3)
        self.assertRegex(err, r'^ERROR: OpenAlex did not return all works of the university \(pagination_incomplete\): 200')
        self.assertEqual(self.linked(self.stored(mine)), [self.uid])
        self.assertTrue(self.closed.call_args.kwargs['had_run_level_errors'])
        _, _, err = self.run_script([mine], fail=(1,), code=3)
        self.assertIn('(fetch_failed): 0 were read', err)

    def test_not_together_with_one_user(self):
        with patch.object(sys, 'argv', ['x', '--dry-run', '--institution', '--user', '1']), \
                patch.object(op, 'db', side_effect=AssertionError('no connection')), redirect_stderr(io.StringIO()) as err:
            self.assertRaises(SystemExit, op.main)
        self.assertIn('--institution is for all members', err.getvalue())


if __name__ == '__main__':
    unittest.main()
