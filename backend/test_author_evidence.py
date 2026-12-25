# Tests for author_evidence.py: every row of the rule's table, the strict
# address check, and joining OpenAlex with Crossref. Pure: no DB, no network.
#
# Hard requirement: DATABASE_URL is pinned to ::1:5433/litrix_mt_test before
# anything is imported (the affiliation verifier reads its config at import)
# -- never production, never Neon, never .env.
#
# How to run this file:
#   cd backend
#   python test_author_evidence.py
import os
import sys
import unittest

os.environ['DATABASE_URL'] = 'postgresql://postgres@[::1]:5433/litrix_mt_test'
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import author_evidence as ev  # noqa: E402
from author_affiliation import _name_key  # noqa: E402

MINE, OTHER = '0000-0001-1111-1111', '0000-0002-2222-2222'
MY_ID, OTHER_ID = 'https://openalex.org/A111', 'https://openalex.org/A222'
UNI = 'Al-Baha University, Al-Baha 65528, Saudi Arabia'
OURS = 'Department of Computer Science, Faculty of Computing and Information, Al-Baha University, Saudi Arabia'
MEDICINE = 'Faculty of Medicine, Al-Baha University, Al-Baha, Saudi Arabia'
ELSEWHERE = 'Department of Computer Science, King Saud University, Riyadh, Saudi Arabia'
PATTERNS = [(1, 'Department of Computer Science'), (1, 'Computer Science Department')]


def user(name='Sami Harbi', orcid=MINE, openalex_id='A111', **copies):
    return {'UserID': 1, 'name_keys': [_name_key(name)] if name else [], 'Orcid_ID': orcid, 'ORCID_ID': None,
            'ORCID': None, 'OpenAlex_AuthorID': openalex_id, **copies}


def ship(name='Sami Harbi', *addresses, printed=None, profile=None, oa_id=None, **extra):
    return {'author': {'id': oa_id, 'display_name': extra.pop('display', name), 'orcid': profile},
            'raw_author_name': name, 'raw_orcid': printed, 'raw_affiliation_strings': list(addresses), **extra}


def crossref(given, family, *addresses, orcid=None):
    return {'given': given, 'family': family, 'affiliation': [{'name': a} for a in addresses],
            **({'ORCID': orcid} if orcid else {})}


class RuleTableTests(unittest.TestCase):
    def check(self, expected, *ships, member=None):
        found = ev.assess(ev.openalex_authors(ships), member or user(), PATTERNS)
        self.assertEqual((found['status'], found['reason']), expected)
        self.assertEqual(ev.may_link(found), expected[0] == 'strong')
        return found

    def test_printed_orcid_and_name(self):
        # The address does not matter here, even when missing or elsewhere.
        for addresses in ((), (OURS,), (ELSEWHERE,), (MEDICINE,)):
            with self.subTest(addresses=addresses):
                self.check(('strong', 'printed_orcid'),
                           ship('S. Harbi', *addresses, printed=f'https://orcid.org/{MINE}'))

    def test_printed_orcid_beside_another_name(self):
        self.check(('weak', 'printed_orcid_other_name'), ship('Omar Khan', OURS, printed=MINE))
        # It also stops a namesake on the same paper from being linked: the stored ORCID is in doubt.
        self.check(('weak', 'printed_orcid_other_name'), ship('Omar Khan', OURS, printed=MINE),
                   ship('Sami Harbi', OURS, oa_id=MY_ID))

    def test_printed_orcid_is_someone_elses(self):
        self.check(('weak', 'printed_orcid_differs'), ship('Sami Harbi', OURS, printed=OTHER, profile=MINE, oa_id=MY_ID))
        self.check(('weak', 'printed_orcid_differs'), ship('Sami Harbi', OURS, printed=OTHER))
        # A member with no stored ORCID has nothing to differ from.
        self.check(('strong', 'hint_name_address'), ship('Sami Harbi', OURS, printed=OTHER, oa_id=MY_ID),
                   member=user(orcid=None))

    def test_hint_with_name_and_albaha_address(self):
        for hint, names in (({'profile': MINE}, ['profile_orcid']), ({'oa_id': MY_ID}, ['openalex_id']),
                            ({'profile': MINE, 'oa_id': MY_ID}, ['profile_orcid', 'openalex_id'])):
            for address in (OURS, UNI):
                with self.subTest(hint=hint, address=address):
                    found = self.check(('strong', 'hint_name_address'), ship('Sami Harbi', address, **hint))
                    self.assertEqual((found['hints'], found['address']), (names, 'albaha'))

    def test_hint_with_another_college_campus_or_hospital(self):
        for address in (MEDICINE, 'Al-Baha University, Baljurashi campus', 'Al-Baha University Hospital'):
            with self.subTest(address=address):
                self.check(('weak', 'hint_other_unit'), ship('Sami Harbi', address, profile=MINE))

    def test_hint_with_an_address_elsewhere(self):
        self.check(('weak', 'hint_not_albaha'), ship('Sami Harbi', ELSEWHERE, profile=MINE, oa_id=MY_ID))

    def test_openalex_institution_guess_is_not_a_printed_address(self):
        guess = [{'id': 'https://openalex.org/I52207611', 'display_name': 'Al Baha University'}]
        self.check(('weak', 'hint_not_albaha'), ship('Sami Harbi', ELSEWHERE, profile=MINE, institutions=guess))
        self.check(('no_data', 'no_address'), ship('Sami Harbi', profile=MINE, institutions=guess))

    def test_hint_only(self):
        self.check(('weak', 'hint_other_name'), ship('Omar Khan', OURS, profile=MINE, oa_id=MY_ID))
        # The profile's display name is OpenAlex's too: only the printed name counts.
        self.check(('weak', 'hint_other_name'), ship('Omar Khan', OURS, profile=MINE, display='Sami Harbi'))

    def test_name_only_and_nobody(self):
        self.check(('weak', 'name_only'), ship('Sami Harbi', OURS))
        self.check(('weak', 'name_only'), ship('Sami Harbi', OURS, profile=OTHER, oa_id=OTHER_ID))
        self.check(('weak', 'nobody_with_this_name'), ship('Omar Khan', OURS))

    def test_no_data_is_not_weak(self):
        self.check(('no_data', 'no_address'), ship('Sami Harbi', profile=MINE))
        self.check(('no_data', 'no_address'), ship('Sami Harbi'))
        self.check(('no_data', 'no_author_list'))
        self.check(('no_data', 'member_has_no_name'), ship('Sami Harbi', OURS, printed=MINE), member=user(name=None))

    def test_a_better_author_wins_whatever_the_order(self):
        namesake = ship('Sami Harbi', MEDICINE, printed=OTHER)
        real = ship('S. Harbi', OURS, oa_id=MY_ID)
        for ships in ((namesake, real), (real, namesake)):
            found = self.check(('strong', 'hint_name_address'), *ships)
            self.assertEqual(found['author']['name'], 'S. Harbi')

    def test_old_records_without_raw_orcid_are_hints(self):
        old = ship('Sami Harbi', ELSEWHERE, profile=MINE)
        del old['raw_orcid']
        author, = ev.openalex_authors([old])
        self.assertEqual((author['printed_orcid_known'], author['printed_orcids']), (False, set()))
        self.check(('weak', 'hint_not_albaha'), old)
        self.assertTrue(ev.openalex_authors([ship('Sami Harbi')])[0]['printed_orcid_known'])

    def test_member_orcid_is_the_one_an_admin_edits(self):
        self.assertEqual(ev.member_orcid(user(orcid=f'https://orcid.org/{MINE}', ORCID_ID=OTHER)), MINE)
        self.assertEqual(ev.member_orcid(user(orcid='', ORCID_ID=OTHER)), OTHER)
        self.assertEqual(ev.member_orcid(user(orcid=None, ORCID=OTHER)), OTHER)
        self.assertEqual(ev.member_orcid(user(orcid=None)), '')
        # An old copy that was corrected in Users is no longer evidence.
        self.check(('weak', 'printed_orcid_differs'), ship('Sami Harbi', OURS, printed=OTHER, oa_id=MY_ID),
                   member=user(ORCID_ID=OTHER))

    def test_empty_identifiers_never_match_each_other(self):
        self.check(('weak', 'name_only'), ship('Sami Harbi', OURS), member=user(orcid=None, openalex_id=None))


class AddressTests(unittest.TestCase):
    def check(self, expected, *texts):
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(ev.address_status(text if isinstance(text, list) else [text], PATTERNS), expected)

    def test_ours_or_university_only(self):
        self.check('albaha', OURS, UNI, 'جامعة الباحة، المملكة العربية السعودية',
                   'كلية الحاسبات والمعلومات، جامعة الباحة', 'Computer Science, Al-Baha University',
                   'College of Computer Science and Information Technology, Al-Baha University',
                   'Department of Computer Science, Al-Baha University, Al Aqiq, Saudi Arabia',
                   'Al-Baha University, Main Campus, Al Aqiq', 'Al Baha University campus',
                   'Mr Mandil Makki, Computer Science, Al-Baha University, Makkah Road',
                   # A second job at another university is not another Al-Baha college.
                   [OURS, 'National School of Engineers of Sfax, University of Sfax, Tunisia'])

    def test_another_college(self):
        self.check('other_unit', MEDICINE, 'Department of Biology, Al-Baha University',
                   'Department of Computer Science, Faculty of Science and Arts, Al-Baha University',
                   'Applied College, Al-Baha University', 'College of Engineering, Al-Baha University',
                   'كلية العلوم والآداب، جامعة الباحة')

    def test_address_cut_in_two(self):
        self.check('other_unit', [UNI, 'Biology Department, Faculty of Sciences, Al-Baha, Saudi Arabia'],
                   [UNI, 'Department of Physics, Al Bahah, Saudi Arabia'])
        self.check('albaha', [UNI, 'Department of Information Systems, Faculty of Computing, Al-Baha, Saudi Arabia'],
                   [UNI, 'Al-Baha, Saudi Arabia'])

    def test_another_campus(self):
        self.check('other_unit', 'Computer Science, Al-Baha University, Baljurashi',
                   'Al-Baha University, Almandaq', 'Al-Baha University, Al-Makhwah campus', 'Al Baha University, Qilwah',
                   'Al-Baha University, Northern branch', 'جامعة الباحة، فرع المخواة', 'جامعة الباحة، بلجرشي')

    def test_hospital(self):
        self.check('other_unit', 'Al-Baha University Hospital', [UNI, 'King Fahad Hospital, Al-Baha, Saudi Arabia'],
                   [UNI, 'College of Medicine, King Khalid University, Abha'], 'مستشفى جامعة الباحة')

    def test_elsewhere_and_missing(self):
        self.check('not_albaha', ELSEWHERE, 'King Fahad Hospital, Al-Baha, Saudi Arabia')
        self.check('missing', [])


class MergeTests(unittest.TestCase):
    def merge(self, ships, message):
        return ev.merge_authors(ev.openalex_authors(ships), ev.crossref_authors({'author': message}))

    def test_crossref_adds_the_printed_orcid_and_the_missing_address(self):
        merged = self.merge([ship('Omar Khan', ELSEWHERE), ship('Sami Harbi', oa_id=MY_ID)],
                            [crossref('Omar', 'Khan'), crossref('Sami', 'Harbi', OURS, orcid=f'http://orcid.org/{MINE}')])
        self.assertEqual([(a['name'], a['printed_orcids'], a['affiliations']) for a in merged],
                         [('Omar Khan', set(), [ELSEWHERE]), ('Sami Harbi', {MINE}, [OURS])])
        self.assertEqual(ev.assess(merged, user(), PATTERNS)['reason'], 'printed_orcid')

    def test_lists_of_different_length_are_joined_by_a_unique_name_only(self):
        merged = self.merge([ship('Sami Harbi', oa_id=MY_ID)],
                            [crossref('Omar', 'Khan', MEDICINE), crossref('S.', 'Harbi', OURS)])
        self.assertEqual([(a['name'], a['affiliations']) for a in merged],
                         [('Sami Harbi', [OURS]), ('Omar Khan', [MEDICINE])])

    def test_two_namesakes_are_never_joined_by_guess(self):
        merged = self.merge([ship('S. Harbi', oa_id=MY_ID)],
                            [crossref('Sami', 'Harbi', OURS), crossref('Saleh', 'Harbi', MEDICINE, orcid=OTHER)])
        self.assertEqual(len(merged), 3)
        self.assertEqual((merged[0]['affiliations'], merged[0]['printed_orcids']), ([], set()))

    def test_two_sources_with_two_printed_orcids(self):
        merged = self.merge([ship('Sami Harbi', OURS, printed=MINE)], [crossref('Sami', 'Harbi', orcid=OTHER)])
        found = ev.assess(merged, user(), PATTERNS)
        self.assertEqual((found['status'], found['reason']), ('weak', 'printed_orcid_conflict'))

    def test_one_source_only(self):
        self.assertEqual(ev.merge_authors([], []), [])
        self.assertEqual(len(self.merge([], [crossref('Sami', 'Harbi')])), 1)
        self.assertEqual(len(self.merge([ship('Sami Harbi')], [])), 1)
        self.assertEqual(ev.crossref_authors(None), [])


if __name__ == '__main__':
    unittest.main(verbosity=1)
