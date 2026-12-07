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
