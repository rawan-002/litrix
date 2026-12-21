-- Verification for 20261221b_normalize_academic_rank_labels.sql --
-- read-only. Multi-statement: run via tools/run_readonly_sql.py, not the
-- Neon SQL editor.

-- 1. No "Researcher"."AcademicRank" row still holds a recognized ENGLISH
-- alias -- expect: 0 rows.
SELECT "UserID", "AcademicRank"
FROM "Researcher"
WHERE regexp_replace(lower(trim("AcademicRank")), '\s+', '', 'g') IN (
    'professor', 'associateprofessor', 'assistantprofessor',
    'lecturer', 'teachingassistant', 'demonstrator'
);

-- 2. Every value left on "AcademicRank" (non-null) is one of the 5
-- canonical Arabic labels, or something this migration never touched
-- (anything not in the English-alias list above) -- eyeball the distinct
-- list.
SELECT "AcademicRank", COUNT(*) FROM "Researcher"
GROUP BY "AcademicRank" ORDER BY "AcademicRank";

-- 3. "ResearcherRankHistory" has one ChangedByUserID IS NULL row per
-- change this migration made (compare this count to how many rows the
-- first query above would have returned BEFORE this migration ran --
-- production: expect 3, matching AssociateProfessor x2 +
-- AssistantProfessor x1).
SELECT COUNT(*) AS data_fix_history_rows
FROM "ResearcherRankHistory"
WHERE "ChangedByUserID" IS NULL AND "EffectiveDate" = CURRENT_DATE;
