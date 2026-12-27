"""Is a university name in running text an author's address, or part of a thank-you
or funding sentence?

College rule: a paper counts only when Al-Baha is printed as an author's address.
Pure: no database, no network. The caller finds the name; this module only reads the
words around it. When nothing says "thanks" or "funding", the match is an address, as
before. A word like "support" near an address is not enough: the name has to be what
is thanked or what pays.
"""
import re

ADDRESS, ACKNOWLEDGEMENT = 'address', 'acknowledgement'
REACH = 300     # characters looked at on each side

_ABBREVIATIONS = r'(?<!\bUniv)(?<!\bDept)(?<!\bFac)(?<!\bDr)(?<!\bProf)(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bNo)(?<!\bSt)' \
                 r'(?<!\bSci)(?<!\bRes)(?<!\bEng)(?<!\bTechnol)(?<!\bComput)(?<!\b[A-Z])'
_UNIT = r'(?:Department|Dept|Faculty|College|School|Institute|Deanship|Cent(?:er|re)|Laborator(?:y|ies)|University)\b'
# Where one statement ends and another begins. Text taken from a PDF can put an
# address right behind an acknowledgement, without a full stop.
_BREAK = re.compile(
    _ABBREVIATIONS + r'[.!?]["\')\]’”]*\s+(?=[^a-z\s])'
    r'|\n\s*\n'
    r'|(?<!\bthe)(?<!\bof)(?<!\bby)(?<!\bto)(?<!\band)(?<!\bat)(?<!\bfrom)(?<!,)[ \t]*\n\s*(?=' + _UNIT + r')'
    r'|[\d*†‡§¹²³⁴-⁹]\s*(?=' + _UNIT + r')'
    r'|(?<=[\s,;.])[a-h](?=(?:Department|Faculty|College|School)\b)'
    r'|\b(?:[Cc]orresponding\s+[Aa]uthor|CORRESPONDING AUTHOR|[Cc]orrespondence|Author\s+(?:details|affiliations?|information))\b'
    r'|\bAffiliations?\b|\bE-?mail\b|\S+@\S+')

# Said before the name: "... thank the", "sponsored by the", "Funding:".
_BEFORE = re.compile(
    r'\bthank(?:s|ful|fully)?\b|\bgrateful(?:ly)?\b|\bgratitude\b|\bindebted\b|\backnowledg\w*|\bappreciat\w+'
    r'|\b(?:support(?:ed)?|fund(?:ed|ing)?|sponsor(?:ed|ship)?|financed|scholarships?|studentships?|fellowships?|grants?|grant(?:ed)?'
    r'|stipend|awarded|assistance)\s+(?:\w+\s+){0,4}?(?:by|from|of|through|via|under)\b'
    r'|\b(?:funding|funders?|sponsors?|financial\s+(?:support|disclosure))(?:\s+(?:statement|information|sources?|details))?\s*:',
    re.I)
# Said after it: "... for providing a studentship", "funded this work".
_HELP = r'(?:support(?:ing)?|fund(?:s|ing)?|sponsor(?:ship|ing)|scholarships?|studentships?|fellowships?|grants?|assistance)\b'
_AFTER = re.compile(
    r'\bfor\s+(?:\w+\s+){0,5}?' + _HELP + r'|\bfor\s+providing\b'
    r'|\b(?:has\s+|have\s+|which\s+|who\s+)?(?:kindly\s+|generously\s+|partially\s+|financially\s+)?'
    r'(?:funded|sponsored|financed|supported)\s+(?:this|the|our|by|under|through|in\s+part)\b'
    r'|\bprovided\s+(?:\w+\s+){0,3}?' + _HELP +
    r'|\b(?:is|are)\s+(?:\w+\s+)?(?:acknowledged|thanked)\b'
    r'|\bunder\s+(?:the\s+)?(?:\w+\s+){0,2}?(?:grant|project)\s+(?:no|number|code|#|\d)|\bgrant\s+(?:no|number|code|#|\d)',
    re.I)
# A new sentence that lost its full stop: "..., Saudi Arabia This work was supported by".
_NEW_SUBJECT = re.compile(r'\b(?:This|These|We|Our|I|The\s+(?:authors?|work|study|research)|Funding|Acknowledge?ments?|Abstract'
                          r'|FUNDING|ACKNOWLEDGE?MENTS?|ABSTRACT)\b')


def classify(text, start, end):
    """ADDRESS or ACKNOWLEDGEMENT for the name at text[start:end]."""
    before = text[max(0, start - REACH):start]
    breaks = list(_BREAK.finditer(before))
    if breaks:
        before = before[breaks[-1].end():]
    if _BEFORE.search(before):
        return ACKNOWLEDGEMENT

    after = text[end:end + REACH]
    ends = [m.start() for m in (_BREAK.search(after), _NEW_SUBJECT.search(after)) if m]
    return ACKNOWLEDGEMENT if _AFTER.search(after[:min(ends, default=len(after))]) else ADDRESS


def first_address(text, spans):
    """(span of the first address or None, how many matches were acknowledgements)."""
    kinds = [(classify(text, *span), span) for span in spans]
    return next((span for kind, span in kinds if kind == ADDRESS), None), \
        sum(kind == ACKNOWLEDGEMENT for kind, _ in kinds)
