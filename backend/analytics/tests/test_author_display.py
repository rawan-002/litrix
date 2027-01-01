# The co-author list of the public paper page: each person once, members left
# out, two people never merged. Pure functions, no database, invented data.
#
#   cd backend
#   python analytics/tests/test_author_display.py
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from analytics.author_display import external_author_list  # noqa: E402


def names(internal, external):
    return [name for name, _ in external_author_list(internal, [(n, None) for n in external])]


class AuthorDisplayTests(unittest.TestCase):
    def check(self, cases):
        for internal, external, expected in cases:
            with self.subTest(internal=internal, external=external):
                self.assertEqual(names(internal, external), expected)

    # -- the cases of the task -------------------------------------------------
    def test_a_scholar_string_and_openalex_names(self):
        self.check([(['Waleed Ead'], ['WM Ead', 'BK Singh', 'Waleed Mahmoud Ead', 'Brajesh Kumar Singh'],
                     ['Brajesh Kumar Singh'])])

    def test_b_scopus_rows(self):
        self.assertEqual(external_author_list(
            ['RAHMAT BUDIARTO', 'Dr. Tami Abdulrahman Alghamdi'],
            [('Alghamdi, T.A.', 'A| B'), ('Stiawan, D.', 'A| B')]), [('Stiawan, D.', None)])

    def test_c_member_only(self):
        self.check([(['Moez Krichen'], ['M Krichen'], [])])

    def test_d_same_family_name(self):
        self.check([(['Ans Alghamdi'],
                     ['AD Alghamdi', 'Ans D. Alghamdi', 'M Alghamdi', 'Mostafa Alghamdi', 'Mohammed Alghamdi'],
                     ['M Alghamdi', 'Mostafa Alghamdi', 'Mohammed Alghamdi'])])

    # -- one person ------------------------------------------------------------
    def test_spellings_of_one_person(self):
        # (short, full): the full one is shown, whichever comes first.
        self.check([([], pair, [full]) for short, full in (
            ('Alghamdi, M.I.', 'Mohammed Ibrahim Alghamdi'),
            ('M Al-Ghamdi', 'Mohammed Al Ghamdi'),
            ('M Alghamdi', 'Mohammed El-Ghamdi'),
            ('J Muller', 'Jürgen Müller'),
            ('JP Dupont', 'Jean-Pierre Dupont'),
            ('SMR Islam', 'S. M. Riazul Islam'),
            ('A Garcia Lopez', 'Ana García-López'),
            ('K El Moutaouakil', 'Karim El Moutaouakil'),
            ('Berg, J.', 'Jan Berg'),
            ('J van der Berg', 'Jan van der Berg'),
            ('Stiawan D.', 'Deris Stiawan'),
            ('SINGH, B.K.', 'Brajesh Kumar Singh'),
        ) for pair in ([short, full], [full, short])])
        self.check([([], ['Abdulrahman Saleh', 'Abdul Rahman Saleh'], ['Abdulrahman Saleh'])])

    def test_fullest_spelling_at_the_first_place_with_its_affiliation(self):
        self.assertEqual(external_author_list([], [
            ('N Akhtar', None), ('Y Perwej', None), ('Nikhat Akhtar', 'Invented Institute'), ('Yusuf Perwej', None)]),
            [('Nikhat Akhtar', 'Invented Institute'), ('Yusuf Perwej', None)])

    def test_affiliation(self):
        self.assertEqual(external_author_list([], [
            ('Nora Blue', 'One University'), ('Nora K. Blue', None), ('Omar Red', 'A|B'), ('Ali Green', '')]),
            [('Nora K. Blue', 'One University'), ('Omar Red', None), ('Ali Green', None)])

    # -- two people ------------------------------------------------------------
    def test_two_people_stay_two(self):
        self.check([([], pair, pair) for pair in (
            ['M Alghamdi', 'A Alghamdi'],
            ['Mohammed Alghamdi', 'Mostafa Alghamdi'],
            ['MI Alghamdi', 'MS Alghamdi'],
            ['Mohammed Ali Alghamdi', 'Mohammed Hassan Alghamdi'],
            ['M Lam', 'M Allam'],
            ['Mohamed Ben Ali', 'Mohamed Ali'],
            ['MS Alghamdi', 'Ahmed Alghamdi'],
            ['ALI HASSAN', 'AHMED HASSAN'],
        )])

    def test_a_name_that_fits_two_people_is_merged_with_neither(self):
        self.check([
            ([], ['M Alghamdi', 'Mohammed Alghamdi', 'Mostafa Alghamdi'],
             ['M Alghamdi', 'Mohammed Alghamdi', 'Mostafa Alghamdi']),
            (['Mohammed Alghamdi', 'Mostafa Alghamdi'], ['M Alghamdi'], ['M Alghamdi']),
            (['Mohammed Alghamdi'], ['M Alghamdi', 'Mostafa Alghamdi'], ['M Alghamdi', 'Mostafa Alghamdi']),
            (['Mohammed Alghamdi'], ['MI Alghamdi', 'MS Alghamdi'], ['MI Alghamdi', 'MS Alghamdi']),
            # The full spelling of a member still goes.
            (['Mohammed Alghamdi'], ['Mohammed Al-Ghamdi', 'MI Alghamdi', 'MS Alghamdi'],
             ['MI Alghamdi', 'MS Alghamdi']),
        ])

    # -- members ---------------------------------------------------------------
    def test_member_with_several_spellings(self):
        self.check([
            ([('محمد الغامدي', 'Mohammed Alghamdi', None)], ['M Alghamdi', 'D Stiawan'], ['D Stiawan']),
            ([('Mohammed Alghamdi', '', 'M Alghamdi')], ['Mostafa Alghamdi'], ['Mostafa Alghamdi']),
            ([(None, '', None)], ['D Stiawan'], ['D Stiawan']),
        ])

    def test_odd_input(self):
        self.check([([], ['', None, ' ... ', ',', 'Stiawan', 'Stiawan', '王伟', 'Dr.', 'A B', 'X,'],
                     ['Stiawan', '王伟', 'Dr.', 'A B', 'X,'])])


if __name__ == '__main__':
    unittest.main()
