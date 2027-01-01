"""Hybrid per-paper citation refresher — OpenAlex first, SerpAPI Scholar fallback.

Unlike citations/per_paper.py (OpenAlex only), this covers the local/Arabic
venues OpenAlex misses and the Scholar counts researchers actually compare
against. Stage 1 is OpenAlex: a free DOI lookup first, else a paid title
search. Title searches are off unless --openalex-search-budget allows them: a
search costs against OpenAlex's own $1/day budget, and a run with no cap can
burn through it and start 429-looping mid-run. Stage 2 is a SerpAPI Scholar
title search for whatever Stage 1 couldn't resolve, hard-capped by
--serp-budget so a run can't silently drain that quota either. Only papers with
"ResearchPaper"."Source" = 'Scholar' go to Stage 2.

A paper never gets the count of a different paper. What is not confirmed is
left alone and reported, for every Source:
  - DOI result: its title must match the stored one (titles_match). If not, the
    stored DOI is probably wrong: status `doi_title_differs`, no search at all.
  - OpenAlex title search: exact title, every stored author last name, both
    years known and at most 1 apart, and not another DOI.
  - SerpAPI: title similarity of at least --threshold, one stored author last
    name among the result's authors, and its year at most 1 from PubYear.

In apply mode it writes "ResearchPaper"."CitationsByYear" (Scholar only gives a
total, so a Scholar-only result becomes {"<PubYear>": total}, flagged
`serp_total_only`) and the "RawData_Log" total. It never touches
"Researcher"."CitationsByYear" — that author-level graph is the single source
of truth for dashboard totals (see CLAUDE.md).

A citation count is never lowered: a result below the stored total changes
nothing on that paper. The old values of every written paper are kept twice:
  - in the table "CitationRefreshUndo", in the same transaction as the paper, for
    --undo-run. This one survives a server restart (Render deletes the files).
  - in the JSON audit, and during the run in a .partial.jsonl file beside it, for
    --undo.
Both also work after a run that stopped in the middle.

    python citations/refresh_hybrid.py --dry-run --user 106
    python citations/refresh_hybrid.py --apply --user 106 --limit 3 --serp-budget 2
    python citations/refresh_hybrid.py --apply --serp-budget 50
    python citations/refresh_hybrid.py --apply --all --no-serp
    python citations/refresh_hybrid.py --list-runs
    python citations/refresh_hybrid.py --undo-run <RunID>
    python citations/refresh_hybrid.py --undo data/citation_audit/refresh_hybrid_<time>.json
"""

import os
import sys
import io
import re
import csv
import json
import time
import argparse
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import Json

from openalex_client import OpenAlexClient
from serpapi_client import SerpApiClient

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True)
except Exception:
    pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env")

SERP_KEY = os.getenv("SERP_API_KEY")          # NOTE: SERP_API_KEY (repo convention)
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "noreply@example.com")
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY")
AUDIT_DIR = PROJECT_ROOT / "data" / "citation_audit"

# In the audit: the key or column did not exist (a stored JSON null is null).
MISSING = "was missing"
LOWER = "no (lower than current)"
UNDO_MIGRATION = "backend/migrations/20270101_citation_refresh_undo.sql"

# The number the dashboard shows.
TOTAL_SQL = '''COALESCE(
                   (rp."RawData_Log"->'cited_by'->>'value')::int,
                   (rp."RawData_Log"->>'cited_by_count')::int,
                   0)'''

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from litrix_db import db

_serp_client = SerpApiClient(SERP_KEY)


def normalize_title(t):
    return ''.join(c for c in (t or '').lower() if c.isalnum() or c.isspace()).strip()


def similarity(a, b):
    return SequenceMatcher(None, normalize_title(a), normalize_title(b)).ratio()


def titles_match(stored, found):
    """True when both titles name the same paper. Letters and digits only."""
    def clean(text):
        return ''.join(c for c in text if c.isalnum())

    a, b = (unicodedata.normalize('NFKC', t or '').lower() for t in (stored, found))
    full_a, full_b = clean(a), clean(b)
    if not full_a or not full_b:
        return False
    shorter, longer = sorted((full_a, full_b), key=len)
    return (SequenceMatcher(None, full_a, full_b, autojunk=False).ratio() >= 0.85
            or (len(shorter) >= 30 and shorter in longer)
            or clean(a.split(':')[0]) == full_b
            or clean(b.split(':')[0]) == full_a)


def name_words(name):
    """The words of a person's name without accents, in their own case.
    "Al-Ghamdi" stays one word."""
    name = ''.join(c for c in unicodedata.normalize('NFKD', name or '') if not unicodedata.combining(c))
    name = re.sub(r"(?<=\w)[-\u2010-\u2015'\u2018\u2019`](?=\w)", '', name)
    return re.findall(r'[^\W\d_]+', name)


def extract_lastnames(authors_str):
    """The last word of every stored author. Single letters are initials."""
    text = re.sub(r'\bet\s+al\b', ' ', authors_str or '', flags=re.IGNORECASE)
    words = (name_words(chunk) for chunk in re.split(r'[,;]|\band\b', text))
    return {w[-1].lower() for w in words if w and len(w[-1]) > 1}


def found_lastnames(lastnames, names):
    """Which of `lastnames` are a whole word of one of these names. Initials
    ("SA Khan") are no last name, and "Al Ghamdi" is also "alghamdi"."""
    words = set()
    for name in names:
        raw = name_words(name)
        # "Al-Ghamdi" is found by a stored "Ghamdi" too
        raw_parts = [w for part in re.split(r'[-\u2010-\u2015]', name or '') for w in name_words(part)]
        words.update(w.lower() for w in raw + raw_parts if len(w) > 3 or not w.isupper())
        words.update(a.lower() + b.lower() for a, b in zip(raw, raw[1:]) if a.lower() in ('al', 'el'))
    return lastnames & words


def years_match(a, b):
    """Both known and at most one year apart."""
    return bool(a and b) and abs(int(a) - int(b)) <= 1


def clean_doi(doi):
    return re.sub(r'^(https?://)?(dx\.)?(doi\.org/|doi:)\s*', '', str(doi or '').strip().lower())


def to_year_dict(counts_by_year):
    if not counts_by_year:
        return {}
    return {
        str(item['year']): int(item.get('cited_by_count') or 0)
        for item in counts_by_year
        if item.get('year') is not None and (item.get('cited_by_count') or 0) > 0
    }


def openalex_counts(work):
    """(total, year_dict) of one OpenAlex work. The total is cited_by_count:
    counts_by_year covers recent years only, so its sum can be too low. The
    total is None when OpenAlex sent none."""
    total = work.get("cited_by_count")
    return (None if total is None else int(total)), to_year_dict(work.get("counts_by_year"))


def openalex_fetch_one(paper_row, oa_client):
    """(pid, year_dict|None, method, total|None, title found). DOI lookup first
    (free), else a title search (paid, capped by oa_client's search budget; a
    budget of 0 means no search). See the rules at the top of this file."""
    pid, doi, title, authors_str, pub_year = paper_row[:5]

    if doi:
        oa = oa_client.lookup_by_doi(doi)
        if oa:
            found = oa.get("title") or ""
            if not titles_match(title, found):
                return (pid, None, 'doi_title_differs', None, found)
            total, cby = openalex_counts(oa)
            if total is not None:
                return (pid, cby, 'doi' if total else 'doi_empty', total, found)

    if oa_client.search_budget == 0:
        return (pid, None, 'title_search_off', None, "")
    n_target = normalize_title(title)
    if len(n_target) < 15:
        return (pid, None, 'title_too_short', None, "")
    lastnames = extract_lastnames(authors_str)
    if not lastnames:
        return (pid, None, 'no_stored_authors', None, "")
    if not pub_year:
        return (pid, None, 'no_stored_year', None, "")

    if oa_client.search_budget is not None and oa_client.searches_used >= oa_client.search_budget:
        return (pid, None, 'openalex_budget_exhausted', None, "")

    data = oa_client.search_by_title(title, per_page=8)
    for w in ((data or {}).get("results") or []):
        found = w.get("title") or ""
        if normalize_title(found) != n_target:
            continue
        names = [(a.get("author") or {}).get("display_name") for a in (w.get("authorships") or [])]
        if found_lastnames(lastnames, names) != lastnames:
            continue
        if not years_match(pub_year, w.get("publication_year")):
            continue
        if doi and w.get("doi") and clean_doi(doi) != clean_doi(w["doi"]):
            continue
        total, cby = openalex_counts(w)
        if total is None:
            continue
        return (pid, cby, 'title' if total else 'title_empty', total, found)

    return (pid, None, 'no_match', None, "")


def serp_scholar_search(title, retries=5):
    # organic_results for a Scholar title query, [] on failure. Retry/backoff
    # mirrors scrapers/scholar.py serp_page().
    for attempt in range(retries):
        try:
            result = _serp_client.execute({
                "engine": "google_scholar",
                "q": title,
                "num": 5,
                "hl": "en",
            })
            if result.get("search_metadata", {}).get("status") == "Error":
                return []
            if "error" in result:
                # rate limit / quota messages land here — back off and retry
                time.sleep(2 * (attempt + 1))
                continue
            return result.get("organic_results", []) or []
        except Exception:
            time.sleep(2 * (attempt + 1))
    return []


def scholar_names_and_year(info):
    """(author names, year|None) of a result's publication_info. Its summary is
    "authors - journal, year - site"; a journal or a site is not an author."""
    summary = info.get("summary") or ""
    parts = re.split(r'\s+[-\u2013\u2014]\s+', summary)
    names = parts[0].split(',') + [a.get("name") for a in (info.get("authors") or [])]
    middle = parts[1:-1] if len(parts) > 2 else parts[1:]
    years = re.findall(r'(?<!\d)(?:19|20)\d\d(?!\d)', ' '.join(middle))
    return names, (int(years[-1]) if years else None)


def serp_best_match(title, lastnames, pub_year, results, threshold):
    """(cited_by_total|None, matched_title, score, status) of the most similar
    result that passes every check, else of the one that came closest."""
    best = (0, 0.0, None, "", "NOT_FOUND_ON_SCHOLAR")       # checks passed, score, ...
    for res in results:
        cand = res.get("title") or ""
        score = similarity(title, cand)
        names, year = scholar_names_and_year(res.get("publication_info") or {})
        cited = ((res.get("inline_links") or {}).get("cited_by") or {}).get("total")
        if score < threshold:
            passed, status = 1, "LOW_CONFIDENCE_MATCH"
        elif not found_lastnames(lastnames, names):
            passed, status = 2, "AUTHOR_NOT_CONFIRMED"
        elif not years_match(pub_year, year):
            passed, status = 3, "YEAR_NOT_CONFIRMED"
        elif cited is None:
            passed, status = 4, "NO_CITED_BY_FIELD"
        else:
            passed, status = 5, "OK"
        if (passed, score) > best[:2]:
            best = (passed, score, int(cited) if status == "OK" else None, cand, status)
    _, score, cited, matched, status = best
    return cited, matched, score, status


def read_current(cur, pid):
    """(total, old values for the audit) of one paper, locked until the end of
    the transaction, or None when the paper is gone."""
    cur.execute(f'''
        SELECT {TOTAL_SQL},
               rp."CitationsByYear" IS NOT NULL, rp."CitationsByYear",
               COALESCE(jsonb_typeof(rp."RawData_Log"->'cited_by') = 'object'
                        AND rp."RawData_Log"->'cited_by' ? 'value', FALSE),
               rp."RawData_Log"->'cited_by'->'value',
               COALESCE(rp."RawData_Log" ? 'cited_by_count', FALSE), rp."RawData_Log"->'cited_by_count',
               rp."RawData_Log" IS NOT NULL
        FROM "ResearchPaper" rp WHERE rp."PaperID" = %s FOR UPDATE
    ''', (pid,))
    row = cur.fetchone()
    if row is None:
        return None
    total, has_years, years, has_value, value, has_count, count, has_log = row
    old = {"CitationsByYear": years if has_years else MISSING,
           "cited_by.value": value if has_value else MISSING,
           "cited_by_count": count if has_count else MISSING}
    if not has_log:
        old["RawData_Log"] = MISSING
    return total, old


def restore_paper(cur, pid, old):
    """Put back what read_current() returned. Nothing else in RawData_Log changes."""
    def put(expr, path, value):
        if value == MISSING:
            return f"({expr} #- '{path}')", []
        return f"jsonb_set({expr}, '{path}', %s)", [Json(value)]

    log, params = put('''COALESCE("RawData_Log", '{}'::jsonb)''', '{cited_by_count}', old["cited_by_count"])
    with_value, more = put('log', '{cited_by,value}', old["cited_by.value"])
    result = f"CASE WHEN jsonb_typeof(log->'cited_by') = 'object' THEN {with_value} ELSE log END"
    if old.get("RawData_Log") == MISSING:
        result = f"NULLIF({result}, '{{}}'::jsonb)"
    years = old["CitationsByYear"]
    cur.execute(f'''
        UPDATE "ResearchPaper" rp SET "CitationsByYear" = %s, "RawData_Log" = {result}
        FROM (SELECT "PaperID", {log} AS log FROM "ResearchPaper" WHERE "PaperID" = %s) x
        WHERE rp."PaperID" = x."PaperID"
    ''', [None if years == MISSING else Json(years), *more, *params, pid])


class UndoLog:
    """The old values of the papers a run writes, one JSON line per paper. Each
    line is on disk before its paper is committed."""

    def __init__(self, path, args):
        self.path, self.entries = path, {}
        self._file = open(path, "x", encoding="utf-8", newline="\n")
        self._line({"args": args})

    def _line(self, data):
        self._file.write(json.dumps(data, ensure_ascii=False, default=str) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())

    def add(self, entry):
        self._line(entry)
        self.entries[entry["paper_id"]] = entry

    def close(self):
        self._file.close()


def save_json(path, data):
    """Complete or not at all: a crash never leaves half a file under this name."""
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_undo_entries(path):
    """({PaperID: entry}, args of that run) from a JSON audit or a .partial.jsonl."""
    text = Path(path).read_text(encoding="utf-8")
    if Path(path).suffix != ".jsonl":
        data = json.loads(text)
        if not isinstance(data, dict) or "undo" not in data:
            sys.exit(f"ERROR: {path} holds no old values (it is from an older version of this script).")
        return {e["paper_id"]: e for e in data["undo"]}, data["args"]
    entries, args = {}, {}
    lines = text.splitlines()
    for i, line in enumerate(lines):
        try:
            data = json.loads(line)
        except ValueError:
            if i == len(lines) - 1:
                break           # cut off by the crash; its paper was not committed
            raise
        if "paper_id" in data:
            entries[data["paper_id"]] = data
        else:
            args = data["args"]
    return entries, args


def require_undo_table(cur):
    cur.execute("""SELECT to_regclass('"CitationRefreshUndo"')""")
    if cur.fetchone()[0] is None:
        sys.exit(f'ERROR: the table "CitationRefreshUndo" does not exist. Apply {UNDO_MIGRATION} first.')


def save_undo_row(cur, run_id, entry):
    # DO NOTHING: after a dropped connection the row can already be there, and the
    # first old values are the true ones.
    cur.execute('''
        INSERT INTO "CitationRefreshUndo" ("RunID", "PaperID", "OldTotal", "NewTotal", "Old")
        VALUES (%s, %s, %s, %s, %s) ON CONFLICT ("RunID", "PaperID") DO NOTHING
    ''', (run_id, entry["paper_id"], entry["old_total"], entry["new_total"], Json(entry["old"])))


def load_undo_rows(cur, run_id):
    """What load_undo_entries() returns, from the database. The rows stay locked."""
    require_undo_table(cur)
    cur.execute('''
        SELECT "PaperID", "NewTotal", "Old", "UndoneAt" IS NOT NULL
        FROM "CitationRefreshUndo" WHERE "RunID" = %s ORDER BY "PaperID" FOR UPDATE
    ''', (run_id,))
    entries = {pid: {"paper_id": pid, "new_total": total, "old": old, "undone": undone}
               for pid, total, old, undone in cur.fetchall()}
    if not entries:
        sys.exit(f"ERROR: no run {run_id} in the database (see --list-runs).")
    # "Citations" gets the time of its transaction, and so does the undo row.
    cur.execute('''
        SELECT EXISTS (SELECT 1 FROM "CitationRefreshUndo" u JOIN "Citations" c ON c."PaperID" = u."PaperID"
                       AND c."LastUpdate" = u."CreatedAt" WHERE u."RunID" = %s)
    ''', (run_id,))
    return entries, {"write_citations_table": cur.fetchone()[0]}


def run_undo(path=None, run_id=None):
    """Undo one run from its file or from the database. All or nothing: one
    transaction."""
    if path:
        entries, args = load_undo_entries(path)
    conn = db()
    try:
        print(f"Connected to: {conn.info.host}")
        restored, skipped = [], []
        with conn.cursor() as cur:
            if run_id:
                entries, args = load_undo_rows(cur, run_id)
            print(f"Mode: UNDO | {path or f'run {run_id}'} | {len(entries)} papers")
            for pid, entry in sorted(entries.items()):
                if entry.get("undone"):
                    skipped.append((pid, "already undone"))
                    continue
                current = read_current(cur, pid)
                if current is None:
                    skipped.append((pid, "the paper no longer exists"))
                elif current[0] != entry["new_total"]:
                    skipped.append((pid, f"the total is now {current[0]}, this run wrote {entry['new_total']}"))
                else:
                    restore_paper(cur, pid, entry["old"])
                    restored.append(pid)
            if run_id:
                cur.execute('UPDATE "CitationRefreshUndo" SET "UndoneAt" = now() '
                            'WHERE "RunID" = %s AND "PaperID" = ANY(%s)', (run_id, restored))
        conn.commit()
    finally:
        conn.close()
    print(f"  Restored : {len(restored)}")
    print(f"  Skipped  : {len(skipped)}")
    for pid, why in skipped:
        print(f"    paper {pid}: {why}")
    if args.get("write_citations_table") and restored:
        print('  [warn] that run also wrote "Citations" and "CitationsHistory"; those two tables were not changed back.')


def list_runs():
    conn = db()
    try:
        conn.set_session(readonly=True)
        print(f"Connected to: {conn.info.host}")
        with conn.cursor() as cur:
            require_undo_table(cur)
            cur.execute('''
                SELECT "RunID", to_char(min("CreatedAt") AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"'),
                       count(*), count("UndoneAt")
                FROM "CitationRefreshUndo" GROUP BY "RunID" ORDER BY min("CreatedAt") DESC, "RunID" DESC
            ''')
            runs = cur.fetchall()
    finally:
        conn.close()
    print(f"{'RunID':<24}{'Date':<22}{'Papers':>8}{'Undone':>8}")
    for run_id, date, papers, undone in runs:
        print(f"{run_id:<24}{date:<22}{papers:>8}{undone:>8}")
    if not runs:
        print("(no runs)")


def write_paper(cur, pid, year_dict, total, write_citations_table):
    """Update CitationsByYear (when we have one) and the RawData_Log total.

    The dashboard reads
        COALESCE((RawData_Log->'cited_by'->>'value')::int,
                 (RawData_Log->>'cited_by_count')::int, 0)
    so for Scholar-scraped papers that carry a cited_by.value object COALESCE
    reads it first — we have to patch cited_by.value too, otherwise the
    displayed number would never move.
    """
    if year_dict is not None:
        cur.execute(
            'UPDATE "ResearchPaper" SET "CitationsByYear" = %s WHERE "PaperID" = %s',
            (Json(year_dict), pid),
        )
    cur.execute(
        '''
        UPDATE "ResearchPaper"
        SET "RawData_Log" = CASE
            WHEN jsonb_typeof(COALESCE("RawData_Log", '{}'::jsonb)->'cited_by') = 'object'
            THEN jsonb_set(
                     jsonb_set(COALESCE("RawData_Log", '{}'::jsonb),
                               '{cited_by_count}', to_jsonb(%s::int)),
                     '{cited_by,value}', to_jsonb(%s::int))
            ELSE jsonb_set(COALESCE("RawData_Log", '{}'::jsonb),
                           '{cited_by_count}', to_jsonb(%s::int))
        END
        WHERE "PaperID" = %s
        ''',
        (total, total, total, pid),
    )
    if write_citations_table:
        cur.execute('SAVEPOINT cit_tables')
        try:
            cur.execute(
                '''
                INSERT INTO "Citations" ("PaperID", "CitationsCount", "LastUpdate")
                VALUES (%s, %s, NOW())
                ON CONFLICT ("PaperID")
                DO UPDATE SET "CitationsCount" = EXCLUDED."CitationsCount",
                              "LastUpdate" = NOW()
                ''',
                (pid, total),
            )
            cur.execute(
                'INSERT INTO "CitationsHistory" ("PaperID", "Count", "CaptureDate") '
                'VALUES (%s, %s, CURRENT_DATE)',
                (pid, total),
            )
            cur.execute('RELEASE SAVEPOINT cit_tables')
        except Exception as e:
            cur.execute('ROLLBACK TO SAVEPOINT cit_tables')
            print(f"     [warn] Citations table upsert failed for {pid}: {e}")


def select_papers(cur, user_id, only_missing, limit, years=None):
    # Rows: (PaperID, DOI, Title, authors_str, PubYear, old_total, has_year_dict, Source).
    where = ['TRUE']
    params = []
    if only_missing:
        where.append('(rp."CitationsByYear" IS NULL OR rp."CitationsByYear"::text = \'{}\')')
    if years:
        where.append('rp."PubYear" = ANY(%s)')
        params.append(list(years))

    join = ''
    if user_id is not None:
        join = 'JOIN "Authors" a ON a."PaperID" = rp."PaperID"'
        where.append('a."UserID" = %s')
        params.append(user_id)

    sql = f'''
        SELECT DISTINCT rp."PaperID", rp."DOI", rp."Title",
               rp."RawData_Log"->>'authors',
               rp."PubYear",
               {TOTAL_SQL} AS old_total,
               (rp."CitationsByYear" IS NOT NULL
                AND rp."CitationsByYear"::text <> '{{}}') AS has_year_dict,
               rp."Source"
        FROM "ResearchPaper" rp
        {join}
        WHERE {' AND '.join(where)}
        ORDER BY rp."PaperID"
    '''
    if limit:
        sql += f' LIMIT {int(limit)}'
    cur.execute(sql, params)
    return cur.fetchall()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="Build the change report only — no DB writes. "
                           "OpenAlex DOI lookups still happen (free); the paid "
                           "searches stay off unless their budget is passed.")
    mode.add_argument("--apply", action="store_true",
                      help="Fetch and write CitationsByYear + RawData_Log totals.")
    mode.add_argument("--undo", metavar="AUDIT_JSON", default=None,
                      help="Restore the old values kept in this audit (.json, or the "
                           ".partial.jsonl of a run that stopped early), only for papers "
                           "whose total is still the one that run wrote.")
    mode.add_argument("--undo-run", metavar="RUNID", default=None,
                      help="The same as --undo, from the database: works without the audit files.")
    mode.add_argument("--list-runs", action="store_true",
                      help="List the runs --undo-run can undo, newest first. Read only.")
    ap.add_argument("--user", type=int, default=None, help="Scope to one researcher (UserID).")
    ap.add_argument("--year", type=str, default=None,
                    help="Restrict to PubYear(s), comma-separated (e.g. 2025,2026).")
    ap.add_argument("--limit", type=int, default=None, help="Process at most N papers.")
    ap.add_argument("--all", action="store_true",
                    help="Refresh every paper in scope, not just those missing "
                         "CitationsByYear (default = only missing).")
    ap.add_argument("--threshold", type=float, default=0.85,
                    help="Min title-similarity to accept a Scholar match (default 0.85). "
                         "The author and the year must match too.")
    ap.add_argument("--serp-budget", type=int, default=None,
                    help="HARD cap on SerpAPI calls this run "
                         "(default: 50 in --apply, 0 in --dry-run).")
    ap.add_argument("--openalex-search-budget", type=int, default=0,
                    help="HARD cap on paid OpenAlex title-SEARCH calls this run "
                         "(default 0 = no title searches; OpenAlex's $1/day free "
                         "budget covers ~1,000). DOI lookups are free and never "
                         "counted against this. Once spent, remaining papers are left "
                         "unresolved (Scholar-sourced ones still get a SerpAPI Stage 2 "
                         "try) instead of hammering OpenAlex into repeated 429s.")
    ap.add_argument("--no-serp", action="store_true", help="OpenAlex only — skip Stage 2.")
    ap.add_argument("--write-citations-table", action="store_true",
                    help='Also UPSERT "Citations" + append "CitationsHistory".')
    ap.add_argument("--report", type=str, default=None, help="CSV report path override.")
    ap.add_argument("--workers", type=int, default=4, help="OpenAlex thread pool size.")
    ap.add_argument("--skip-openalex", action="store_true",
                    help="Skip Stage 1 OpenAlex entirely (e.g. daily OpenAlex quota "
                         "exhausted). Scholar-sourced papers go straight to Stage 2 "
                         "SerpAPI; non-Scholar papers are left unresolved.")
    args = ap.parse_args()
    args.openalex_search_budget = max(0, args.openalex_search_budget)
    if args.undo is not None:
        return run_undo(path=args.undo)
    if args.undo_run is not None:
        return run_undo(run_id=args.undo_run)
    if args.list_runs:
        return list_runs()

    serp_budget = args.serp_budget
    if serp_budget is None:
        serp_budget = 50 if args.apply else 0
    use_serp = not args.no_serp and serp_budget > 0
    if use_serp and not SERP_KEY:
        sys.exit("ERROR: SERP_API_KEY missing from .env (or pass --no-serp).")

    years = None
    if args.year:
        years = [int(y.strip()) for y in args.year.split(',') if y.strip()]

    conn = db()
    cur = conn.cursor()
    if args.apply:
        require_undo_table(cur)     # before any API call
    target = os.getenv('DATABASE_URL', 'LOCAL')
    print(f"Connected to: {target.split('@')[-1].split('/')[0] if '@' in target else 'LOCAL'}")
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN'} | "
          f"scope: {'all papers' if args.all else 'missing CitationsByYear only'}"
          f"{f' | user {args.user}' if args.user else ''}"
          f"{f' | years {years}' if years else ''}")
    print(f"SerpAPI fallback: {'ON (budget ' + str(serp_budget) + ' calls)' if use_serp else 'OFF'}")
    print(f"OpenAlex API key: {'loaded (higher quota)' if OPENALEX_API_KEY else 'none (free polite pool)'}")
    searches = f"ON (budget {args.openalex_search_budget} paid calls)" if args.openalex_search_budget else "OFF"
    print(f"OpenAlex title search: {searches} (DOI lookups are free and uncapped)\n")

    oa_client = OpenAlexClient(
        contact_email=CONTACT_EMAIL,
        api_key=OPENALEX_API_KEY,
        search_budget=args.openalex_search_budget,
    )

    papers = select_papers(cur, args.user, only_missing=not args.all, limit=args.limit, years=years)
    print(f"Found {len(papers)} papers in scope\n")
    if not papers:
        return

    meta = {p[0]: {"doi": p[1], "title": p[2], "pub_year": p[4],
                   "lastnames": extract_lastnames(p[3]), "old_total": p[5] or 0, "has_year_dict": p[6], "source": p[7]}
            for p in papers}
    n_scholar = sum(1 for p in papers if p[7] == 'Scholar')
    print(f"Source split: {n_scholar} from Scholar (SerpAPI-eligible for residuals) | "
          f"{len(papers) - n_scholar} from ORCID/Manual/other "
          f"(OpenAlex only)\n")

    report_rows = []
    stats = {"oa_doi": 0, "oa_title": 0, "oa_empty": 0,
             "serp_ok": 0, "serp_flagged": 0, "unresolved": 0, "serp_calls": 0,
             "non_scholar_unresolved": 0, "doi_title_differs": 0}

    residuals = []              # pids eligible for Stage 2 (Scholar-sourced only)
    non_scholar_unresolved = []  # the other pids OpenAlex couldn't resolve — left as-is
    doi_differs = []            # pids whose DOI belongs to another title — left as-is
    oa_results = {}              # pid -> (year_dict, method, total, title found)

    if args.skip_openalex:
        print("=== Stage 1: OpenAlex SKIPPED (--skip-openalex) ===")
        for p in papers:
            pid, source = p[0], p[7]
            oa_results[pid] = (None, 'skipped_openalex', None, "")
            if source == 'Scholar':
                residuals.append(pid)
            else:
                non_scholar_unresolved.append(pid)
        print(f"  {len(residuals)} Scholar papers routed straight to Stage 2, "
              f"{len(non_scholar_unresolved)} non-Scholar papers left unresolved\n")
    else:
        print(f"=== Stage 1: OpenAlex ({args.workers} workers) ===")
        done = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(openalex_fetch_one, p, oa_client): p[0] for p in papers}
            for fut in as_completed(futures):
                pid_fallback = futures[fut]
                try:
                    pid, cby, method, total, found = fut.result()
                except Exception:
                    pid, cby, method, total, found = pid_fallback, None, 'error', None, ""
                oa_results[pid] = (cby, method, total, found)
                if method == 'doi_title_differs':
                    doi_differs.append(pid)
                elif not total:
                    if meta[pid]["source"] == 'Scholar':
                        residuals.append(pid)
                    else:
                        non_scholar_unresolved.append(pid)
                done += 1
                if done % 25 == 0 or done == len(papers):
                    print(f"  {done}/{len(papers)} processed "
                          f"(Scholar residuals so far: {len(residuals)}, "
                          f"other unresolved: {len(non_scholar_unresolved)})", flush=True)

    residuals.sort()
    doi_differs.sort()
    stats["non_scholar_unresolved"] = len(non_scholar_unresolved)
    stats["doi_title_differs"] = len(doi_differs)
    n_resolved = len(papers) - len(residuals) - len(non_scholar_unresolved) - len(doi_differs)
    print(f"OpenAlex resolved {n_resolved}/{len(papers)} — "
          f"{len(residuals)} Scholar residuals are left for Stage 2, "
          f"{len(non_scholar_unresolved)} non-Scholar papers left unresolved, "
          f"{len(doi_differs)} with a DOI of another title\n")

    def keep_alive():
        # SerpAPI calls are pure network I/O — the DB connection sits idle for
        # the whole Stage 2 pass (minutes), which is long enough for Neon's
        # pooler to drop it. A periodic no-op query keeps it (or a reconnect
        # here, cheaply, catches the drop before it kills a real write).
        nonlocal conn, cur
        try:
            cur.execute("SELECT 1")
        except psycopg2.OperationalError:
            try:
                conn.close()
            except Exception:
                pass
            conn = db()
            cur = conn.cursor()

    serp_results = {}       # pid -> (total|None, matched_title, score, status)
    if use_serp and residuals:
        print(f"=== Stage 2: SerpAPI Scholar title search — Scholar-sourced papers only "
              f"(budget {serp_budget} of {len(residuals)} residuals) ===")
        for i, pid in enumerate(residuals):
            m = meta[pid]
            # Nothing to confirm a result with: do not pay for the search.
            if not m["lastnames"] or not m["pub_year"]:
                serp_results[pid] = (None, "", 0.0, "NO_STORED_YEAR" if m["lastnames"] else "NO_STORED_AUTHORS")
                continue
            if stats["serp_calls"] >= serp_budget:
                print(f"  budget exhausted — {len(residuals) - i} residuals left untouched")
                break
            results = serp_scholar_search(m["title"])
            stats["serp_calls"] += 1
            serp_results[pid] = total, _, score, status = serp_best_match(
                m["title"], m["lastnames"], m["pub_year"], results, args.threshold)
            print(f"  [{stats['serp_calls']}/{serp_budget}] paper {pid}: {status}"
                  f"{f' total={total} score={score:.2f}' if status == 'OK' else ''}",
                  flush=True)
            if stats["serp_calls"] % 15 == 0:
                keep_alive()
            time.sleep(1.0)
        print()

    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    audit_path = AUDIT_DIR / f"refresh_hybrid_{run_id}.json"
    undo_log = None
    if args.apply:
        undo_log = UndoLog(audit_path.with_suffix(".partial.jsonl"), vars(args))
        print(f"Old values are saved during the run in {undo_log.path}\n"
              f"(if this run stops early: --undo that file, or --undo-run {run_id})\n", flush=True)

    def commit_write(pid, year_dict, total, write_citations_table):
        """(result, stored total before): 'raised', 'same', 'lower' (nothing
        written), 'gone' or 'failed'. Compared with the total of this moment, not
        of the start of the run. One retry with a fresh connection — a dropped
        connection here would otherwise silently discard an entire batch of
        already-paid-for SerpAPI/OpenAlex results."""
        nonlocal conn, cur
        sent = None             # the entry whose commit was sent
        for attempt in range(2):
            try:
                current = read_current(cur, pid)
                if current is None:
                    conn.rollback()
                    return 'gone', 0
                old_total, old = current
                if sent and old_total == total:
                    # The first commit may have arrived although its answer did
                    # not; then these are already the new values.
                    old_total, old = sent["old_total"], sent["old"]
                if total < old_total:
                    conn.rollback()
                    return 'lower', old_total
                entry = {"paper_id": pid, "old_total": old_total, "new_total": total, "old": old}
                undo_log.add(entry)
                save_undo_row(cur, run_id, entry)
                write_paper(cur, pid, year_dict, total, write_citations_table)
                sent = entry
                conn.commit()
                return ('raised' if total > old_total else 'same'), old_total
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                print(f"     [warn] DB connection dropped writing paper {pid}, "
                      f"reconnecting (attempt {attempt + 1}/2): {e}")
                try:
                    conn.close()
                except Exception:
                    pass
                conn = db()
                cur = conn.cursor()
        print(f"     [error] paper {pid} not written after retry — run the refresh again")
        return 'failed', meta[pid]["old_total"]

    def settle(row, year_dict, total):
        """Write one accepted result, or in a dry run only compare it."""
        nonlocal n_written
        old_total = row["old_total"]
        if args.apply:
            result, old_total = commit_write(row["paper_id"], year_dict, total, args.write_citations_table)
            n_written += result in ('raised', 'same')
        else:
            result = 'lower' if total < old_total else 'raised' if total > old_total else 'same'
        row.update(old_total=old_total, new_total=total, delta=total - old_total, result=result,
                   accepted={'lower': LOWER, 'gone': 'no (paper is gone)',
                             'failed': 'no (not written)'}.get(result, 'yes'))
        if result not in ('raised', 'same'):
            row["year_dict_source"] = "unchanged"

    n_written = 0
    for p in papers:
        pid = p[0]
        m = meta[pid]
        cby, oa_method, oa_total, oa_title = oa_results.get(pid, (None, 'error', None, ""))
        row = {
            "paper_id": pid, "doi": m["doi"] or "",
            "title": (m["title"] or "")[:80],
            "stage": "none", "status": oa_method,
            "old_total": m["old_total"], "new_total": m["old_total"], "delta": 0,
            "score": "", "matched_title": oa_title[:80],
            "year_dict_source": "unchanged", "accepted": "no",
            "result": "not_found",
        }
        if oa_total == 0:
            # OpenAlex knows the paper and counts nothing: nothing to write.
            row["result"] = 'lower' if m["old_total"] else 'same'
            if m["old_total"]:
                row.update(new_total=0, delta=-m["old_total"], accepted=LOWER)

        if oa_total:
            # No recent citations: keep the stored years.
            row.update(stage="openalex", status=oa_method,
                       year_dict_source="openalex" if cby else "unchanged")
            if oa_method == 'doi': stats["oa_doi"] += 1
            else: stats["oa_title"] += 1
            settle(row, cby or None, oa_total)

        elif pid in serp_results:
            total, matched, score, status = serp_results[pid]
            row.update(stage="serpapi", status=status,
                       score=round(score, 3), matched_title=(matched or "")[:80])
            if status == "OK":
                stats["serp_ok"] += 1
                # Scholar gives a total only, so keep any existing per-year
                # dict and synthesize {"PubYear": total} only when none exists.
                if m["has_year_dict"]:
                    year_dict = None
                    row["year_dict_source"] = "unchanged"
                elif m["pub_year"]:
                    year_dict = {str(m["pub_year"]): total}
                    row["year_dict_source"] = "serp_total_only"
                else:
                    year_dict = None
                    row["year_dict_source"] = "none"
                settle(row, year_dict, total)
            else:
                stats["serp_flagged"] += 1
        else:
            if oa_method == 'doi_title_differs':
                row["stage"] = "openalex"
            elif oa_method in ('doi_empty', 'title_empty'):
                stats["oa_empty"] += 1
                row.update(stage="openalex", status=oa_method)
            elif m["source"] == 'Scholar':
                # Genuinely unresolved Scholar-sourced paper (e.g. SerpAPI
                # budget ran out before reaching it) — NOT the non-Scholar
                # ones, which are already counted separately.
                stats["unresolved"] += 1

        report_rows.append(row)

    results = Counter(r["result"] for r in report_rows)
    totals = {
        "raised": results["raised"], "same": results["same"], "kept_lower": results["lower"],
        "not_found": results["not_found"] + results["gone"], "not_written": results["failed"],
        "citations_before": sum(r["old_total"] for r in report_rows),
        "citations_after": sum(r["new_total"] if r["result"] == "raised" else r["old_total"]
                               for r in report_rows),
    }

    # The audit first: it holds the old values. The partial file goes only once
    # they are safe in it.
    save_json(audit_path, {"args": vars(args), "stats": stats, "totals": totals, "written": n_written,
                           "rows": report_rows, "undo": list(undo_log.entries.values()) if undo_log else []})
    if undo_log:
        undo_log.close()
        try:
            undo_log.path.unlink()
        except OSError as e:        # a synced folder can hold the file for a moment
            print(f"  [warn] could not delete {undo_log.path}, it is no longer needed: {e}")

    report_path = Path(args.report) if args.report else audit_path.with_suffix(".csv")
    with open(report_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(report_rows[0].keys()))
        w.writeheader()
        w.writerows(report_rows)

    # Before the summary: the Refresh Citations button keeps only the last lines.
    if doi_differs:
        print("DOI title differs (nothing written, the stored DOI is probably wrong):")
        for pid in doi_differs:
            print(f"  paper {pid}: {meta[pid]['title']}\n      found: {oa_results[pid][3]}")
        print()

    print("=" * 70)
    print(f"  OpenAlex via DOI      : {stats['oa_doi']}  (free, uncapped)")
    print(f"  DOI title differs     : {stats['doi_title_differs']}")
    print(f"  OpenAlex via title    : {stats['oa_title']}  "
          f"(paid searches used: {oa_client.searches_used}/{args.openalex_search_budget})")
    print(f"  OpenAlex found, 0 cit : {stats['oa_empty']}")
    if oa_client.budget_exhausted:
        print(f"  [warn] OpenAlex search budget exhausted during this run — some papers "
              f"were left unresolved instead of retrying into 429s. Re-run tomorrow (budget "
              f"resets daily) or pass a smaller --limit per run.")
    print(f"  SerpAPI accepted (OK) : {stats['serp_ok']}  "
          f"(calls used: {stats['serp_calls']}/{serp_budget if use_serp else 0})")
    print(f"  SerpAPI flagged       : {stats['serp_flagged']}")
    print(f"  Unresolved (Scholar)  : {stats['unresolved']}")
    print(f"  Unresolved (non-Scholar, no SerpAPI attempted): {stats['non_scholar_unresolved']}")
    print(f"  DB rows written       : {n_written}{'' if args.apply else '  (dry-run)'}")
    print(f"\n  Raised                : {totals['raised']}")
    print(f"  Same                  : {totals['same']}")
    print(f"  Kept (result is lower): {totals['kept_lower']}")
    print(f"  Not found             : {totals['not_found']}")
    if totals["not_written"]:
        print(f"  Not written (DB error): {totals['not_written']}")
    print(f"  Citations before      : {totals['citations_before']}")
    print(f"  Citations after       : {totals['citations_after']}{'' if args.apply else '  (dry-run)'}")
    print(f"\n  CSV report : {report_path}")
    print(f"  JSON audit : {audit_path}")
    if args.apply:
        print(f"  RunID      : {run_id}  " + (f"(to undo: --undo-run {run_id})" if n_written else "(nothing written)"))

    cur.close()
    conn.close()


if __name__ == "__main__":
    main()
