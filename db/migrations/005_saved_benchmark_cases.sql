-- =====================================================================
-- Migration 005: saved benchmark cases ("Save to benchmark" button)
-- Run AFTER 001-004. Safe to run more than once.
--
-- One row = one test query saved from an investigation. benchmark/run_benchmark.py
-- (load_cases) reads the active rows next to generated_cases.json, so a saved case
-- is run like every other case. The case_id is built in code: 'SAVED_' + number (SAVED_001).
--
-- Only local / demo runs can read this table. The GitHub Actions gate has no database,
-- so it runs on generated_cases.json only.
-- =====================================================================

CREATE TABLE IF NOT EXISTS bronze.saved_benchmark_cases (
    saved_case_id  INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sql_text       TEXT         NOT NULL,                  -- the saved test query
    sql_hash       VARCHAR(64)  NOT NULL,                  -- sha256 of the normalised SQL (blocks duplicates)
    bug_type       VARCHAR(100) NOT NULL,                  -- one of the 5 taxonomy names
    expected_step  VARCHAR(100) NOT NULL,                  -- e.g. 'step_2' (where ECHO found the bug)
    is_clean       BOOLEAN      NOT NULL DEFAULT FALSE,    -- always FALSE for now: saved cases are bugs
    is_active      BOOLEAN      NOT NULL DEFAULT TRUE,     -- set to FALSE to retire a case without deleting it
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_saved_benchmark_cases_hash UNIQUE (sql_hash)
);

CREATE INDEX IF NOT EXISTS idx_saved_benchmark_cases_active
    ON bronze.saved_benchmark_cases(is_active);
