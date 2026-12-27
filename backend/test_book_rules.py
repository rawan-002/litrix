"""The book rules for a paper that is being inserted (book_part_exclusion.py).

    cd backend
    python test_book_rules.py

Only on ::1:5433/litrix_mt_test; every test is rolled back. No network: Crossref
is a dict, filled with what it really says about the example books.
"""
import io
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import test_author_linking as base  # pins the test database, disables .env

import author_linking as al
import book_part_exclusion as rules
base._streams += [sys.stdout, sys.stderr]     # see there: these re-wrap the console
import manual
base._streams += [sys.stdout, sys.stderr]

ME = 'Sami Harbi'
SCADA, CH1 = '10.1002/9781119606383', '10.1002/9781119606383.ch1'
EDITED, VECOS = '10.1007/978-981-97-8715-9', '10.1007/978-3-031-49737-7'


def people(*names):
    return [{'given': n.rsplit(' ', 1)[0], 'family': n.rsplit(' ', 1)[1]} for n in names]


def crossref(kind, authors=(), editors=(), parts=(), parent=None):
    relation = {'has-part': [{'id-type': 'doi', 'id': f'https://doi.org/{d}'} for d in parts]} if parts else {}
    if parent:
        relation['is-part-of'] = [{'id-type': 'doi', 'id': f'https://doi.org/{parent}'}]
    return {'type': kind, 'author': people(*authors), 'editor': people(*editors), 'relation': relation}


class BookRuleTests(base.ScholarTests):
    """Borrows the fixtures only: load_tests() below drops the inherited tests."""

    def setUp(self):
        super().setUp()
        self.works.update({
            SCADA: crossref('monograph', ['Abdulmohsen Almalawi', 'Zahir Tari', ME, 'Xun Yi'], parts=[CH1]),
            CH1: crossref('other', parent=SCADA),      # Crossref really has no authors here
            EDITED: crossref('book', editors=['Mohamed Kharrat', 'Nouressadat Touafek', ME]),
            VECOS: crossref('book', editors=['Belgacem Ben Hedia', 'Yassine Maleh', ME]),
        })
        out = redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def book(self, doi=SCADA, verified=True, excluded=None, linked=True, tenant=None):
        paper = self.paper(verified=verified, excluded=excluded, tenant=tenant)
        self.cur.execute('UPDATE "ResearchPaper" SET "DOI" = %s WHERE "PaperID" = %s', [doi, paper])
        if linked:
            self.author(paper, self.uid)
        return paper

    def new(self, doi, kind=None, ships=None, **kw):
        work = {**self.work(*(ships or [base.ship(ME, **base.STRONG)])), 'doi': f'https://doi.org/{doi}', 'type': kind}
        return self.sync(work, **kw), work

    def outcome(self, result):
        source, marked, excluded = self.lock(result['paper_id'])
        return result['action'], excluded, bool(marked)

    def judge(self, doi, kind=None):
        return tuple(rules.judge_new_paper(self.cur, doi, self.uid, self.tenant, kind))

    COUNTS, PART, EDITOR = (None, None), ('part_of_counted_book', None), ('editor_not_author', None)
    ROLE, UNSURE = (None, 'book_role_unclear'), (None, 'book_part_unclear')

    # -- a part of a stored book ------------------------------------------------

    def test_chapter_of_a_counted_authored_book(self):
        book = self.book()
        result, _ = self.new(CH1, 'book-chapter')
        self.assertEqual(self.outcome(result), ('linked', 'part_of_counted_book', False))
        self.assertIsNotNone(self.one('SELECT "ExcludedAt" FROM "ResearchPaper" WHERE "PaperID" = %s', result['paper_id']))
        self.assertIsNone(self.lock(book)[2])

    def test_the_book_must_be_counted_itself(self):
        for kw in (dict(verified=None), dict(verified=False), dict(excluded='editor_not_author'), dict(tenant=self.tenant2)):
            with self.subTest(kw):
                book = self.book(**kw)
                self.assertEqual(self.judge(CH1), self.COUNTS)
                self.cur.execute('UPDATE "ResearchPaper" SET "DOI" = NULL WHERE "PaperID" = %s', [book])
        self.assertEqual(self.judge(CH1), self.COUNTS)

    def test_a_part_found_only_by_crossrefs_link(self):
        self.book()
        self.works['10.9999/odd-name'] = crossref('book-chapter', [ME], parent=SCADA)
        self.assertEqual(self.judge('10.9999/odd-name'), self.PART)

    def test_a_co_author_who_is_not_linked_to_the_book_yet(self):
        self.book(linked=False)
        self.assertEqual(self.judge(CH1), self.PART)        # Crossref names the member as an author of the book
        self.works[SCADA] = crossref('monograph', ['Zahir Tari'])
        self.assertEqual(self.judge(CH1), self.UNSURE)

    def test_own_chapter_in_an_edited_book_counts(self):
        """Also in a book the member edited, when that book is stored as counted by mistake."""
        chapter = EDITED + '_3'
        self.book(EDITED)
        self.works[chapter] = crossref('book-chapter', [ME], parent=EDITED)
        result, _ = self.new(chapter, 'book-chapter')
        self.assertEqual(self.outcome(result), ('linked', None, False))

    def test_editors_in_the_author_field(self):
        """10.1201/9781003649670: Crossref lists the editors as authors; the chapters show it."""
        book = '10.1201/9781003649670'
        self.works.update({
            book: crossref('book', ['Mariya Ouaissa', ME], parts=[f'{book}-{n}' for n in (1, 2, 3)]),
            f'{book}-1': crossref('book-chapter'), f'{book}-2': crossref('book-chapter', ['Jane Doe', 'John Roe']),
            f'{book}-3': crossref('book-chapter', ['Ana Lima', 'Per Holm']), f'{book}-4': crossref('book-chapter', [ME])})
        self.assertEqual(self.judge(book, 'book'), self.ROLE)
        self.book(book)
        self.assertEqual(self.judge(f'{book}-4', 'book-chapter'), self.COUNTS)

    def test_no_answer_about_the_book(self):
        self.book()
        del self.works[SCADA]
        self.assertEqual(self.judge(CH1), self.UNSURE)
        self.book('10.9999/article')
        for doi, kind in (('10.9999/article-1', 'article'), ('10.9999/article-1', None)):
            self.assertEqual(self.judge(doi, kind), self.COUNTS)     # "-1" alone does not make it a book
        self.works['10.9999/article'] = crossref('journal-article', [ME])
        self.assertEqual(self.judge('10.9999/article-1'), self.COUNTS)

    # -- a whole book -------------------------------------------------------------

    def test_only_an_editor(self):
        for doi in (EDITED, VECOS):
            result, _ = self.new(doi, 'book')
            self.assertEqual(self.outcome(result), ('linked', 'editor_not_author', False))

    def test_an_author_counts(self):
        self.assertEqual(self.judge(SCADA, 'book'), self.COUNTS)
        self.assertEqual(self.outcome(self.new(SCADA, 'book')[0]), ('linked', None, False))

    def test_not_sure(self):
        for name, item in (('both lists', crossref('book', [ME], [ME, 'Jane Doe'])),
                           ('in no list', crossref('book', ['Jane Doe'])), ('no names', crossref('proceedings')),
                           ('author of proceedings', crossref('proceedings', [ME])),
                           ('author of an edited book', crossref('edited-book', [ME])),
                           ('Crossref does not know it', {}), ('no answer', None)):
            with self.subTest(name):
                self.works['10.9999/book'] = item
                self.assertEqual(self.judge('10.9999/book', 'book'), self.ROLE)

    def test_not_a_book(self):
        for kind, openalex in (('journal-article', 'article'), ('proceedings-article', 'article'),
                               ('book-chapter', 'book-chapter'), ('journal-article', 'book')):
            self.works['10.9999/plain'] = crossref(kind, [ME])
            self.assertEqual(self.judge('10.9999/plain', openalex), self.COUNTS)
        self.assertEqual(self.judge(None), self.COUNTS)
        self.assertEqual(self.judge(None, 'book'), self.ROLE)

    # -- review -----------------------------------------------------------------------

    def test_review_stays_until_a_person_decides(self):
        self.works['10.9999/book'] = crossref('book', ['Jane Doe'])
        result, work = self.new('10.9999/book', 'book')
        paper = result['paper_id']
        for _ in range(2):              # strong evidence about the person does not link on the next run either
            self.assertEqual((self.lock(paper), self.linked(paper), self.queued(paper)),
                             (('manual-review', True, None), [], [(self.uid, 'PENDING', 'book_role_unclear')]))
            self.assertEqual(self.sync(work)['action'], 'review')
        self.assertEqual(al.link_blocked(self.cur, paper, self.uid), 'book_role_unclear')
        self.cur.execute('UPDATE "AuthorReviewQueue" SET "Status" = \'REJECTED\' WHERE "PaperID" = %s', [paper])
        self.assertEqual(self.sync(work)['action'], 'blocked')
        self.assertEqual(self.lock(paper), ('manual-review', True, None))

    def test_the_review_page_explains_it_and_confirm_links(self):
        self.works['10.9999/book'] = crossref('book', ['Jane Doe'])
        paper = self.new('10.9999/book', 'book')[0]['paper_id']
        review = self.one('SELECT "ReviewID" FROM "AuthorReviewQueue" WHERE "PaperID" = %s', paper)
        self.assertIn('only edited it', al.REASONS['book_role_unclear'])
        admin = SimpleNamespace(user_id=self.user('Ada Admin', user_type='Admin'), tenant_id=self.tenant, user_type='Admin',
                                is_authenticated=True, is_active=True, is_superuser=True, email='a@example.test',
                                has_litrix_perm=lambda p: True)
        request = base.APIRequestFactory().post('/', {'decision': 'CONFIRMED'}, format='json')
        base.force_authenticate(request, user=admin)
        with patch.object(base.views, 'audit', create=True), \
                patch.object(base.views, 'affiliation_auto_verify', create=True):
            answer = base.views.review_queue_decide(request, review_id=review)
        self.assertEqual(answer.status_code, 200, getattr(answer, 'data', None))
        self.assertEqual((self.linked(paper), self.lock(paper)[0]), ([self.uid], None))

    # -- only new papers, every importer --------------------------------------------

    def test_a_stored_paper_never_changes(self):
        self.book()
        paper = self.paper(verified=True)
        self.cur.execute('UPDATE "ResearchPaper" SET "DOI" = %s WHERE "PaperID" = %s', [VECOS, paper])
        result, _ = self.new(VECOS, 'book')
        self.assertEqual((result['paper_id'], result['was_new'], self.lock(paper)[2]), (paper, False, None))

    def test_dry_run_decides_the_same_and_writes_nothing(self):
        self.works['10.9999/book'] = crossref('book', ['Jane Doe'])
        before = self.one('SELECT COUNT(*) FROM "ResearchPaper"')
        papers = base.openalex_new_papers.RunPapers()
        self.assertEqual(self.new(VECOS, 'book', apply=False, preview=papers)[0]['action'], 'linked')
        result, work = self.new('10.9999/book', 'book', apply=False, preview=papers)
        self.assertEqual(result['action'], 'review')
        self.assertEqual(self.sync(work, self.user('Laila Ghamdi', base.OTHER), apply=False, preview=papers)['action'], 'review')
        self.assertEqual([s.excluded_reason for s in papers.states.values()], ['editor_not_author', None])
        self.assertEqual(self.one('SELECT COUNT(*) FROM "ResearchPaper"'), before)

    def test_a_preprint_stays_a_preprint(self):
        self.works['10.48550/arxiv.2601.00001'] = crossref('book', editors=[ME])
        self.assertEqual(self.outcome(self.new('10.48550/arxiv.2601.00001', 'book')[0])[1], 'preprint')

    def test_both_scholar_scripts(self):
        for n, script in enumerate(('scholar', 'new_papers'), 1):
            with self.subTest(script=script):
                self.older_paper()
                editor, unsure, plain, stored = (self.article(20 * n + i, 2025) for i in range(4))
                dois = [f'10.9999/s{n}-{i}' for i in range(4)]
                for i, (a, doi) in enumerate(zip((editor, unsure, plain, stored), dois)):
                    self.known(a, base.ship(ME, **base.STRONG), doi=doi, wid=f'W{n}{i}', year=2025)
                self.works.update({dois[0]: crossref('book', editors=[ME]), dois[1]: crossref('book'),
                                   dois[2]: crossref('journal-article', [ME]), dois[3]: crossref('book', editors=[ME])})
                old = self.stored(stored, year=2025)
                self.run_script(script, editor, unsure, plain, stored)
                papers = [self.state(a)[0] for a in (editor, unsure, plain)]
                self.assertEqual([self.lock(p) for p in papers],
                                 [(None, None, 'editor_not_author'), ('manual-review', True, None), (None, None, None)])
                self.assertEqual([self.linked(p) for p in papers], [[self.uid], [], [self.uid]])
                self.assertEqual(self.queued(papers[1]), [(self.uid, 'PENDING', 'book_role_unclear')])
                self.assertIsNone(self.lock(old)[2])

    def test_manual_py(self):
        self.works['10.9999/unsure'] = crossref('book')
        connection = SimpleNamespace(cursor=lambda: SimpleNamespace(
            execute=self.cur.execute, fetchone=self.cur.fetchone, close=lambda: None, connection=self.cur.connection),
            commit=lambda: None)
        info = {'name': ME, 'lastname_validators': ['harbi'], 'papers': [
            {'title': 'A volume of proceedings from manual.py', 'year': 2024, 'doi': VECOS},
            {'title': 'A book nobody describes in manual.py', 'year': 2024, 'doi': '10.9999/unsure'}]}
        for _ in range(2):
            manual.process_researcher(connection, self.uid, info, manual=True, tenant_id=self.tenant)
            editor, unsure = (self.one('SELECT "PaperID" FROM "ResearchPaper" WHERE "Title" = %s', p['title'])
                              for p in info['papers'])
            self.assertEqual((self.lock(editor), self.linked(editor)), ((None, None, 'editor_not_author'), [self.uid]))
            self.assertEqual((self.lock(unsure), self.linked(unsure)), (('manual-review', True, None), []))


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    suite.addTests(BookRuleTests(name) for name in sorted(vars(BookRuleTests)) if name.startswith('test_'))
    return suite


if __name__ == '__main__':
    unittest.main()
