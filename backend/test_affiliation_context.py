"""An address counts, a thank-you or funding sentence does not. Pure, no database.

    cd backend
    python test_affiliation_context.py
"""
import re
import unittest

from affiliation_context import ACKNOWLEDGEMENT, ADDRESS, classify, first_address

NAME = re.compile(r'Al[\s-]?Baha\s+(?:University|Univ\b)|University\s+of\s+Al[\s-]?Baha', re.I)


def spans(text):
    return [m.span() for m in NAME.finditer(text)]


THANKS = [
    # PaperID 4797 and 5613, as printed.
    '...we would also like to thank the Albaha University for providing a studentship for...',
    'Funding Statement This research is a part of PhD programme sponsored by the Al Baha University...',
    'The authors are grateful to the Deanship of Scientific Research, Al-Baha University, Saudi Arabia, for the support.',
    'This work was supported by the Deanship of Scientific Research at Al-Baha University under grant no. 1441/12.',
    'This project was funded by the Deanship of Scientific Research (DSR), Al-Baha University, Al-Baha, Saudi Arabia.',
    'Funding: Al-Baha University, Saudi Arabia.',
    'Acknowledgements: Al-Baha University and King Saud University.',
    'The first author holds a scholarship from Al-Baha University, Saudi Arabia.',
    'Al-Baha University funded this research.',
    'Al-Baha University is gratefully acknowledged.',
    'The support of Al-Baha University made this study possible.',
    'We thank Dr. S. Harbi and Prof. A. Omar of Al-Baha University for their comments.',
    'The authors wish to thank the\nDeanship of Scientific Research,\nAl-Baha University, for funding.',
    'Financial assistance was received. Studentship provided by Al Baha University.',
]

ADDRESSES = [
    'Faculty of Computing and Information, Al-Baha University, Al-Baha 65779, Saudi Arabia',
    'Deanship of Scientific Research, Al-Baha University, Al-Baha, Saudi Arabia',
    'Department of Technical Support, Al-Baha University, Saudi Arabia',
    'Student Support and Scholarships Unit, Al Baha University, Al Baha, KSA',
    'Center for Decision Support Systems, College of Computer Science and IT, Albaha University, Alaqiq, Saudi Arabia',
    'Dept. of Computer Science, Al-Baha Univ., P.O. Box 1988, Al-Baha, Saudi Arabia',
    'Sami Harbi is with the University of Al-Baha, Saudi Arabia (e-mail: s@example.com).',
    # Next to an acknowledgement, as text from a PDF puts it.
    'The authors thank King Saud University for the support. 1 Faculty of Computing, Al-Baha University, Saudi Arabia',
    'The authors thank King Saud University for the support 1Faculty of Computing, Al-Baha University, Saudi Arabia',
    'This work was supported by King Khalid University\nDepartment of Computer Science, Al-Baha University, Saudi Arabia',
    'supported by the Ministry of Education *Corresponding author: S. Harbi, Al-Baha University, Saudi Arabia',
    'Department of IT, Al-Baha University, Al-Baha, Saudi Arabia This work was supported by King Saud University.',
    'College of Science, Al-Baha University, Saudi Arabia. The authors thank the reviewers for their support.',
    'College of Science, Al-Baha University, Saudi Arabia\n\nFunding: this study was funded by the ministry.',
]


class ContextTests(unittest.TestCase):
    def check(self, texts, expected):
        for text in texts:
            for version in (text, re.sub(r'\bAl[\s-]?Baha\b', 'AlBaha', text)):
                with self.subTest(text=version):
                    self.assertEqual({classify(version, *s) for s in spans(version)}, {expected})

    def test_thanks_and_funding(self):
        self.check(THANKS, ACKNOWLEDGEMENT)

    def test_addresses_still_count(self):
        self.check(ADDRESSES, ADDRESS)

    def test_every_match_is_looked_at(self):
        both = f'{THANKS[0]} Author details. {ADDRESSES[0]}'
        found, thanked = first_address(both, spans(both))
        self.assertEqual((found, thanked), (spans(both)[1], 1))
        only = ' '.join(THANKS[:2])
        self.assertEqual(first_address(only, spans(only)), (None, 2))
        self.assertEqual(first_address('nothing', []), (None, 0))

    def test_a_far_away_thanks_is_ignored(self):
        text = 'We thank everyone ' + 'x ' * 200 + ADDRESSES[0]
        self.assertEqual(classify(text, *spans(text)[0]), ADDRESS)


if __name__ == '__main__':
    unittest.main()
