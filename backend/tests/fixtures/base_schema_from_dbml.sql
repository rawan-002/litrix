-- ============================================================================
-- base_schema_from_dbml.sql
--
-- Base DDL for the Multi-Tenant integration test database (litrix_mt_test).
-- Translated literally from backend/litrix_schema.dbml ("Auto-generated from
-- the live Neon PostgreSQL schema. Domain tables only.") - NOT hand-written,
-- NOT copied from any production dump.
--
-- Scope (revised after the migration-conflict review):
--   * This file now holds ONLY the 16 tables that NO migration file in
--     backend/analytics/migrations/ or backend/migrations/ ever creates
--     (checked directly against their content - zero CREATE TABLE for any
--     of these 16 anywhere in either directory):
--       Users, College, Department, Researcher, Works_In, Journals,
--       JournalRankings, ISSN_Mapping, ResearchPaper, Authors,
--       ExternalAuthors, Citations, CitationsHistory, PaperKeywords,
--       Keywords, Scimago_Staging.
--   * The other 16 DBML tables (Tenant, Role, Permission, RolePermission,
--     EmailVerification, RegistrationRequest, Notification, AuditLog,
--     RefreshToken, SyncJob, Invitation, ReportCampaign, ReportSubmission,
--     ReportPaperDecision, ScheduledNotification, AuthorReviewQueue) and
--     MergeApproval (not in DBML at all) are deliberately NOT here - they
--     have a complete, authoritative CREATE TABLE IF NOT EXISTS of their
--     own in sprint1/sprint2/sprint6/sprint7/sprint8/sprint11. Duplicating
--     them here would make their own CREATE TABLE IF NOT EXISTS a silent
--     no-op later, permanently losing the SERIAL/DEFAULT/UNIQUE/CHECK that
--     are inline in those statements. They run on their own, after this file.
--   * Only what the DBML states is represented for the 16 tables that stay:
--     table/column names, types, PRIMARY KEY, FOREIGN KEY, the UNIQUE/INDEX
--     entries inside each table's "indexes { }" block, and NOT NULL where
--     [not null] is present.
--   * NO DEFAULT values, NO SERIAL/auto-increment anywhere - DBML documents
--     neither for any of these 16 tables, so none are invented.
--   * The 11 columns added later by dated migrations (ResearchPaper x8,
--     Researcher x1, Users x2) are intentionally NOT added here - each is
--     an `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` in its own migration,
--     which will add them cleanly once these tables exist.
--   * CHECK constraints, triggers, views, and the pg_trgm extension are
--     intentionally NOT included here - they live in later migration files.
--
-- KNOWN DANGLING-FK NOTE (surfaced by this edit, not resolved by it):
--   Users.TenantID, Users.RoleID, Department.TenantID and
--   ResearchPaper.TenantID are REAL columns per the DBML (kept below), but
--   their FK targets ("Tenant", "Role") are two of the 16 tables removed
--   from this file - they do not exist yet when this file runs. The
--   REFERENCES clause on these 4 columns has been dropped (column kept,
--   FK dropped) so this file does not fail or reference an undefined
--   table. Whether/how to re-attach these 4 FK constraints after sprint1
--   creates Tenant/Role is an open decision, not resolved here.
-- ============================================================================


-- ---------------------------------------------------------------------------
-- Tier 0 - no outgoing FK
-- ---------------------------------------------------------------------------

CREATE TABLE "Journals" (
    "JournalID"       SERIAL PRIMARY KEY,
    "JournalName"     VARCHAR(500) NOT NULL,
    "ISSN_Print"      VARCHAR(20),
    "ISSN_Online"     VARCHAR(20),
    "Publisher"       VARCHAR(255),
    "VenueType"       VARCHAR(20),
    "NormalizedName"  TEXT
);

CREATE TABLE "Keywords" (
    "KeywordID"     SERIAL PRIMARY KEY,
    "KeywordLabel"  VARCHAR(100)
);

-- Pure SCImago import staging table in the DBML ("domain tables only").
-- No [pk] tag and no Ref: lines for it anywhere in the source - included
-- here only for completeness with the DBML, not used by tenant isolation
-- logic.
CREATE TABLE "Scimago_Staging" (
    "Rank"                  TEXT,
    "Sourceid"              TEXT,
    "Title"                 TEXT,
    "Type"                  TEXT,
    "Issn"                  TEXT,
    "Publisher"             TEXT,
    "Open Access"           TEXT,
    "Open Access Diamond"   TEXT,
    "SJR"                   TEXT,
    "SJR Best Quartile"     TEXT,
    "H index"               TEXT,
    "Total Docs"            TEXT,
    "Total Docs 3years"     TEXT,
    "Total Refs"            TEXT,
    "Total Citations"       TEXT,
    "Citable Docs"          TEXT,
    "Cites per Doc"         TEXT,
    "Ref per Doc"           TEXT,
    "FemalePercent"         TEXT,
    "Overton"               TEXT,
    "Country"               TEXT,
    "Region"                TEXT,
    "Publisher1"            TEXT,
    "Coverage"              TEXT,
    "Categories"            TEXT,
    "Areas"                 TEXT
);


-- ---------------------------------------------------------------------------
-- Tier 1
-- ---------------------------------------------------------------------------

-- TenantID/RoleID: columns kept per DBML, REFERENCES dropped - see the
-- KNOWN DANGLING-FK NOTE above ("Tenant"/"Role" are not in this file).
CREATE TABLE "Users" (
    "UserID"         SERIAL PRIMARY KEY,
    "FirstName"      VARCHAR(100) NOT NULL,
    "MiddleName"     VARCHAR(100),
    "LastName"       VARCHAR(100) NOT NULL,
    "FullName_Ar"    VARCHAR(255),
    "Email"          VARCHAR(255),
    "UserType"       VARCHAR(50) NOT NULL,
    "AccountStatus"  VARCHAR(50),
    "CreatedAt"      TIMESTAMPTZ,
    "Litrix_ID"      VARCHAR(20) NOT NULL,
    "Scholar_ID"     VARCHAR(50),
    "ORCID"          VARCHAR(19),
    "TenantID"       INTEGER,
    "RoleID"         INTEGER,
    "EmailVerified"  BOOLEAN,
    "PasswordHash"   VARCHAR(255),
    "IsActive"       BOOLEAN,
    "LastLoginAt"    TIMESTAMPTZ,
    "Orcid_ID"       VARCHAR(64),
    "Scopus_ID"      VARCHAR(64),
    "WosResearcherID" VARCHAR(20),
    CONSTRAINT "chk_users_wosresearcherid" CHECK ("WosResearcherID" ~ '^[A-Z]{1,3}-[0-9]{4}-[0-9]{4}$'),
    CONSTRAINT "uq_users_tenant_wosresearcherid" UNIQUE ("TenantID", "WosResearcherID")
);


-- ---------------------------------------------------------------------------
-- Tier 2
-- ---------------------------------------------------------------------------

CREATE TABLE "College" (
    "CollegeID"    SERIAL PRIMARY KEY,
    "CollegeName"  VARCHAR(255) NOT NULL,
    "DeanID"       INTEGER REFERENCES "Users"("UserID")
);


-- ---------------------------------------------------------------------------
-- Tier 3
-- ---------------------------------------------------------------------------

-- TenantID: column kept per DBML, REFERENCES dropped - see the KNOWN
-- DANGLING-FK NOTE above ("Tenant" is not in this file).
CREATE TABLE "Department" (
    "DepartmentID"    SERIAL PRIMARY KEY,
    "DepartmentName"  VARCHAR(255) NOT NULL,
    "CollegeID"       INTEGER REFERENCES "College"("CollegeID"),
    "HeadID"          INTEGER REFERENCES "Users"("UserID"),
    "TenantID"        INTEGER
);


-- ---------------------------------------------------------------------------
-- Tier 4
-- ---------------------------------------------------------------------------

CREATE TABLE "Researcher" (
    "UserID"                      INTEGER PRIMARY KEY REFERENCES "Users"("UserID"),
    "Specialization"               VARCHAR(255),
    "AcademicRank"                 VARCHAR(100),
    "GoogleScholar_URL"            TEXT,
    "Scopus_ID"                    VARCHAR(100),
    "ResearchGate_URL"             TEXT,
    "ORCID_ID"                     VARCHAR(100),
    "H_Index"                      INTEGER,
    "IsSurveyCompleted"            BOOLEAN,
    "OpenAlex_AuthorID"            VARCHAR(50),
    "LastSyncedAt"                 TIMESTAMPTZ,
    "CitationsByYear"              JSONB,
    "ResearchInterests"            JSONB,
    "ResearchInterestsUpdatedAt"   TIMESTAMPTZ
);


-- ---------------------------------------------------------------------------
-- Tier 5
-- ---------------------------------------------------------------------------

-- Works_In.UserID references Researcher.UserID in the DBML (Ref:
-- "Works_In"."UserID" > "Researcher"."UserID"), NOT Users directly.
CREATE TABLE "Works_In" (
    "UserID"              INTEGER NOT NULL REFERENCES "Researcher"("UserID"),
    "DepartmentID"        INTEGER NOT NULL REFERENCES "Department"("DepartmentID"),
    "Role_Position"       VARCHAR(100),
    "StartDate"           DATE NOT NULL,
    "EndDate"             DATE,
    "IsCurrentPosition"   BOOLEAN,
    PRIMARY KEY ("UserID", "DepartmentID", "StartDate")
);


-- ---------------------------------------------------------------------------
-- Tier 6
-- ---------------------------------------------------------------------------

CREATE TABLE "JournalRankings" (
    "RankingID"       SERIAL PRIMARY KEY,
    "JournalID"       INTEGER REFERENCES "Journals"("JournalID"),
    "RankingYear"     INTEGER,
    "Source"          VARCHAR(50),
    "Quartile"        VARCHAR(5),
    "ImpactFactor"    DOUBLE PRECISION,
    "Issn"            VARCHAR(20),
    "Category"        TEXT,
    "NormalizedName"  TEXT
);


-- ---------------------------------------------------------------------------
-- Tier 7
-- ---------------------------------------------------------------------------

CREATE TABLE "ISSN_Mapping" (
    "ISSN"       TEXT PRIMARY KEY,
    "RankingID"  INTEGER REFERENCES "JournalRankings"("RankingID")
);


-- ---------------------------------------------------------------------------
-- Tier 8
-- ---------------------------------------------------------------------------

-- TenantID: column kept per DBML, REFERENCES dropped - see the KNOWN
-- DANGLING-FK NOTE above ("Tenant" is not in this file).
CREATE TABLE "ResearchPaper" (
    "PaperID"               SERIAL PRIMARY KEY,
    "JournalID"             INTEGER REFERENCES "Journals"("JournalID"),
    "Title"                 TEXT NOT NULL,
    "Title_En"              TEXT,
    "Abstract"              TEXT,
    "Abstract_En"           TEXT,
    "Language"              VARCHAR(10),
    "DOI"                   VARCHAR(100),
    "PubYear"               INTEGER,
    "Volume"                VARCHAR(50),
    "Issue"                 VARCHAR(50),
    "Pages"                 VARCHAR(100),
    "IsVerified"            BOOLEAN,
    "ScrapedAt"             TIMESTAMPTZ,
    "Source"                VARCHAR(100),
    "RawData_Log"           JSONB,
    "SearchVector_En"       TSVECTOR,
    "SearchVector_Ar"       TSVECTOR,
    "NormalizedTitle"       TEXT,
    "Indexing"              VARCHAR(50),
    "CitationsByYear"       JSONB,
    "TenantID"              INTEGER,
    "AffiliationVerified"   BOOLEAN,
    "VerificationSource"    VARCHAR(20),
    "VerifiedAt"            TIMESTAMP,
    "VerificationDetails"   JSONB
);

-- Indexes/unique constraints documented explicitly in the DBML's
-- "indexes { }" block for ResearchPaper, including the two partial-unique
-- notes given verbatim in the source. These are ResearchPaper's own
-- structural indexes (not Tenant-FK-dependent), unaffected by the
-- dangling-FK note above.
CREATE UNIQUE INDEX "uq_paper_doi" ON "ResearchPaper" ("DOI") WHERE "DOI" IS NOT NULL;
CREATE UNIQUE INDEX "uq_paper_normalized_title" ON "ResearchPaper" ("NormalizedTitle") WHERE "NormalizedTitle" IS NOT NULL;
CREATE UNIQUE INDEX "researchpaper_title_unique" ON "ResearchPaper" ("Title");
CREATE INDEX "ix_researchpaper_journal" ON "ResearchPaper" ("JournalID");
CREATE INDEX "idx_paper_tenant" ON "ResearchPaper" ("TenantID");
CREATE INDEX "ix_research_paper_indexing" ON "ResearchPaper" ("Indexing");
CREATE INDEX "idx_paper_affiliation_verified" ON "ResearchPaper" ("AffiliationVerified");


-- ---------------------------------------------------------------------------
-- Tier 9
-- ---------------------------------------------------------------------------

CREATE TABLE "Authors" (
    "UserID"                    INTEGER REFERENCES "Users"("UserID"),
    "PaperID"                   INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "AuthorOrder"                INTEGER,
    "IsCorrespondingAuthor"      BOOLEAN,
    "MappingConfidence"          DOUBLE PRECISION,
    "MappingCriteria"            VARCHAR(255),
    -- SERIAL, not plain INTEGER, as the rest of this file's "no DEFAULT/
    -- SERIAL anywhere -- DBML documents neither" rule would otherwise give
    -- it: confirmed via backend/tools/dedup_papers.py's authors_columns()
    -- (deliberately excludes "AuthorLinkID" from merge_group()'s own
    -- Authors-copy INSERT column list so each copied row gets a fresh,
    -- server-generated id rather than colliding with the source row's own)
    -- that production's real AuthorLinkID is server-generated. Phase 5B
    -- deep review (2026-11-13) found this column's missing default made
    -- every real-PostgreSQL merge-execution integration test fail with a
    -- NOT NULL violation the moment merge_group() ran -- a test-fixture
    -- gap, not a production code bug.
    "AuthorLinkID"               SERIAL PRIMARY KEY,
    "AuthorNameRaw"              TEXT,
    "Is_Verified"                BOOLEAN
);
CREATE INDEX "ix_authors_paper" ON "Authors" ("PaperID");
CREATE UNIQUE INDEX "uq_authors_user_paper" ON "Authors" ("UserID", "PaperID");

CREATE TABLE "ExternalAuthors" (
    "ExtAuthorID"  SERIAL PRIMARY KEY,
    "FullName"     VARCHAR(255),
    "Affiliation"  VARCHAR(255),
    "PaperID"      INTEGER REFERENCES "ResearchPaper"("PaperID")
);

CREATE TABLE "Citations" (
    "PaperID"         INTEGER PRIMARY KEY REFERENCES "ResearchPaper"("PaperID"),
    "CitationsCount"  INTEGER,
    "CitesPerYear"    DOUBLE PRECISION,
    "LastUpdate"      TIMESTAMPTZ
);

CREATE TABLE "CitationsHistory" (
    "HistoryID"    SERIAL PRIMARY KEY,
    "PaperID"      INTEGER REFERENCES "ResearchPaper"("PaperID"),
    "Count"        INTEGER,
    "CaptureDate"  DATE
);

CREATE TABLE "PaperKeywords" (
    "PaperID"    INTEGER NOT NULL REFERENCES "ResearchPaper"("PaperID"),
    "KeywordID"  INTEGER NOT NULL REFERENCES "Keywords"("KeywordID"),
    PRIMARY KEY ("PaperID", "KeywordID")
);


-- ---------------------------------------------------------------------------
-- Addendum (2026-12-13): production constraints the DBML doesn't document
-- ---------------------------------------------------------------------------
-- litrix_schema.dbml has no "indexes { }" entry for any of the constraints
-- below, so the literal DBML translations above (the CREATE TABLE
-- statements for "JournalRankings" and "Journals") omit them. Confirmed
-- directly against a real production constraints/indexes dump taken
-- 2026-12-13 (backend/reports/prod_constraints_dump_2026-12-13_output.txt,
-- not committed -- read it, don't stage it). Added here, as their own
-- statements, rather than folded into the CREATE TABLE statements above,
-- to keep those statements a literal, unmodified DBML translation per this
-- file's own stated scope.
--
-- unique_rank_issn: first found 2026-12-13 from the UniqueViolation
-- production raised applying a real import_scimago_rankings.py batch:
-- `duplicate key value violates unique constraint "unique_rank_issn" Key
-- ("Issn")=(23065354)`. That gap is exactly why litrix_mt_test let
-- import_scimago_rankings.py assume one Issn value could back more than
-- one "JournalRankings" row, a bug this constraint catches.
ALTER TABLE "JournalRankings" ADD CONSTRAINT "unique_rank_issn" UNIQUE ("Issn");

-- unique_journal_year: ONE "JournalRankings" row per (JournalID,
-- RankingYear), REGARDLESS of Source -- a SCImago import can never add its
-- own row for a (JournalID, RankingYear) slot some other Source (Scopus,
-- or the mislabeled lowercase 'scimago') already occupies without first
-- freeing that slot (see apply_archive_non_scimago_rankings.py and the
-- 2026-12-13 release-order correction in reports/quartile_policy_release_plan.md).
-- This gap is exactly why litrix_mt_test let import_scimago_rankings.py's
-- --apply pre-check assume a (JournalID, RankingYear) slot was free just
-- because no SCImago row held it yet.
ALTER TABLE "JournalRankings" ADD CONSTRAINT "unique_journal_year" UNIQUE ("JournalID", "RankingYear");

-- journals_name_unique / unique_issn: ONE "Journals" row per JournalName,
-- and one per ISSN_Print (NULLs excepted, as always under a plain UNIQUE
-- constraint) -- relevant to apply_journal_rename_in_place.py, which
-- writes "JournalName"/"ISSN_Print" directly.
ALTER TABLE "Journals" ADD CONSTRAINT "journals_name_unique" UNIQUE ("JournalName");
ALTER TABLE "Journals" ADD CONSTRAINT "unique_issn" UNIQUE ("ISSN_Print");
