"""Which unit of the university an abbreviated Web of Science address names.

    unit_of('Al Baha Univ, Fac Med, Dept Surg, Al Baha')           -> 'other'
    unit_of('Al Baha Univ, Fac Sci & Arts, Dept Comp Sci, Qilwah') -> 'ours'
    unit_of('Al Baha Univ, Fac Sci & Arts Baljurashi, Al Baha')    -> 'unclear'
    unit_of('Al Baha Univ, Al Baha')                               -> 'unclear'

Only the Web of Science import page uses it, and only for a member who is found by the
name alone. author_evidence.py judges the full addresses of OpenAlex and Crossref; it
cannot read these abbreviations.

'other' takes a person off the page, so it needs every unit word to be known: a word
that is not listed here, a typo too, makes the address 'unclear', and a person decides.
A "Sci & Arts" college without a department is 'unclear' too: these campus colleges can
have a computing department.
"""
from __future__ import annotations

import re
from functools import lru_cache

OURS, OTHER, UNCLEAR = 'ours', 'other', 'unclear'

# Any trace of computing, also inside a longer word or under another college. Too much
# is safe here: the author only stays in review. "AI" can be a misread "Al" before Baha.
_COMPUTING_RE = re.compile(
    r'comp|info|cyber|soft|digital|intelligen|robot|multimedia|secur|csit|\bdata|\bnetwork|\bnet\b'
    r'|\b(?:cs|it|mis|cis)\b|\bai\b(?![\s-]*ba)')

_UNIT_WORDS = frozenset('''
    fac faculty coll college collage sch school dept dep depart department div division unit ctr cent center centre
    sect section inst institute hosp hospital clin clinic program
'''.split())

# What another college or department is about.
_FIELDS = frozenset('''
    sci science sciences arts art humanities humanit literature language languages english linguist linguistics foreign
    islamic sharia law history geog
    med medical medicine surg surgery surgical nursing midwifery pharm pharmacy pharmacist pharmaceut pharmaceutical
    pharmacol pharmacology pharmacognosy dent dentistry dental oral maxillofacial prosthodont orthodont orthodontics
    endodont periodont restorat optometry ophthalmol otolaryngol otorhinolaryngol ent dermatol pediat paediat pediatric
    neonatol obstet gynecol gynaecol urol nephrol neurol cardiol oncol hematol haematol hepatol gastroenterol
    endocrinol orthoped geriatr radiol radiat anesthesia emergency psychiat psychol pathol anat anatomy embryol histol
    physiol toxicol immunol epidemiol parasitol therapeut forens hlth health nutr hosp hospital
    biol biology bio mol biomed biochem biotechnol microbiol genet zool bot plant agr
    chem chemistry phys physics math mathematics stat statistics
    engn eng engineering elect electrical mech mechanical civil architecture architectural
    business adm management mkt marketing accounting finance financial econ economics
    educ education kindergarten
'''.split())

_SCIENCE, _ARTS = frozenset(('sci', 'science', 'sciences')), frozenset(('art', 'arts'))

# Words that go with a field but name none.
_WITH_FIELD = frozenset('''
    of and the for in basic appl applied gen general internal clin clinical publ public community family prevent preventive
    lab res human child maternal mental special head neck home plast reconstruct hand herbs herbal intern rcp
    adult arab behav care diagnost forest intervent leadership life power cpr
'''.split())

# Towns, campuses and names around a unit.
_PLACES = frozenset('''
    al el baha albaha bahah albahah univ university city branch campus main girls boys female male saudi arabia king
    fahad fahd aqiq alaqiq aqeeq baljurashi baljurshi baljarashi baljorashi buljurashi buljurshi balijurashi mandaq
    almandaq mandak almandag mikhwah almikhwah makhwah almakhwah mukhwah almukhwah almikwah mikwah mukwah elmikwha
    almikhwa almakhwa makhwa mukhwa qilwah qelwah qolwa
'''.split())


@lru_cache(maxsize=20_000)
def unit_of(address):
    """'ours', 'other' or 'unclear' for one printed address."""
    text = address.lower()
    if _COMPUTING_RE.search(text):
        return OURS
    named = False
    for part in re.split(r'[,;]', text):
        words = set(re.findall(r'[^\W\d_]+', part))
        fields = words & _FIELDS
        if fields & _SCIENCE and fields & _ARTS:
            fields -= _SCIENCE | _ARTS          # only its department says more
        if words & _UNIT_WORDS:
            if words - _UNIT_WORDS - _FIELDS - _WITH_FIELD - _PLACES:
                return UNCLEAR          # an unknown unit
            named = named or bool(fields)       # "Appl Coll" alone could be ours: it teaches computing too
        elif fields and not words - _FIELDS - _WITH_FIELD:
            named = True                # "Internal Med", "Surg"
    return OTHER if named else UNCLEAR


def all_other(addresses):
    """True when there is an address and each one clearly names another unit."""
    return bool(addresses) and all(unit_of(a) == OTHER for a in addresses)
