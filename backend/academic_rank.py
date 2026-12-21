"""Single source of truth for which Researcher.AcademicRank values count as
NCAAA-eligible faculty for the research KPIs (analytics/public_views.py's
_compute_kpis() and tools/kpi_report.py): Professor / Associate Professor /
Assistant Professor. Lecturer / Teaching Assistant are explicitly excluded,
never silently counted as either eligible or "unknown".

Same Arabic/English spelling set, and the same normalization (strip, lower,
drop internal whitespace) as the existing display-only mapping this mirrors:
analytics/exports.py's _RANK_EN / frontend/.../departments.component.ts's
RANK_EN. Kept here as a plain module (no Django import) so it can be used
unchanged both by the Django app (analytics/public_views.py) and by the
standalone psycopg2 tool (tools/kpi_report.py) -- top-level, like
litrix_db.py, relying on manage.py's/that script's own sys.path bootstrap
rather than a package-relative import.
"""
import re

# normalized key -> canonical English label, eligible ranks only.
ELIGIBLE_RANK_LABELS = {
    'أستاذ': 'Professor',
    'أستاذمشارك': 'Associate Professor',
    'أستاذمساعد': 'Assistant Professor',
    'professor': 'Professor',
    'associateprofessor': 'Associate Professor',
    'assistantprofessor': 'Assistant Professor',
}

# normalized keys explicitly excluded (never eligible, never "unknown").
EXCLUDED_RANK_KEYS = frozenset({
    'محاضر', 'معيد',
    'lecturer', 'teachingassistant', 'demonstrator',
})


def normalize_rank_key(rank):
    """Space-stripped, lower-cased key -- the same transform as exports.py's
    _rank_en()/the frontend's RANK_EN lookup, so every site agrees on what
    counts as the same rank regardless of spacing/casing. Empty/None -> ''."""
    if not rank:
        return ''
    return re.sub(r'\s+', '', rank.strip().lower())


def classify_rank(rank):
    """Returns 'eligible', 'excluded', or 'unknown' (empty or unrecognized --
    never silently folded into either of the other two)."""
    key = normalize_rank_key(rank)
    if key in ELIGIBLE_RANK_LABELS:
        return 'eligible'
    if key in EXCLUDED_RANK_KEYS:
        return 'excluded'
    return 'unknown'


def is_eligible_rank(rank):
    return classify_rank(rank) == 'eligible'


def eligible_rank_label(rank):
    """Canonical English label for an eligible rank, or None."""
    return ELIGIBLE_RANK_LABELS.get(normalize_rank_key(rank))


def _normalized_rank_sql(column_sql):
    """SQL expression normalizing `column_sql` (an AcademicRank reference,
    e.g. 'r."AcademicRank"') the exact same way as normalize_rank_key()
    above: NULL-safe, trimmed, lower-cased, internal whitespace dropped."""
    return (
        "regexp_replace(lower(trim(coalesce(" + column_sql + ", ''))), "
        "'\\s+', '', 'g')"
    )


def rank_matches_sql(column_sql, keys):
    """(sql_boolean_expr, param) for 'is column_sql's normalized rank one of
    `keys`'. `param` is the one %s value to bind (a list -> SQL array, for
    `= ANY(%s)`) -- keeps the eligible/excluded rank lists data-driven from
    the dicts above instead of re-typed as a SQL literal."""
    sql = f"({_normalized_rank_sql(column_sql)} = ANY(%s))"
    return sql, sorted(keys)


def eligible_rank_sql(column_sql):
    return rank_matches_sql(column_sql, ELIGIBLE_RANK_LABELS.keys())


def excluded_rank_sql(column_sql):
    return rank_matches_sql(column_sql, EXCLUDED_RANK_KEYS)


# Canonical Arabic label for every recognized rank -- eligible AND excluded
# -- keyed the same way as ELIGIBLE_RANK_LABELS/EXCLUDED_RANK_KEYS above.
# Used by the admin rank-change endpoint (accounts/views.py) and the
# one-time data-fix migration (20261221b_normalize_academic_rank_labels.sql,
# same key set, so keep them in sync) so Researcher.AcademicRank is always
# stored in one canonical spelling regardless of which Arabic or English
# alias was given.
CANONICAL_ARABIC_LABELS = {
    'أستاذ': 'أستاذ',
    'أستاذمشارك': 'أستاذ مشارك',
    'أستاذمساعد': 'أستاذ مساعد',
    'محاضر': 'محاضر',
    'معيد': 'معيد',
    'professor': 'أستاذ',
    'associateprofessor': 'أستاذ مشارك',
    'assistantprofessor': 'أستاذ مساعد',
    'lecturer': 'محاضر',
    'teachingassistant': 'معيد',
    'demonstrator': 'معيد',
}

ALLOWED_RANK_ARABIC_LABELS = ('أستاذ', 'أستاذ مشارك', 'أستاذ مساعد', 'محاضر', 'معيد')


def canonical_arabic_rank(rank):
    """Canonical Arabic label for any recognized rank (Arabic spelling or
    English alias), or None if unrecognized."""
    return CANONICAL_ARABIC_LABELS.get(normalize_rank_key(rank))
