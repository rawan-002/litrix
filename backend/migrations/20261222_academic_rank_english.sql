-- Academic ranks stored in English (2026-12-22).
--
-- The canonical stored label is English again ("Professor", "Associate
-- Professor", "Assistant Professor", "Lecturer", "Teaching Assistant" --
-- backend/academic_rank.py CANONICAL_RANK_LABELS, same key set as
-- _rank_labels below). This converts the Arabic labels, and any leftover
-- alias such as "AssistantProfessor", in "Researcher" and
-- "RegistrationRequest".
--
-- A value that is not a recognized rank is left exactly as it is; the
-- _verify file lists those.
--
-- Also removes from "ResearcherRankHistory" the rows that
-- 20261221b_normalize_academic_rank_labels.sql logged (ChangedByUserID NULL)
-- when it only changed the SPELLING of a rank -- they are not promotions.
-- Rows written by an admin are never touched. This migration does not log
-- itself as history.
--
-- Everything changed or removed is backed up first; the _rollback file
-- restores from these two tables:
--   "AcademicRankBackup20261222"   one row per changed rank
--   "RankHistoryBackup20261222"    full copy of each removed history row
--
-- Requires 20261221_researcher_rank_history.sql. One transaction.
-- Idempotent: a second run finds nothing to change and leaves the backups
-- as they are.
BEGIN;

CREATE TABLE IF NOT EXISTS "AcademicRankBackup20261222" (
    "SourceTable" VARCHAR(30)  NOT NULL,   -- 'Researcher' | 'RegistrationRequest'
    "RowID"       INTEGER      NOT NULL,   -- UserID | RequestID
    "OldRank"     VARCHAR(100) NOT NULL,
    "NewRank"     VARCHAR(100) NOT NULL,
    "BackedUpAt"  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY ("SourceTable", "RowID")
);

CREATE TABLE IF NOT EXISTS "RankHistoryBackup20261222" (
    "HistoryID"       INTEGER PRIMARY KEY,
    "TenantID"        INTEGER,
    "UserID"          INTEGER      NOT NULL,
    "OldRank"         VARCHAR(100),
    "NewRank"         VARCHAR(100) NOT NULL,
    "EffectiveDate"   DATE         NOT NULL,
    "ChangedByUserID" INTEGER,
    "ChangedAt"       TIMESTAMPTZ  NOT NULL,
    "BackedUpAt"      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- key = the rank lower-cased with all whitespace removed, the same
-- transform as academic_rank.normalize_rank_key().
CREATE TEMP TABLE _rank_labels (key TEXT PRIMARY KEY, label TEXT NOT NULL) ON COMMIT DROP;
INSERT INTO _rank_labels (key, label) VALUES
    ('أستاذ',              'Professor'),
    ('أستاذمشارك',         'Associate Professor'),
    ('أستاذمساعد',         'Assistant Professor'),
    ('محاضر',              'Lecturer'),
    ('معيد',               'Teaching Assistant'),
    ('professor',          'Professor'),
    ('associateprofessor', 'Associate Professor'),
    ('assistantprofessor', 'Assistant Professor'),
    ('lecturer',           'Lecturer'),
    ('teachingassistant',  'Teaching Assistant'),
    ('demonstrator',       'Teaching Assistant');

-- 1. Every recognized rank that is not already the canonical label.
CREATE TEMP TABLE _rank_changes ON COMMIT DROP AS
SELECT 'Researcher'::text AS source_table, r."UserID" AS row_id, r."AcademicRank" AS old_rank, l.label AS new_rank
FROM "Researcher" r
JOIN _rank_labels l ON l.key = regexp_replace(lower(r."AcademicRank"), '\s+', '', 'g')
WHERE r."AcademicRank" <> l.label
UNION ALL
SELECT 'RegistrationRequest', q."RequestID", q."AcademicRank", l.label
FROM "RegistrationRequest" q
JOIN _rank_labels l ON l.key = regexp_replace(lower(q."AcademicRank"), '\s+', '', 'g')
WHERE q."AcademicRank" <> l.label;

INSERT INTO "AcademicRankBackup20261222" ("SourceTable", "RowID", "OldRank", "NewRank")
SELECT source_table, row_id, old_rank, new_rank FROM _rank_changes
ON CONFLICT ("SourceTable", "RowID") DO UPDATE
    SET "OldRank" = EXCLUDED."OldRank", "NewRank" = EXCLUDED."NewRank", "BackedUpAt" = now();

UPDATE "Researcher" r
SET "AcademicRank" = c.new_rank
FROM _rank_changes c
WHERE c.source_table = 'Researcher' AND r."UserID" = c.row_id AND r."AcademicRank" = c.old_rank;

UPDATE "RegistrationRequest" q
SET "AcademicRank" = c.new_rank
FROM _rank_changes c
WHERE c.source_table = 'RegistrationRequest' AND q."RequestID" = c.row_id AND q."AcademicRank" = c.old_rank;

-- 2. Spelling-only history rows written by the earlier data fix.
CREATE TEMP TABLE _history_removals ON COMMIT DROP AS
SELECT h."HistoryID"
FROM "ResearcherRankHistory" h
JOIN _rank_labels o ON o.key = regexp_replace(lower(h."OldRank"), '\s+', '', 'g')
JOIN _rank_labels n ON n.key = regexp_replace(lower(h."NewRank"), '\s+', '', 'g')
WHERE h."ChangedByUserID" IS NULL
  AND o.label = n.label
  AND h."OldRank" <> h."NewRank";

INSERT INTO "RankHistoryBackup20261222"
    ("HistoryID", "TenantID", "UserID", "OldRank", "NewRank", "EffectiveDate", "ChangedByUserID", "ChangedAt")
SELECT h."HistoryID", h."TenantID", h."UserID", h."OldRank", h."NewRank",
       h."EffectiveDate", h."ChangedByUserID", h."ChangedAt"
FROM "ResearcherRankHistory" h
JOIN _history_removals d ON d."HistoryID" = h."HistoryID"
ON CONFLICT ("HistoryID") DO NOTHING;

DELETE FROM "ResearcherRankHistory" h
USING _history_removals d
WHERE h."HistoryID" = d."HistoryID";

COMMIT;
