# Department Attribution -- Slice 1: pure unit tests for matcher.py.
#
# No database, no Django, no network -- these are plain unittest.TestCase
# tests over pure functions. The ONE place this file touches anything
# external is ArabicAliasCodepointOrderTests, which reads the REAL seed
# migration file from disk (never a hand-typed copy of its Arabic
# strings) to re-verify the exact property called out in the task: every
# Arabic DepartmentAlias pattern must be stored in LOGICAL (non-reversed)
# reading order.
#
# How to run this file:
#   cd backend
#   python department_attribution/test_matcher.py
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from department_attribution import matcher as m  # noqa: E402

# Production departments (TenantID=1, all CollegeID=1), matching the real
# seed migration exactly.
DEPT_IT, DEPT_NETWORKS, DEPT_CS, DEPT_SE = 1, 2, 3, 4

ALIASES = [
    (DEPT_IT, 'Department of Information Technology'),
    (DEPT_IT, 'Dept. of Information Technology'),
    (DEPT_IT, 'Information Technology Department'),
    (DEPT_IT, 'IT Department'),
    (DEPT_NETWORKS, 'Networks and Systems Department'),
    (DEPT_NETWORKS, 'Systems and Networks Department'),
    (DEPT_NETWORKS, 'Department of Networks and Systems'),
    (DEPT_NETWORKS, 'Department of Systems and Networks'),
    (DEPT_CS, 'Department of Computer Science'),
    (DEPT_CS, 'Dept. of Computer Science'),
    (DEPT_CS, 'Computer Science Department'),
    (DEPT_CS, 'Dept. of CS'),
    (DEPT_SE, 'Department of Software Engineering'),
    (DEPT_SE, 'Dept. of Software Engineering'),
    (DEPT_SE, 'Software Engineering Department'),
    (DEPT_IT, 'قسم تقنية المعلومات'),
    (DEPT_NETWORKS, 'قسم الشبكات والنظم'),
    (DEPT_NETWORKS, 'قسم النظم والشبكات'),
    (DEPT_CS, 'قسم علوم الحاسب'),
    (DEPT_SE, 'قسم هندسة البرمجيات'),
    # Slice 3 -- Information Systems family (old name of DEPT_NETWORKS),
    # matching 20261204b_department_aliases_v2.sql exactly.
    (DEPT_NETWORKS, 'Department of Information Systems'),
    (DEPT_NETWORKS, 'Department of Information System'),
    (DEPT_NETWORKS, 'Dept. of Information Systems'),
    (DEPT_NETWORKS, 'Information Systems Department'),
    (DEPT_NETWORKS, 'Department of Computer Information Systems'),
    (DEPT_NETWORKS, 'Department of Computer Information System'),
    (DEPT_NETWORKS, 'Dept. of Computer Information Systems'),
    (DEPT_NETWORKS, 'Computer Information Systems Department'),
    (DEPT_NETWORKS, 'Department of CIS'),
    (DEPT_NETWORKS, 'Dept. of CIS'),
    (DEPT_NETWORKS, 'CIS Department'),
    (DEPT_NETWORKS, 'Department of Systems and Networking'),
    (DEPT_NETWORKS, 'Systems and Networking Department'),
    (DEPT_NETWORKS, 'قسم نظم المعلومات'),
]


class NormalizationTests(unittest.TestCase):
    def test_none_and_empty_are_safe(self):
        self.assertEqual(m.normalize_affiliation_text(None), '')
        self.assertEqual(m.normalize_affiliation_text(''), '')

    def test_unicode_dash_variants_fold_to_ascii_hyphen(self):
        # U+2010, U+2013, U+2014 -- all must fold the same as ASCII '-'.
        for dash in ('‐', '–', '—'):
            text = f'Al{dash}Baha University'
            self.assertIn('al-baha university', m.normalize_affiliation_text(text))

    def test_unicode_space_variants_fold_to_ascii_space(self):
        text = 'Department of Computer Science'
        self.assertEqual(m.normalize_affiliation_text(text), 'department of computer science')

    def test_dept_abbreviation_expands_before_punctuation_strip(self):
        self.assertEqual(
            m.normalize_affiliation_text('Dept. of Computer Science'),
            m.normalize_affiliation_text('Department of Computer Science'),
        )
        self.assertEqual(
            m.normalize_affiliation_text('Dept of Computer Science'),  # no trailing period
            m.normalize_affiliation_text('Department of Computer Science'),
        )

    def test_whitespace_collapses(self):
        self.assertEqual(
            m.normalize_affiliation_text('Department   of\tComputer   Science'),
            'department of computer science',
        )


class ArabicNfkcNotNfkdTests(unittest.TestCase):
    """NFKD would decompose Arabic alef variants (أ إ آ) into a bare alef
    plus a COMBINING hamza/madda mark; if that mark is then stripped
    (as a naive diacritic-removal pass would), distinct letters get
    wrongly unified. NFKC does not have this problem."""

    def test_alef_variants_round_trip_distinctly_under_normalization(self):
        alef_hamza_above = 'أ'   # أ
        alef_hamza_below = 'إ'   # إ
        alef_madda = 'آ'         # آ
        bare_alef = 'ا'          # ا
        normalized = {
            m.normalize_affiliation_text(c) for c in
            (alef_hamza_above, alef_hamza_below, alef_madda, bare_alef)
        }
        # All four must remain DISTINCT after normalization -- if NFKD had
        # been used and a combining-mark strip applied, they would
        # wrongly collapse to the same bare alef.
        self.assertEqual(len(normalized), 4)

    def test_tashkeel_is_stripped_from_arabic_text(self):
        with_tashkeel = 'قِسْمُ عُلُومِ الْحَاسِبِ'  # same word, with diacritics
        without_tashkeel = 'قسم علوم الحاسب'
        self.assertEqual(
            m.normalize_affiliation_text(with_tashkeel),
            m.normalize_affiliation_text(without_tashkeel),
        )

    def test_tashkeel_stripping_never_touches_latin_combining_marks(self):
        # A Latin combining mark (e.g. an accent) must survive untouched --
        # only Arabic-block diacritics are in scope.
        text = 'Al-Baha Université'  # é as a single precomposed char
        self.assertIn('université', m.normalize_affiliation_text(text))


class RealAffiliationStringsTests(unittest.TestCase):
    """Every real affiliation string from the task, asserted against its
    correct department."""

    def _resolve(self, text):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(text, ALIASES)
        return dept_id, basis

    def test_computer_science_variant_1(self):
        dept_id, basis = self._resolve(
            'Department of Computer Science, Al-baha University, Albaha, Saudi Arabia')
        self.assertEqual((dept_id, basis), (DEPT_CS, 'affiliation'))

    def test_computer_science_variant_2_with_dept_abbreviation_and_faculty_name(self):
        dept_id, basis = self._resolve(
            'Dept. of Computer Science, College of Computing and Information, '
            'Al-Baha University, Alaqiq, Saudi Arabia')
        self.assertEqual((dept_id, basis), (DEPT_CS, 'affiliation'))

    def test_software_engineering_no_comma_before_university(self):
        dept_id, basis = self._resolve(
            'Department of Software Engineering AlBaha University, Saudi Arabia')
        self.assertEqual((dept_id, basis), (DEPT_SE, 'affiliation'))

    def test_information_technology_with_postal_code(self):
        dept_id, basis = self._resolve(
            'Department of Information Technology, Faculty of Computing and Information, '
            'Al-Baha University, Alaqiq, 65779-7738, Saudi Arabia')
        self.assertEqual((dept_id, basis), (DEPT_IT, 'affiliation'))

    def test_networks_department_name_first_word_order(self):
        dept_id, basis = self._resolve(
            'Systems and Networks Department, Faculty of Computing and Information, '
            'Al-Baha University, Al-Baha, Saudi Arabia')
        self.assertEqual((dept_id, basis), (DEPT_NETWORKS, 'affiliation'))


class FacultyOnlyNeverMatchesTests(unittest.TestCase):
    """The critical trap: a faculty/college name containing a bare
    department-name SUBSTRING must never match, because every seeded
    alias requires an explicit marker ("Department of X"/"Dept. X"/"X
    Department"/"قسم X") that these faculty names never contain."""

    def _unresolved(self, text):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(text, ALIASES)
        self.assertEqual(basis, 'unresolved')
        self.assertIsNone(dept_id)
        self.assertEqual(all_matched, [])

    def test_college_of_computing_and_information(self):
        self._unresolved('College of Computing and Information, Albaha University')

    def test_faculty_of_computing_and_information(self):
        self._unresolved('Faculty of Computing and Information, Al-Baha University')

    def test_fcsit_acronym(self):
        self._unresolved('FCSIT, Al-Baha University')

    def test_the_critical_trap_fcsit_full_name_contains_computer_science_substring(self):
        # "Faculty of Computer Science and Information Technology" contains
        # BOTH "Computer Science" and "Information Technology" as bare
        # substrings, with no "Department"/"Dept."/marker word anywhere
        # near either -- must resolve to unresolved, not DEPT_CS or DEPT_IT.
        self._unresolved(
            'Faculty of Computer Science and Information Technology, Al-Baha University, KSA')

    def test_university_only_no_faculty_no_department(self):
        self._unresolved('Al-Baha University, Al-Baha, Saudi Arabia')


class MultiDepartmentAndMultiAffiliationTests(unittest.TestCase):
    def test_a_single_string_naming_two_departments(self):
        text = ('Department of Computer Science and Department of Software Engineering, '
                'Al-Baha University, Saudi Arabia')
        dept_id, basis, all_matched = m.resolve_department_for_authorship(text, ALIASES)
        self.assertEqual(basis, 'affiliation')
        self.assertEqual(set(all_matched), {DEPT_CS, DEPT_SE})

    def test_an_author_with_two_separate_affiliation_entries(self):
        # OpenAlex shape: raw_affiliation_strings as a LIST of two distinct
        # entries for one authorship (e.g. a joint appointment).
        raw = [
            'Department of Computer Science, Al-Baha University, Saudi Arabia',
            'Department of Software Engineering, Al-Baha University, Saudi Arabia',
        ]
        dept_id, basis, all_matched = m.resolve_department_for_authorship(raw, ALIASES)
        self.assertEqual(basis, 'affiliation')
        self.assertEqual(set(all_matched), {DEPT_CS, DEPT_SE})

    def test_non_albaha_affiliation_alongside_albaha_is_ignored(self):
        raw = [
            'Department of Computer Science, Stanford University, USA',
            'Department of Software Engineering, Al-Baha University, Saudi Arabia',
        ]
        dept_id, basis, all_matched = m.resolve_department_for_authorship(raw, ALIASES)
        # Only the Al-Baha segment (Software Engineering) is ever matched
        # against -- the Stanford segment is dropped before matching even
        # starts, so DEPT_CS must NOT appear here despite the literal
        # phrase "Department of Computer Science" being present in the
        # input.
        self.assertEqual((dept_id, basis, all_matched), (DEPT_SE, 'affiliation', [DEPT_SE]))

    def test_tie_break_prefers_current_department_when_among_matches(self):
        text = ('Department of Computer Science and Department of Software Engineering, '
                'Al-Baha University, Saudi Arabia')
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            text, ALIASES, current_department_id=DEPT_SE)
        self.assertEqual(dept_id, DEPT_SE)
        self.assertEqual(set(all_matched), {DEPT_CS, DEPT_SE})

    def test_tie_break_falls_back_to_first_match_when_current_department_not_among_matches(self):
        text = ('Department of Computer Science and Department of Software Engineering, '
                'Al-Baha University, Saudi Arabia')
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            text, ALIASES, current_department_id=DEPT_IT)  # not among the matches
        self.assertEqual(dept_id, DEPT_CS)  # first match in text/alias order

    def test_single_match_is_unaffected_by_current_department_param(self):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            'Department of Computer Science, Al-Baha University, Saudi Arabia',
            ALIASES, current_department_id=DEPT_SE)
        self.assertEqual(dept_id, DEPT_CS)


class ArabicAliasMatchingTests(unittest.TestCase):
    def test_each_arabic_alias_matches_its_own_department(self):
        cases = [
            ('قسم تقنية المعلومات، جامعة الباحة', DEPT_IT),
            ('قسم الشبكات والنظم، جامعة الباحة', DEPT_NETWORKS),
            ('قسم النظم والشبكات، جامعة الباحة', DEPT_NETWORKS),
            ('قسم علوم الحاسب، جامعة الباحة', DEPT_CS),
            ('قسم هندسة البرمجيات، جامعة الباحة', DEPT_SE),
        ]
        for text, expected_dept in cases:
            dept_id, basis, _ = m.resolve_department_for_authorship(text, ALIASES)
            self.assertEqual((dept_id, basis), (expected_dept, 'affiliation'), msg=text)


class ArabicAliasCodepointOrderTests(unittest.TestCase):
    """Re-verifies, directly against the REAL seed migration FILE on disk
    (never a hand-typed copy), that every Arabic DepartmentAlias pattern
    is stored in logical (non-reversed) reading order -- a terminal can
    render RTL text in a way that LOOKS reversed even when the
    underlying string is correct, so this checks Unicode codepoints, not
    visual rendering."""

    SEED_FILE = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'analytics', 'migrations', '20261204_department_attribution_seed.sql',
    )

    def _arabic_patterns_by_department(self):
        import re as _re
        with open(self.SEED_FILE, encoding='utf-8') as f:
            text = f.read()
        pattern = _re.compile(r"\(1,\s*(\d+),\s*'([؀-ۿ][^']*)'\)")
        return [(int(dept_id), s) for dept_id, s in pattern.findall(text)]

    def test_seed_file_contains_exactly_five_arabic_patterns(self):
        found = self._arabic_patterns_by_department()
        self.assertEqual(len(found), 5)

    def test_every_arabic_pattern_starts_with_qaf_u0642(self):
        # Every pattern starts with the word "qism" (قسم, "department") --
        # its first letter is qaf, U+0642. A reversed string would start
        # with a DIFFERENT letter (the logical LAST character of the
        # intended phrase) instead.
        found = self._arabic_patterns_by_department()
        for dept_id, pattern in found:
            self.assertEqual(
                ord(pattern[0]), 0x0642,
                msg=f'DepartmentID={dept_id} pattern={pattern!r} first char U+{ord(pattern[0]):04X}, expected U+0642',
            )

    def test_department_3_arabic_pattern_specifically_starts_with_qaf(self):
        found = dict((dept_id, pattern) for dept_id, pattern in self._arabic_patterns_by_department()
                     if dept_id == DEPT_CS)
        self.assertEqual(len(found), 1)
        pattern = next(iter(found.values()))
        self.assertEqual(ord(pattern[0]), 0x0642)

    def test_seed_file_patterns_match_matcher_against_this_modules_own_aliases(self):
        # Cross-check: every Arabic pattern actually read from the seed
        # file resolves to its claimed department via match_departments()
        # -- catches a mismatch between the seed file and this test
        # module's own ALIASES fixture.
        found = self._arabic_patterns_by_department()
        for dept_id, pattern in found:
            matches = m.match_departments(pattern, ALIASES)
            matched_ids = {d for d, _p in matches}
            self.assertIn(dept_id, matched_ids, msg=f'{pattern!r} did not match DepartmentID={dept_id}')


class ArabicAliasV2CodepointOrderTests(unittest.TestCase):
    """Same discipline as ArabicAliasCodepointOrderTests, pointed at the
    Slice 3 v2 seed file -- re-verifies, directly against the REAL file
    on disk, that its one new Arabic pattern is stored in logical
    (non-reversed) reading order."""

    SEED_FILE = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'analytics', 'migrations', '20261204b_department_aliases_v2.sql',
    )

    def _arabic_patterns_by_department(self):
        import re as _re
        with open(self.SEED_FILE, encoding='utf-8') as f:
            text = f.read()
        pattern = _re.compile(r"\(1,\s*(\d+),\s*'([؀-ۿ][^']*)'\)")
        return [(int(dept_id), s) for dept_id, s in pattern.findall(text)]

    def test_seed_file_contains_exactly_one_arabic_pattern(self):
        found = self._arabic_patterns_by_department()
        self.assertEqual(len(found), 1)

    def test_arabic_pattern_starts_with_qaf_u0642_and_targets_dept_networks(self):
        found = self._arabic_patterns_by_department()
        dept_id, pattern = found[0]
        self.assertEqual(dept_id, DEPT_NETWORKS)
        self.assertEqual(
            ord(pattern[0]), 0x0642,
            msg=f'pattern={pattern!r} first char U+{ord(pattern[0]):04X}, expected U+0642',
        )

    def test_seed_file_pattern_matches_matcher_against_this_modules_own_aliases(self):
        found = self._arabic_patterns_by_department()
        dept_id, pattern = found[0]
        matches = m.match_departments(pattern, ALIASES)
        matched_ids = {d for d, _p in matches}
        self.assertIn(dept_id, matched_ids, msg=f'{pattern!r} did not match DepartmentID={dept_id}')


class Slice3InformationSystemsAliasTests(unittest.TestCase):
    """New DEPT_NETWORKS ("Information Systems") alias family -- real
    affiliation strings from the task."""

    def _resolve(self, text):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(text, ALIASES)
        return dept_id, basis

    def test_department_of_information_systems(self):
        dept_id, basis = self._resolve(
            'Department of Information Systems, Faculty of Computing and Information, '
            'Albaha University, Saudi Arabia')
        self.assertEqual((dept_id, basis), (DEPT_NETWORKS, 'affiliation'))

    def test_dept_dot_of_with_no_space_normalizes_before_matching(self):
        # "Dept.of" (no space) must still resolve -- proves the Slice 3
        # missing-space-after-abbreviation fix runs before alias matching.
        dept_id, basis = self._resolve(
            'Dept.of Computer Information System, Al-Baha University')
        self.assertEqual((dept_id, basis), (DEPT_NETWORKS, 'affiliation'))


class Slice3FacultyNameMaskingTests(unittest.TestCase):
    """The college/faculty names masked out of normalize-then-match, per
    the department's own confirmation that these are OLD COLLEGE names,
    never departments."""

    def _unresolved(self, text):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(text, ALIASES)
        self.assertEqual(basis, 'unresolved')
        self.assertIsNone(dept_id)
        self.assertEqual(all_matched, [])

    def test_department_of_computer_engineering_and_science_is_the_old_college_name(self):
        # Even with a "Department of" prefix, "Computer Engineering and
        # Science" is the OLD COLLEGE name, not a department -- must
        # never resolve to DEPT_CS or DEPT_SE.
        self._unresolved('Department of Computer Engineering and Science, Albaha University')

    def test_college_of_computer_sciences_and_information_technology_alone(self):
        self._unresolved('College of Computer Sciences and Information Technology, Al-Baha University')

    def test_department_marker_survives_when_the_masked_span_is_separate(self):
        # The critical "keep" case: a REAL department marker earlier in
        # the same affiliation string must still resolve correctly even
        # though a later, separate college-name span gets masked out.
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            'Department of Computer Science, College of Computer Science and '
            'Information Technology, Albaha University',
            ALIASES,
        )
        self.assertEqual((dept_id, basis, all_matched), (DEPT_CS, 'affiliation', [DEPT_CS]))


class NegativeGuardManagementInformationSystemsTests(unittest.TestCase):
    """Management Information Systems / MIS must NEVER match DEPT_NETWORKS
    -- it is a different field, and none of the new Information-Systems
    aliases are bare (every one carries an explicit department marker),
    so "Management Information Systems" never contains any of them as a
    whole-word-bounded substring."""

    def test_bare_management_information_systems_is_unresolved(self):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            'Management Information Systems, Al-Baha University, Saudi Arabia', ALIASES)
        self.assertEqual((dept_id, basis, all_matched), (None, 'unresolved', []))

    def test_mis_abbreviation_is_unresolved(self):
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            'MIS, Al-Baha University, Saudi Arabia', ALIASES)
        self.assertEqual((dept_id, basis, all_matched), (None, 'unresolved', []))

    def test_department_of_management_information_systems_is_unresolved(self):
        # The trap: this phrase DOES carry a "Department of" marker, but
        # "management" sits between "of" and "information systems", so no
        # alias's exact marked phrase ever occurs as a substring here.
        dept_id, basis, all_matched = m.resolve_department_for_authorship(
            'Department of Management Information Systems, Al-Baha University, Saudi Arabia',
            ALIASES,
        )
        self.assertEqual((dept_id, basis, all_matched), (None, 'unresolved', []))


def _authorship(name, orcid=None, openalex_id=None, raw_affiliation_strings=None):
    return {
        'author': {'display_name': name, 'orcid': orcid, 'id': openalex_id},
        'raw_affiliation_strings': raw_affiliation_strings or [],
    }


class FindOurAuthorshipTests(unittest.TestCase):
    def test_no_authorships_returns_none(self):
        self.assertIsNone(m.find_our_authorship([], orcid='0000-0001-2345-6789'))
        self.assertIsNone(m.find_our_authorship(None, orcid='0000-0001-2345-6789'))

    def test_orcid_match_wins(self):
        authorships = [
            _authorship('A. Alghamdi', orcid='0000-0001-2345-6789'),
            _authorship('Someone Else', orcid='0000-0009-9999-9999'),
        ]
        result = m.find_our_authorship(authorships, orcid='0000-0001-2345-6789')
        self.assertEqual(result['author']['display_name'], 'A. Alghamdi')
        self.assertEqual(result['basis'], 'orcid')

    def test_orcid_match_ignores_url_prefix_and_case(self):
        authorships = [_authorship('A. Alghamdi', orcid='https://orcid.org/0000-0001-2345-6789')]
        result = m.find_our_authorship(authorships, orcid='0000-0001-2345-6789')
        self.assertIsNotNone(result)

    def test_openalex_author_id_match(self):
        authorships = [
            _authorship('A. Alghamdi', openalex_id='https://openalex.org/A1234567'),
            _authorship('Someone Else', openalex_id='https://openalex.org/A9999999'),
        ]
        result = m.find_our_authorship(authorships, openalex_author_id='A1234567')
        self.assertEqual(result['author']['display_name'], 'A. Alghamdi')
        self.assertEqual(result['basis'], 'openalex_id')

    def test_name_fallback_accepted_when_unique_and_albaha(self):
        authorships = [
            _authorship('M. Alzahrani', raw_affiliation_strings=[
                'Department of Computer Science, Al-Baha University, Saudi Arabia']),
            _authorship('Someone Else', raw_affiliation_strings=['MIT, USA']),
        ]
        result = m.find_our_authorship(authorships, candidate_names=['M. Alzahrani'])
        self.assertIsNotNone(result)
        self.assertEqual(result['basis'], 'name')

    def test_name_fallback_rejected_when_affiliation_is_not_albaha(self):
        # Approved amendment: a unique name match whose own affiliation is
        # NOT Al-Baha's must be rejected -- a same-named author at a
        # different institution must never be attributed to us.
        authorships = [
            _authorship('M. Alzahrani', raw_affiliation_strings=[
                'Department of Computer Science, King Saud University, Saudi Arabia']),
        ]
        result = m.find_our_authorship(authorships, candidate_names=['M. Alzahrani'])
        self.assertIsNone(result)

    def test_name_fallback_rejected_when_two_same_surname_authors(self):
        # Approved amendment: Alghamdi/Alzahrani are common surnames --
        # TWO authorships matching the same candidate name must be
        # treated as ambiguous, never a guess.
        authorships = [
            _authorship('S. Alghamdi', raw_affiliation_strings=[
                'Department of Computer Science, Al-Baha University, Saudi Arabia']),
            _authorship('S. Alghamdi', raw_affiliation_strings=[
                'Department of Physics, King Abdulaziz University, Saudi Arabia']),
        ]
        result = m.find_our_authorship(authorships, candidate_names=['S. Alghamdi'])
        self.assertIsNone(result)

    def test_name_fallback_not_attempted_when_no_candidate_names_given(self):
        authorships = [_authorship('M. Alzahrani', raw_affiliation_strings=[
            'Department of Computer Science, Al-Baha University, Saudi Arabia'])]
        result = m.find_our_authorship(authorships)  # no orcid/openalex_id/candidate_names at all
        self.assertIsNone(result)

    def test_orcid_takes_priority_over_a_name_match_that_would_otherwise_be_ambiguous(self):
        authorships = [
            _authorship('S. Alghamdi', orcid='0000-0001-2345-6789', raw_affiliation_strings=[
                'Department of Computer Science, Al-Baha University, Saudi Arabia']),
            _authorship('S. Alghamdi', raw_affiliation_strings=[
                'Department of Physics, King Abdulaziz University, Saudi Arabia']),
        ]
        result = m.find_our_authorship(authorships, orcid='0000-0001-2345-6789',
                                        candidate_names=['S. Alghamdi'])
        self.assertEqual(result['basis'], 'orcid')


if __name__ == '__main__':
    unittest.main(verbosity=2)
