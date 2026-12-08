"""Shared researcher display-name resolution for the paper-submission
reviewer UI (paper_submission_views.py, paper_submission_service.py,
paper_submission_notifications.py).

Implements the exact same precedence as accounts.User.get_full_name():
ScholarDisplayName verbatim, else FirstName+LastName ONLY when that is a
genuine ASCII/Latin name (those columns sometimes hold an Arabic short
form instead) -- but as a plain function over already-fetched column
values, not an ORM method, since every caller here deliberately stays on
a raw cursor throughout (see e.g. paper_submission_service.py's own
module docstring).

Deliberately never falls back to FullName_Ar or the user's email the way
get_full_name() does -- a reviewer-facing researcher name must stay in
script the reviewer can read, and must never expose an email. The
fallback for "no usable name" is each caller's own choice, not this
module's.
"""

# Every call site's SELECT must include these three columns, in any
# order, and pass them to resolve_display_name() by keyword.
DISPLAY_NAME_COLUMNS = ("ScholarDisplayName", "FirstName", "LastName")


def resolve_display_name(scholar_display_name, first_name, last_name):
    """Returns the researcher's display name, or None when neither
    ScholarDisplayName nor a genuine ASCII FirstName+LastName is
    available -- the caller decides what to show instead (never this
    function: see module docstring)."""
    if scholar_display_name:
        return scholar_display_name
    en = f"{first_name or ''} {last_name or ''}".strip()
    if en and en.isascii() and any(c.isalpha() for c in en):
        return en
    return None


def resolve_display_name_or_placeholder(scholar_display_name, first_name, last_name, user_id):
    """resolve_display_name(), falling back to "Researcher #<UserID>" --
    the reviewer-UI placeholder this feature uses in place of the email
    or an Arabic name when nothing English exists."""
    return resolve_display_name(scholar_display_name, first_name, last_name) or f"Researcher #{user_id}"


# ASCII unit/record separators -- never appear in a real name -- used by
# the bulk SQL callers below (affiliation_verifier.py's
# fetch_pending_papers(), paper_submission_service.
# detect_doi_identity_conflict(), audit_doi_identity_network.py's
# fetch_target_papers()) to fetch one row's linked-users' (ScholarDisplay
# Name, FirstName, LastName) in a single aggregate column instead of an
# N+1 query per paper:
#   string_agg(DISTINCT COALESCE(u."ScholarDisplayName", '') || chr(31) ||
#              COALESCE(u."FirstName", '') || chr(31) ||
#              COALESCE(u."LastName", ''), chr(30))
FIELD_SEP = '\x1f'
RECORD_SEP = '\x1e'


def decode_linked_user_display_names(encoded):
    """Decode the chr(31)/chr(30)-delimited aggregate above into a list
    of resolved display names (2026-12-08 hotfix for the DOI-identity
    matching rule's author-overlap leg: a raw, un-filtered
    FirstName+LastName SQL concatenation was feeding genuine evidence-free
    noise into author_lists_overlap() -- either literal Arabic script
    (which resolve_display_name() already excludes via its own isascii()
    check) or a self-registered profile spelling that differs from how
    the person is actually credited on their papers, in both cases never
    matching the DOI's real authorships and only inflating the list
    length other evidence has to clear. ScholarDisplayName -- captured
    verbatim from the person's own Scholar profile, i.e. the name they
    are actually credited under -- takes precedence; see
    resolve_display_name()'s own docstring for the exact precedence.
    Returns [] for an empty/falsy input; drops a record that resolves to
    no usable name rather than inserting an empty entry."""
    if not encoded:
        return []
    out = []
    for record in encoded.split(RECORD_SEP):
        if not record:
            continue
        parts = record.split(FIELD_SEP)
        sdn = parts[0] if len(parts) > 0 else ''
        fn = parts[1] if len(parts) > 1 else ''
        ln = parts[2] if len(parts) > 2 else ''
        name = resolve_display_name(sdn or None, fn or None, ln or None)
        if name:
            out.append(name)
    return out
