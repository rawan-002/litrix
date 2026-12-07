"""Shared helper for a recurring footgun: Django's raw
django.db.connection.cursor() sometimes hands back a Postgres json/jsonb
column as a plain str (the JSON-encoded text) instead of an already-parsed
dict/list, unlike psycopg2.connect() used directly by the standalone
pipeline scripts, which registers JSON/JSONB typecasters and always returns
a parsed value. Several call sites in analytics/ and accounts/ had already
hand-rolled an `isinstance(x, str): json.loads(x)` guard for this -- this
module gives them one shared implementation instead of N copies.
"""
import json


def as_json(value, default=None):
    """Normalize a raw-cursor read of a json/jsonb column. Returns `value`
    unchanged if it's already parsed (dict, list, None, or any other
    non-str value a jsonb column can legitimately hold). Parses it with
    json.loads() if it's a str. Returns `default` for a None value, or for
    a str that fails to parse as JSON."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError, TypeError):
            return default
    return value
