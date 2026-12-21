-- One-time data fix (2026-12-21): normalize existing English
-- Researcher."AcademicRank" values to the canonical Arabic labels
-- backend/academic_rank.py treats as canonical (production has
-- AssociateProfessor x2 and AssistantProfessor x1 -- found by manual
-- review, not hardcoded here: this matches ANY row whose rank is a
-- recognized English alias, space/casing-insensitive, the exact same
-- normalization academic_rank.normalize_rank_key() applies).
--
-- MUST run after 20261221_researcher_rank_history.sql (hence the "b"
-- suffix, same same-day-ordering convention as
-- 20261205b_department_attribution_year_rule.sql) -- this migration logs
-- every change it makes into that table, ChangedByUserID NULL (no admin/
-- request behind a one-time data migration), EffectiveDate = the date
-- this migration runs (CURRENT_DATE).
--
-- Idempotent on re-run: the WHERE clause only matches rows still holding
-- a recognized ENGLISH alias; once normalized to Arabic, a second run
-- finds zero matching rows (no special dedup bookkeeping needed).
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.tables WHERE table_name = 'ResearcherRankHistory'
    ) THEN
        RAISE EXCEPTION
            '"ResearcherRankHistory" does not exist -- apply 20261221_researcher_rank_history.sql first';
    END IF;
END $$;

CREATE TEMP TABLE _rank_fix_batch ON COMMIT DROP AS
SELECT r."UserID", u."TenantID", r."AcademicRank" AS "OldRank",
       CASE regexp_replace(lower(trim(r."AcademicRank")), '\s+', '', 'g')
           WHEN 'professor' THEN 'أستاذ'
           WHEN 'associateprofessor' THEN 'أستاذ مشارك'
           WHEN 'assistantprofessor' THEN 'أستاذ مساعد'
           WHEN 'lecturer' THEN 'محاضر'
           WHEN 'teachingassistant' THEN 'معيد'
           WHEN 'demonstrator' THEN 'معيد'
       END AS "NewRank"
FROM "Researcher" r
JOIN "Users" u ON u."UserID" = r."UserID"
WHERE regexp_replace(lower(trim(r."AcademicRank")), '\s+', '', 'g') IN (
    'professor', 'associateprofessor', 'assistantprofessor',
    'lecturer', 'teachingassistant', 'demonstrator'
);

UPDATE "Researcher" r
SET "AcademicRank" = b."NewRank"
FROM _rank_fix_batch b
WHERE r."UserID" = b."UserID";

INSERT INTO "ResearcherRankHistory"
    ("TenantID", "UserID", "OldRank", "NewRank", "EffectiveDate", "ChangedByUserID")
SELECT "TenantID", "UserID", "OldRank", "NewRank", CURRENT_DATE, NULL
FROM _rank_fix_batch;

COMMIT;
