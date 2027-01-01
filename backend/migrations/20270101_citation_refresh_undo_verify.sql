-- Read-only check for 20270101_citation_refresh_undo.sql. One row.
-- Expected: columns = RunID character varying(64) not null, PaperID integer not null,
-- OldTotal integer not null, NewTotal integer not null, Old jsonb not null,
-- CreatedAt timestamp with time zone not null,
-- UndoneAt timestamp with time zone;
-- constraints = PRIMARY KEY ("RunID", "PaperID") and nothing else;
-- runs = 0 and papers = 0 right after the migration.
SELECT (SELECT string_agg(attname || ' ' || format_type(atttypid, atttypmod)
                          || CASE WHEN attnotnull THEN ' not null' ELSE '' END, ', ' ORDER BY attnum)
        FROM pg_attribute
        WHERE attrelid = '"CitationRefreshUndo"'::regclass AND attnum > 0 AND NOT attisdropped) AS columns,
       (SELECT string_agg(pg_get_constraintdef(oid), '; ')
        FROM pg_constraint
        WHERE conrelid = '"CitationRefreshUndo"'::regclass AND contype IN ('p', 'u', 'f', 'c')) AS constraints,
       (SELECT count(DISTINCT "RunID") FROM "CitationRefreshUndo") AS runs,
       (SELECT count(*) FROM "CitationRefreshUndo") AS papers;
