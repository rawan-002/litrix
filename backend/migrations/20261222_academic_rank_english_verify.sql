-- Verification for 20261222_academic_rank_english.sql -- read-only.
-- Multi-statement: run via tools/run_readonly_sql.py, or one statement at a
-- time in the Neon SQL editor (it only shows the last result).

-- 1. Recognized ranks still not in the canonical English spelling.
-- expect: 0 rows.
SELECT s.source_table, s.row_id, s.rank
FROM (
    SELECT 'Researcher' AS source_table, "UserID" AS row_id, "AcademicRank" AS rank FROM "Researcher"
    UNION ALL
    SELECT 'RegistrationRequest', "RequestID", "AcademicRank" FROM "RegistrationRequest"
) s
WHERE regexp_replace(lower(s.rank), '\s+', '', 'g') IN (
        'أستاذ', 'أستاذمشارك', 'أستاذمساعد', 'محاضر', 'معيد',
        'professor', 'associateprofessor', 'assistantprofessor',
        'lecturer', 'teachingassistant', 'demonstrator')
  AND s.rank NOT IN ('Professor', 'Associate Professor', 'Assistant Professor', 'Lecturer', 'Teaching Assistant');

-- 2. Unrecognized values, left untouched -- review by hand. These people
-- are not counted as eligible faculty in the KPIs.
SELECT s.source_table, s.row_id, s.rank
FROM (
    SELECT 'Researcher' AS source_table, "UserID" AS row_id, "AcademicRank" AS rank FROM "Researcher"
    UNION ALL
    SELECT 'RegistrationRequest', "RequestID", "AcademicRank" FROM "RegistrationRequest"
) s
WHERE trim(s.rank) <> ''
  AND s.rank NOT IN ('Professor', 'Associate Professor', 'Assistant Professor', 'Lecturer', 'Teaching Assistant')
  AND regexp_replace(lower(s.rank), '\s+', '', 'g') NOT IN (
        'أستاذ', 'أستاذمشارك', 'أستاذمساعد', 'محاضر', 'معيد',
        'professor', 'associateprofessor', 'assistantprofessor',
        'lecturer', 'teachingassistant', 'demonstrator')
ORDER BY s.source_table, s.row_id;

-- 3. Distribution after the change.
SELECT "AcademicRank", COUNT(*) AS researchers FROM "Researcher"
GROUP BY "AcademicRank" ORDER BY researchers DESC;

-- 4. How many ranks were changed, by old and new value.
SELECT "SourceTable", "OldRank", "NewRank", COUNT(*) AS changed
FROM "AcademicRankBackup20261222"
GROUP BY 1, 2, 3 ORDER BY 1, 2;

-- 5. History rows removed (backed up). expect in production: 3 rows.
SELECT "HistoryID", "UserID", "OldRank", "NewRank", "EffectiveDate"
FROM "RankHistoryBackup20261222" ORDER BY "HistoryID";

-- 6. History rows that remain. A row with ChangedByUserID NULL here is a
-- real change of rank, not a spelling change. expect in production: none
-- with ChangedByUserID NULL.
SELECT "HistoryID", "UserID", "OldRank", "NewRank", "EffectiveDate", "ChangedByUserID"
FROM "ResearcherRankHistory" ORDER BY "HistoryID";
