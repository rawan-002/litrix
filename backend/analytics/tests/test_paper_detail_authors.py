# The author list of GET /api/public/u/<tenant>/papers/<id>/detail/, for each
# place the co-authors can come from. Fixture of test_albaha_only.py: invented
# data, ::1:5433/litrix_mt_test only, always rolled back.
#
#   cd backend
#   python analytics/tests/test_paper_detail_authors.py
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from analytics.tests import test_albaha_only as site  # noqa: E402  (sets up Django, so it is first)
from analytics import public_views  # noqa: E402

PAPER = site.CONFIRMED      # members: Mona Member, Omar Other


class PaperDetailAuthorsTests(unittest.TestCase):
    setUp = site.AlbahaOnlyTests.setUp
    public = site.AlbahaOnlyTests.public
    read = staticmethod(site.AlbahaOnlyTests.read)

    def authors(self, raw=None):
        if raw is not None:
            self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s::jsonb WHERE "PaperID" = %s',
                             [json.dumps(raw), PAPER])
        paper = self.public(public_views.paper_detail, paper_id=PAPER)
        self.assertEqual([a['name'] for a in paper['internal_authors']], ['Mona Member', 'Omar Other'])
        self.assertEqual(set(paper['internal_authors'][0]),
                         {'user_id', 'litrix_id', 'name', 'order', 'is_corresponding', 'has_profile'})
        for author in paper['external_authors']:
            self.assertEqual(set(author), {'name', 'affiliation'})
        return [(a['name'], a['affiliation']) for a in paper['external_authors']]

    def test_stored_rows(self):
        for name in ('Member, M.', 'Stiawan, D.', 'Other, O.A.'):
            self.cur.execute('INSERT INTO "ExternalAuthors" ("FullName","Affiliation","PaperID") VALUES (%s,%s,%s)',
                             [name, 'One University| Two University', PAPER])
        self.assertEqual(self.authors(), [('Stiawan, D.', None)])

    def test_scholar_string_and_authorships(self):
        self.assertEqual(self.authors({
            'authors': 'MK Member, N Akhtar, O Other, ...',
            'authorships': [
                {'author': {'display_name': 'Mona K. Member'}},
                {'author': {'display_name': 'Nikhat Akhtar'}, 'institutions': [{'display_name': 'One University'}]},
                {'author': {'display_name': 'Omar Other'}}]}), [('Nikhat Akhtar', 'One University')])

    def test_scopus_field_and_list(self):
        self.assertEqual(self.authors({
            'Authors': 'Member, M.| Stiawan, D.',
            'authors': ['Deris Stiawan', {'name': 'Mona Member'}]}), [('Deris Stiawan', None)])

    def test_authorships_of_another_paper_are_still_skipped(self):
        self.assertEqual(self.authors({
            'authors': 'M Member, N Akhtar',
            'authorships': [{'author': {'display_name': 'Haruto Tanaka'}}]}), [('N Akhtar', None)])

    def test_member_with_an_arabic_name_on_show(self):
        self.cur.execute('UPDATE "Users" SET "FirstName" = %s, "LastName" = %s WHERE "UserID" = %s',
                         ['منى', 'العضو', site.MEMBER])
        self.cur.execute('UPDATE "ResearchPaper" SET "RawData_Log" = %s::jsonb WHERE "PaperID" = %s',
                         [json.dumps({'authors': 'M Member, N Akhtar'}), PAPER])
        paper = self.public(public_views.paper_detail, paper_id=PAPER)
        self.assertEqual([a['name'] for a in paper['external_authors']], ['N Akhtar'])


if __name__ == '__main__':
    unittest.main()
