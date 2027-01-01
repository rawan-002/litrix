"""One clean author list for the public paper page. Display only.

The same person reaches a paper under several spellings: "Alghamdi, M.I."
(Scopus), "MI Alghamdi" (Google Scholar), "Mohammed I. Alghamdi" (OpenAlex).
external_author_list() shows each person once and leaves out the members that
are already listed. Nothing here may be used to link a paper to a researcher:
attribution goes by identifiers, never by names.

Two names are the same author when the family name is the same and the given
names do not contradict each other. A name that fits two different people is
merged with neither of them.
"""
import re
import unicodedata
from typing import NamedTuple

_TITLES = {'dr', 'prof', 'professor', 'mr', 'mrs', 'ms', 'eng', 'engr'}
_SUFFIXES = {'jr', 'sr', 'ii', 'iii'}
# Words that belong to the family name after them, never to the given names.
_PARTICLES = {'al', 'el', 'ben', 'ibn', 'abu', 'van', 'von', 'der', 'den', 'de', 'da', 'di', 'du', 'la'}
_LETTERS = str.maketrans({'ø': 'o', 'ł': 'l', 'ı': 'i', 'đ': 'd', 'æ': 'ae', 'œ': 'oe'})
_DOTTED = re.compile(r'(?:[^\W\d_]\.-?)+[^\W\d_]?')      # M. / M.I. / J.-P. / M.I


class _Name(NamedTuple):
    splits: tuple       # every possible (family name, given names), the likeliest first
    fullness: tuple     # letters in spelled-out given names, letters in all given names


def _fold(text):
    """Lower case letters only: no diacritics, hyphens, dots or spaces."""
    text = unicodedata.normalize('NFKD', text.casefold().translate(_LETTERS))
    return ''.join(c for c in text if c.isalnum())


def _family(words):
    """"Al-Ghamdi", "Al Ghamdi" and "Alghamdi" give one key. A short rest keeps
    its first letters, so that "Allam" is not "Lam" and "Ali" is not "I"."""
    key = _fold(''.join(words))
    return key[2:] if key[:2] in ('al', 'el') and len(key) >= 6 else key


def _is_initials(word, mixed_case):
    letters = _fold(word)
    return (len(letters) == 1 or bool(_DOTTED.fullmatch(word))
            or (mixed_case and word.isupper() and len(letters) <= 3))


def _given(words, mixed_case):
    """Given names as a tuple; initials become single letters ("MI" -> m, i)."""
    out = []
    for word in words:
        if _is_initials(word, mixed_case):
            out.extend(_fold(word))
        else:
            out.extend(filter(None, (_fold(part) for part in re.split(r'[-.\u2010-\u2015]', word))))
    while len(out) > 1 and out[-1] in ('al', 'el'):
        out.pop()
    return tuple(out)


def _words(text):
    """Words of a name without the title before it and the "Jr" after it."""
    words = [w for w in text.split() if _fold(w)]
    # "MS Alghamdi" are initials; "Ms. Alghamdi" and "Dr Alghamdi" are titles.
    while (len(words) > 1 and _fold(words[0]) in _TITLES
           and (words[0].endswith('.') or not words[0].isupper())):
        words = words[1:]
    while len(words) > 2 and _fold(words[-1]) in _SUFFIXES:
        words = words[:-1]
    return words


def _parse(name):
    mixed_case = any(c.islower() for c in name)
    before, comma, after = name.partition(',')
    family, given = before.split(), _words(after.replace(',', ' '))
    if comma and family and given:                                  # Family, G.I.
        splits = [(_family(family), _given(given, mixed_case))]
    else:
        words = _words(name.replace(',', ' '))
        lead = 0
        while lead < len(words) - 1 and _is_initials(words[lead], mixed_case):
            lead += 1
        if len(words) < 2:
            splits = [(_family(words), ())]
        elif lead and not any('.' in w for w in words[:lead]):       # GI Family
            splits = [(_family(words[lead:]), _given(words[:lead], mixed_case))]
        elif not lead and _DOTTED.fullmatch(words[-1]):              # Family G.I.
            splits = [(_family(words[:-1]), _given(words[-1:], mixed_case))]
        else:
            # Given Family: the family name may have more than one word.
            splits = [(_family(words[i:]), _given(words[:i], mixed_case))
                      for i in range(len(words) - 1, 0, -1)
                      if i == 1 or _fold(words[i - 1]) not in _PARTICLES]
    likely = splits[0][1]
    return _Name(tuple(splits), (sum(len(g) for g in likely if len(g) > 1), sum(map(len, likely))))


def _given_fit(a, b):
    if not a or not b:
        return False
    if all(x == y or (min(len(x), len(y)) == 1 and x[0] == y[0]) for x, y in zip(a, b)):
        return True
    # "Abdul Rahman" = "Abdulrahman", but the initials "MI" are not the name "Mi".
    return max(map(len, a)) > 1 and max(map(len, b)) > 1 and ''.join(a) == ''.join(b)


def _fit(a, b):
    return a.splits[0] == b.splits[0] or any(
        fam_a == fam_b and _given_fit(given_a, given_b)
        for fam_a, given_a in a.splits for fam_b, given_b in b.splits)


def _fits_member(name, spellings):
    """A member has several spellings. The short ones must not open the door to
    somebody that a longer one rules out: "M Alghamdi" on the paper of Mohammed
    Alghamdi does not make Mostafa Alghamdi the same person."""
    return any(_fit(name, s) and all(_fit(name, other) for other in spellings if _fit(s, other))
               for s in spellings)


def external_author_list(internal, external):
    """The co-authors to show next to the members of a paper.

    internal: one entry per member, a name or a list of spellings of the name.
    external: (name, affiliation) pairs from all sources, in the order found.
    Returns [(name, affiliation)]: each person once, at the place of the first
    spelling, under the fullest spelling.
    """
    members = []
    for entry in internal:
        spellings = [entry] if isinstance(entry, str) else entry
        members.append([_parse(s) for s in spellings if s and _fold(s)])
    written = {s.splits[0] for spellings in members for s in spellings}

    people = {}         # one entry per spelling: [parsed, [(name, affiliation), ...]]
    for name, affiliation in external:
        name = ' '.join(str(name or '').split())
        if not _fold(name):
            continue
        # "A| B| C" is the list of the whole paper, not the place of this author.
        affiliation = None if not affiliation or '|' in affiliation else affiliation
        parsed = _parse(name)
        if parsed.splits[0] not in written:
            people.setdefault(parsed.splits[0], [parsed, []])[1].append((parsed.fullness, name, affiliation))
    people = list(people.values())

    count = len(people)
    fits = [[i != j and _fit(a[0], b[0]) for j, b in enumerate(people)] for i, a in enumerate(people)]
    member_fits = [[_fits_member(p[0], m) for m in members] for p in people]

    def one_person(others):
        return all(fits[i][j] for i in others for j in others if i != j)

    # A member that two different people fit is merged with neither of them.
    clear_member = [one_person([i for i in range(count) if member_fits[i][m]]) for m in range(len(members))]

    def is_clear(i):
        near = [j for j in range(count) if fits[i][j]]
        mine = [m for m in range(len(members)) if member_fits[i][m]]
        return len(mine) <= 1 and one_person(near) and all(member_fits[j][m] for m in mine for j in near)

    clear = [is_clear(i) for i in range(count)]
    out, used = [], set()
    for i, (_, spellings) in enumerate(people):
        if i in used:
            continue
        group = [i]
        if clear[i]:
            if any(ok and clear_member[m] for m, ok in enumerate(member_fits[i])):
                continue
            group += [j for j in range(count) if fits[i][j] and clear[j]]
        used.update(group)
        found = [s for j in group for s in people[j][1]]
        _, name, affiliation = max(found, key=lambda s: s[0])
        out.append((name, affiliation or next((s[2] for s in found if s[2]), None)))
    return out
