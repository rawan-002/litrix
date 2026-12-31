"""middle_initial_conflict() compares names of the same script only, and what
that changes for its callers.

No database and no network, invented people. The Al-Baha text detector is a
small stand-in, so the module it normally comes from is not loaded.

    cd backend && python test_middle_initial_script.py
"""
import os
import re
import sys
import types
import unittest

os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
os.environ['DJANGO_SETTINGS_MODULE'] = 'litrix_backend.settings_local_test'
import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False

_ALBAHA = r'\bal[\s-]?baha univ'
sys.modules['affiliation_verifier'] = types.SimpleNamespace(
    ALBAHA_NAME_PATTERNS=[_ALBAHA], detect_albaha_in_text=lambda text: bool(re.search(_ALBAHA, text.lower())))
BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [BACKEND, os.path.join(BACKEND, 'tools')]
import django  # noqa: E402
django.setup()

import author_linking  # noqa: E402
from author_affiliation import _name_key  # noqa: E402
from author_evidence import STRONG  # noqa: E402
from author_identity_check import check_paper, middle_initial_conflict  # noqa: E402
from wos_export import PrintedAuthor  # noqa: E402
from wos_service import stored_papers, upload  # noqa: E402

ARABIC = 'سامي يحيى مرضي الحربي'
RID = 'AAA-1111-2020'


def member(*names, **columns):
    return {'UserID': 7, 'TenantID': 1, 'display': names[0], 'names': set(names), 'orcids': set(), 'ORCID_ID': None,
            'Orcid_ID': None, 'ORCID': None, 'OpenAlex_AuthorID': None, 'WosResearcherID': RID,
            'name_keys': [_name_key(n) for n in names], **columns}


ARABIC_MIDDLE = member('Sami Harbi', ARABIC)                        # the only middle names are Arabic
BOTH = member('Sami Harbi', 'Sami Yahya Harbi', ARABIC)


class ConflictTests(unittest.TestCase):

    def check(self, *cases):
        for printed, user, expected in cases:
            with self.subTest(printed=printed, names=user['names']):
                self.assertIs(middle_initial_conflict(printed, user), expected)

    def test_a_latin_initial_is_not_compared_with_an_arabic_name(self):
        self.check(('Sami Y. Harbi', ARABIC_MIDDLE, None), ('Sami I. Harbi', ARABIC_MIDDLE, None),
                   ('Harbi, S. I.', ARABIC_MIDDLE, None), ('سامي إبراهيم الحربي', member('Sami Yahya Harbi'), None))

    def test_real_latin_conflicts_are_still_found(self):
        self.check(('Sami I. Harbi', BOTH, True), ('Harbi, S. I.', BOTH, True), ('Sami Ibrahim Harbi', BOTH, True),
                   ('Sami I. Harbi', member('Sami Yahya Harbi'), True))

    def test_the_same_initial_is_no_conflict(self):
        self.check(('Sami Y. Harbi', BOTH, False), ('Harbi, S. Y.', BOTH, False), ('Sámi Ý. Harbi', BOTH, False))

    def test_arabic_names_are_compared_with_arabic_names(self):
        self.check(('سامي إبراهيم الحربي', BOTH, True), ('سامي يحيى الحربي', BOTH, False),
                   ('سامي مرضي الحربي', ARABIC_MIDDLE, False), ('سامي الحربي', BOTH, None))

    def test_nothing_to_compare(self):
        self.check(('Sami Harbi', BOTH, None), ('Sami I. Harbi', member('Sami Harbi'), None), ('', BOTH, None),
                   ('Sami I. Harbi', member('Sami Harbi', name_keys=[]), None))


class CallerTests(unittest.TestCase):
    """The three callers, and the check itself, with a Latin "S. I. Harbi"."""

    ADDRESS = 'Al Baha Univ, Fac Comp & Informat, Al Baha, Saudi Arabia'

    def test_author_linking(self):
        found = {'status': STRONG, 'reason': 'printed_orcid', 'address': 'college', 'author': {'name': 'Sami I. Harbi'}}
        self.assertEqual(author_linking.decide(None, ARABIC_MIDDLE, found).action, author_linking.LINK)
        decision = author_linking.decide(None, BOTH, found)
        self.assertEqual((decision.action, decision.reason), (author_linking.REVIEW, author_linking.MIDDLE_INITIAL))

    def record(self):
        return types.SimpleNamespace(authors=[PrintedAuthor('Harbi, S. I.', (), (self.ADDRESS,), (RID,))])

    def test_stored_papers(self):
        for user, differs in ((ARABIC_MIDDLE, False), (BOTH, True)):
            found, (issue,) = stored_papers.match_members(self.record(), [user], set())
            self.assertEqual((list(found), issue['Issue']), ([7], 'link_candidate'))
            self.assertEqual('the middle initials differ' in issue['Detail'], differs)

    def test_upload(self):
        for user, proven, unsure in ((ARABIC_MIDDLE, [7], {}), (BOTH, [], {7: author_linking.MIDDLE_INITIAL})):
            members = object.__new__(upload._Members)       # without its database reads
            members.users, members.everyone, members.patterns = {7: user}, [user], []
            found = members.find(self.record())
            self.assertEqual((list(found[0]), {k: v[1] for k, v in found[1].items()}, found[2]), (proven, unsure, {}))

    def test_the_identity_check_reports_it_and_decides_nothing(self):
        entry = {'author': {'display_name': 'Sami I. Harbi'}, 'raw_author_name': 'Sami I. Harbi',
                 'raw_affiliation_strings': ['Department of Computer Science, Al-Baha University']}
        for user, conflict in ((ARABIC_MIDDLE, None), (BOTH, True)):
            result = check_paper([entry], [user], {})
            self.assertEqual((result['status'], result['members'][0]['middle_initial_conflict']), ('confirmed', conflict))


if __name__ == '__main__':
    unittest.main()
