"""
Department Attribution -- Slice 1: pure-function matcher.

Two independent concerns, both pure (no DB, no Django, no network):

1. find_our_authorship() -- given a paper's OpenAlex authorships[] array,
   picks the ONE entry that is a specific Litrix researcher, by priority
   ORCID -> OpenAlex Author ID -> a deliberately STRICT name fallback.
2. resolve_department_for_authorship() -- given that one authorship's raw
   affiliation text, decides which Litrix department(s) it names (Rule 1
   of the department-attribution design: see
   backend/analytics/migrations/20261204_department_attribution.sql's
   header comment for the full rule set). Rule 2
   (predecessor-by-year / current-department) is NOT implemented here --
   it needs Works_In/Department DB reads the caller owns; this module
   stays pure.

Deliberately does NOT import affiliation_verifier.py at module level --
that module's own DB-config loader runs at IMPORT time and can raise
SystemExit in some environments (the same reason scrapers/manual.py
imports it lazily, Phase 3.6 Slice 3). detect_albaha_in_text() is instead
imported lazily, inside the one function that needs it, with the same
ImportError/SystemExit guard -- and fails CLOSED (treats text as NOT
Al-Baha's) if that import ever fails, since this module must never
wrongly attribute a department from text it could not even confirm was
Al-Baha's.
"""
import re
import unicodedata

# Intentionally duplicated from affiliation_verifier.py's own
# _DASH_TO_HYPHEN/_SPACE_TO_ASCII_SPACE (never imported -- see module
# docstring). These are tiny, generic Unicode-normalization tables, not
# Al-Baha-specific logic, so duplication here carries negligible drift
# risk compared to the import-side-effect it avoids.
_DASH_TO_HYPHEN = str.maketrans({
    ord(c): '-' for c in '‐‑‒–—―−'
})
_SPACE_TO_ASCII_SPACE = str.maketrans({
    ord(c): ' ' for c in
    '              　'
})

# Arabic Unicode block ranges -- tashkeel/diacritic stripping is scoped to
# runs of these characters only, never a blanket combining-mark strip
# (which would also eat non-Arabic marks elsewhere in the string). Same
# scoping discipline as
# backend/tools/phase_5an4_2_unicode_title_normalization.py's
# _is_arabic_block().
_ARABIC_BLOCK_RANGES = (
    (0x0600, 0x06FF), (0x0750, 0x077F), (0x0870, 0x08FF),
    (0xFB50, 0xFDFF), (0xFE70, 0xFEFF),
)
_ARABIC_DIACRITICS = re.compile('[ً-ْٰـ]')

# Abbreviation expansion, applied BEFORE punctuation stripping -- same
# ordering convention as classify.py's normalize_journal_name()
# ABBREV_MAP (expand abbreviations first, strip punctuation after).
_ABBREV_PATTERNS = (
    # Slice 3: missing space after the abbreviation's period -- "Dept.of X"
    # (no space before "of") -- must become "dept. of x" BEFORE the dept ->
    # department expansion below runs, or the two words run together
    # ("departmentof x"). Only fires when a space isn't already there
    # (lookahead), so "Dept. of X" is left alone at this step.
    (re.compile(r'\bdept\.(?=\S)', re.IGNORECASE), 'dept. '),
    # \b after "dept", THEN an optional period -- not \.?\b -- because a
    # trailing \b immediately after an optional "." only matches when the
    # "." is actually consumed AND followed by a word character, which is
    # never true before a space ("Dept. of X"): the regex engine then
    # backtracks to matching zero periods, leaving the literal "."
    # behind in the output ("department. of x"). Confirmed by a failing
    # test before this fix.
    (re.compile(r'\bdept\b\.?', re.IGNORECASE), 'department'),
)

# Slice 3: faculty/college names that must NEVER be mistaken for a
# department marker, even when "Department of"/"Dept. of" immediately
# precedes one of them (confirmed by the department: these are OLD
# COLLEGE names, not departments -- e.g. "Computer Engineering and
# Science" was the college's own former name). Masked out of the
# normalized segment, inside match_departments(), BEFORE any alias
# substring search runs -- so a department marker left with nothing
# after it (because the only thing that followed it was a masked college
# name) finds no alias, by construction, rather than by hoping no future
# alias ever happens to collide with a college name's substring.
# Patterns are written already matching normalize_affiliation_text()'s
# own output (lowercase, NFKC, dash/space-folded, "dept" already
# expanded to "department").
_FACULTY_NAME_MASK_PATTERNS = (
    # College/Faculty of Computer Science(s) and/& Information Technology
    # (+ the "& IT" short form) -- the OLD COLLEGE name.
    r'(?:college|faculty) of computer science(?:s)? (?:and|&) information technology',
    r'(?:college|faculty) of computer science(?:s)? (?:and|&) it\b',
    # "Computer Engineering and Science" -- also the OLD COLLEGE name --
    # with ANY prefix, including a department marker that would
    # otherwise survive ("Department of Computer Engineering and
    # Science"), or no prefix at all.
    r'(?:(?:college|faculty|department) of )?computer engineering and science',
    # Faculty of Computing and Information / College of Computing.
    r'faculty of computing and information',
    r'college of computing',
)
_FACULTY_NAME_MASK_RE = re.compile('|'.join(_FACULTY_NAME_MASK_PATTERNS))


def _mask_faculty_names(normalized_segment):
    """Replace every known college/faculty-name span with a single
    space. See the _FACULTY_NAME_MASK_PATTERNS comment above."""
    return _FACULTY_NAME_MASK_RE.sub(' ', normalized_segment)


def _strip_arabic_diacritics(text: str) -> str:
    return _ARABIC_DIACRITICS.sub('', text)


def normalize_affiliation_text(text):
    """Pure normalization for department-alias matching. NFKC (never
    NFKD -- NFKD decomposes Arabic alef variants into a bare letter plus
    a combining hamza/madda mark, and diacritic-stripping would then
    wrongly unify distinct letters; NFKC has no such issue), Unicode
    dash/space folding, Arabic-scoped diacritic stripping, lowercasing
    (Latin only -- Arabic has no case), "Dept." -> "Department"
    expansion, whitespace collapse. Never raises; None/empty-safe."""
    if not text:
        return ''
    t = text.translate(_DASH_TO_HYPHEN).translate(_SPACE_TO_ASCII_SPACE)
    t = unicodedata.normalize('NFKC', t)
    t = _strip_arabic_diacritics(t)
    t = t.lower()
    for pat, repl in _ABBREV_PATTERNS:
        t = pat.sub(repl, t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def _is_albaha_segment(text):
    """Lazy, guarded import of affiliation_verifier.detect_albaha_in_text()
    -- see module docstring. Fails CLOSED (False) on any import problem,
    including SystemExit from that module's own DB-config loader."""
    if not text:
        return False
    try:
        from affiliation_verifier import detect_albaha_in_text
    except (ImportError, SystemExit):
        return False
    try:
        return bool(detect_albaha_in_text(text))
    except Exception:
        return False


def split_into_albaha_segments(raw_affiliation_strings):
    """One authorship's affiliation text -- a single string (OpenAlex's
    usual shape, comma-separated hierarchical: "Department of X, Faculty
    of Y, Al-Baha University, City, Country") or a list of strings (the
    SAME authorship with two separate raw_affiliation_strings entries,
    e.g. a joint appointment) -- filtered down to only the segment(s)
    that pass detect_albaha_in_text(). A non-Al-Baha affiliation listed
    alongside an Al-Baha one is simply dropped here, never matched
    against. A SINGLE string naming two departments (comma-separated
    within one Al-Baha-passing string) stays as ONE segment --
    match_departments() finds both aliases within it; two SEPARATE
    raw_affiliation_strings entries are split into two segments here,
    each independently Al-Baha-checked."""
    if not raw_affiliation_strings:
        return []
    entries = (raw_affiliation_strings if isinstance(raw_affiliation_strings, list)
               else [raw_affiliation_strings])
    return [e for e in entries if e and _is_albaha_segment(e)]


def match_departments(albaha_segment, aliases):
    """aliases: iterable of (DepartmentID, Pattern) for the tenant, as
    read from DepartmentAlias. Returns every DISTINCT (DepartmentID,
    matched Pattern) whose normalized Pattern occurs as a whole-word-
    bounded substring of the normalized segment, in alias-list order.

    Every seed alias is already a full marker phrase ("Department of
    Computer Science", "Computer Science Department", "قسم علوم
    الحاسب") -- a bare department name with no "Department of"/"Dept."/
    "... Department"/"قسم ..." marker is never seeded as a Pattern in the
    first place (see the seed migration), which is what keeps e.g.
    "Faculty of Computer Science and Information Technology" from ever
    matching "Department of Computer Science": the literal marked phrase
    does not occur as a substring of the unmarked faculty name. See
    test_matcher.py's FacultyOnlyNeverMatchesTests for explicit
    coverage."""
    normalized_segment = normalize_affiliation_text(albaha_segment)
    normalized_segment = _mask_faculty_names(normalized_segment)
    matches = []
    seen = set()
    for department_id, pattern in aliases:
        normalized_pattern = normalize_affiliation_text(pattern)
        if not normalized_pattern:
            continue
        if re.search(r'\b' + re.escape(normalized_pattern) + r'\b', normalized_segment):
            if department_id not in seen:
                matches.append((department_id, pattern))
                seen.add(department_id)
    return matches


def resolve_department_for_authorship(raw_affiliation_strings, aliases, current_department_id=None):
    """Rule 1 entry point. Returns
    (attributed_department_id, basis, all_matched_department_ids).
    basis is 'affiliation' when >=1 department matched, else
    'unresolved' -- the CALLER applies Rule 2a/2b when basis=='unresolved'
    (this function never looks at PubYear/EstablishedYear/Works_In).

    Multi-department-match tie-break (approved 2026-12-04, no junction
    table): if the author's CURRENT department is among the matched
    departments, prefer it; otherwise the first match in alias-list
    order wins. all_matched_department_ids is always returned (even when
    its length is <= 1) so the caller (the dry-run report) can force
    EVERY multi-match case into the manual-review sample, regardless of
    random sampling."""
    segments = split_into_albaha_segments(raw_affiliation_strings)
    all_matched = []
    for segment in segments:
        for department_id, _pattern in match_departments(segment, aliases):
            if department_id not in all_matched:
                all_matched.append(department_id)

    if not all_matched:
        return None, 'unresolved', []
    if len(all_matched) == 1:
        return all_matched[0], 'affiliation', all_matched
    if current_department_id in all_matched:
        return current_department_id, 'affiliation', all_matched
    return all_matched[0], 'affiliation', all_matched


# ---------------------------------------------------------------------------
# Authorship selection -- "which OpenAlex authorships[] entry is OUR
# researcher", by ORCID -> OpenAlex Author ID -> a strict name fallback.
# ---------------------------------------------------------------------------

def _normalize_orcid(orcid):
    if not orcid:
        return ''
    o = orcid.strip()
    for prefix in ('https://orcid.org/', 'http://orcid.org/', 'orcid.org/'):
        if o.lower().startswith(prefix):
            o = o[len(prefix):]
            break
    return o.strip().upper()


def _normalize_openalex_author_id(author_id):
    if not author_id:
        return ''
    a = author_id.strip().rstrip('/').rsplit('/', 1)[-1].upper()
    if not a.startswith('A'):
        a = 'A' + a
    return a


def _normalize_name(name):
    if not name:
        return ''
    n = unicodedata.normalize('NFKC', name).lower()
    n = re.sub(r'[.‐-―]', ' ', n)
    n = re.sub(r'\s+', ' ', n).strip()
    return n


def find_our_authorship(authorships, orcid=None, openalex_author_id=None, candidate_names=None):
    """authorships: OpenAlex work['authorships'] list -- each item shaped
    like {'author': {'id':..., 'orcid':..., 'display_name':...},
    'raw_affiliation_strings': [...], ...}.

    Priority: ORCID match, then OpenAlex Author ID match, then a
    DELIBERATELY STRICT name fallback -- common Al-Baha surnames
    (Alghamdi, Alzahrani, ...) make a non-unique name match genuinely
    ambiguous, so the name fallback is accepted ONLY when BOTH:
      (a) exactly ONE authorship's normalized display_name matches a
          candidate name (a tie between two same-surname co-authors is
          treated as NO match, never a guess), AND
      (b) that one authorship's own raw_affiliation_strings passes
          detect_albaha_in_text() -- a same-named author at a different
          institution must never be attributed to us.
    The ORCID printed on the paper (`raw_orcid`) comes before the one on
    the OpenAlex profile (`author.orcid`), and an author who printed a
    different ORCID than `orcid` is never matched by a profile identifier.

    Every accepted match is tagged basis='orcid'/'openalex_id'/'name' in
    the returned dict so a caller (e.g. the dry-run report) can list
    name-based matches separately for review, per instruction.

    Returns None when no authorships are given, no ID matched, and the
    name fallback's own conditions are not met (zero or ambiguous (>1)
    name matches, or the unique match's affiliation is not Al-Baha's) --
    the caller falls through to Rule 2 in that case; it is NOT an
    error."""
    if not authorships:
        return None

    target_orcid = _normalize_orcid(orcid)
    by_profile = authorships
    if target_orcid:
        for a in authorships:
            if _normalize_orcid(a.get('raw_orcid')) == target_orcid:
                return {**a, 'basis': 'orcid'}
        by_profile = [a for a in authorships if not _normalize_orcid(a.get('raw_orcid'))]
        for a in by_profile:
            if _normalize_orcid((a.get('author') or {}).get('orcid')) == target_orcid:
                return {**a, 'basis': 'orcid'}

    if openalex_author_id:
        target = _normalize_openalex_author_id(openalex_author_id)
        for a in by_profile:
            author_id = _normalize_openalex_author_id((a.get('author') or {}).get('id') or '')
            if author_id and author_id == target:
                return {**a, 'basis': 'openalex_id'}

    if candidate_names:
        normalized_candidates = {_normalize_name(n) for n in candidate_names if n}
        normalized_candidates.discard('')
        name_matches = [
            a for a in authorships
            if _normalize_name((a.get('author') or {}).get('display_name') or '') in normalized_candidates
        ]
        if len(name_matches) == 1:
            matched = name_matches[0]
            raw = matched.get('raw_affiliation_strings') or []
            combined = '; '.join(raw) if isinstance(raw, list) else str(raw)
            if _is_albaha_segment(combined):
                return {**matched, 'basis': 'name'}
        # len == 0 (no match), len > 1 (ambiguous -- same surname), or the
        # unique match's affiliation isn't Al-Baha's: no match, by design.

    return None
