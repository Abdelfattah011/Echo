"""ECHO benchmark loader: saves one benchmark run into PostgreSQL (schema: bronze).

Same style and same connection settings as loader.py (DATABASE_URL from .env).

Mapping
-------
    benchmark_results.json["summary"], whole dict -> bronze.benchmark_runs    (one row per execution)
    benchmark_results.json["results"]  (list)     -> bronze.benchmark_results (one row per case)

Values are stored as they are (for example bug_type "Clean" keeps its capital C).
Cleaning happens in dbt Silver, not here.

Usage
-----
    python load_benchmark.py check                     # test the connection and the bronze tables
    python load_benchmark.py                           # load benchmark_results.json
    python load_benchmark.py my_results.json           # load any saved benchmark result
    python load_benchmark.py --baseline                # this run is the one saved as baseline.json

From other code (for example the CI step at the end of the benchmark):
    from load_benchmark import load_benchmark
    run_id = load_benchmark(results_dict, is_baseline=False)
"""

import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

from psycopg2.extras import Json

# Reuse loader.py so the connection settings and the NaN/Decimal handling stay identical.
from loader import _json, _number, _row_count, _text, get_connection

FIX_COLUMNS = ["fix_proposed", "fix_status", "fix_passed", "rows_before", "rows_after"]


# --------------------------------------------------------------------------- #
# Connection check
# --------------------------------------------------------------------------- #
def check_connection():
    """Check we can reach the database, that the benchmark tables exist and have the fix columns."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version();")
            print("Connected!", cur.fetchone()[0])
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'bronze' AND table_name LIKE 'benchmark%' ORDER BY table_name;"
            )
            tables = [row[0] for row in cur.fetchall()]
            print("Benchmark tables:", tables)
            if not {"benchmark_runs", "benchmark_results"} <= set(tables):
                print("WARNING: apply 003_bronze_benchmark.sql first.")
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'bronze' AND table_name = 'benchmark_results';"
            )
            existing = {row[0] for row in cur.fetchall()}
            missing = [c for c in FIX_COLUMNS if c not in existing]
            if missing:
                print("WARNING: bronze.benchmark_results has no", missing,
                      "- run the ALTER TABLE from the handoff (Task B).")
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _sql_by_case(path=None):
    path = path or os.path.join(BASE_DIR, "generated_cases.json")
    """case_id -> sql from generated_cases.json. Optional: returns {} if the file is missing."""
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    cases = data.get("cases", data) if isinstance(data, dict) else data
    if isinstance(cases, dict):  # {case_id: {...}}
        return {cid: c.get("sql") for cid, c in cases.items() if isinstance(c, dict)}
    return {c.get("case_id"): c.get("sql") for c in cases if isinstance(c, dict)}


def _bool(value):
    return value if isinstance(value, bool) else None


def _validate(summary, results):
    """Checks from section 7 of the handoff + the uniqueness rule. Raises before touching the database."""
    ids = [r.get("case_id") for r in results if isinstance(r, dict)]
    dupes = sorted({i for i in ids if ids.count(i) > 1}, key=str)
    if dupes:
        raise ValueError(f"Same case_id appears twice in one run: {dupes}")
    if None in ids:
        raise ValueError("A result item has no case_id")
    broken, clean, total = (summary.get(k) for k in ("broken_cases", "clean_cases", "total_cases"))
    if None not in (broken, clean, total) and broken + clean != total:
        raise ValueError("summary: broken_cases + clean_cases != total_cases")
    if total is not None and len(results) != total:
        print(f"WARNING: {len(results)} result items but summary.total_cases = {total}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# The two inserts
# --------------------------------------------------------------------------- #
def _insert_run(cur, raw, is_baseline, git_commit):
    s = raw.get("summary") or {}
    cur.execute(
        "INSERT INTO bronze.benchmark_runs "
        "(mode, git_commit, is_baseline, total_cases, broken_cases, clean_cases, detected_cases, "
        " failed_cases, detection_rate, right_step_accuracy, right_step_coverage, false_positives, "
        " false_positive_rate, average_execution_time_ms, average_wall_clock_time_ms, "
        " detector_errors, per_type, raw_result) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "RETURNING benchmark_run_id",
        (
            _text(raw.get("mode") or s.get("mode")),
            _text(git_commit),
            bool(is_baseline),
            _row_count(s.get("total_cases")),
            _row_count(s.get("broken_cases")),
            _row_count(s.get("clean_cases")),
            _row_count(s.get("detected_cases")),
            _row_count(s.get("failed_cases")),
            _number(s.get("detection_rate")),
            _number(s.get("right_step_accuracy")),
            _number(s.get("right_step_coverage")),
            _row_count(s.get("false_positives")),
            _number(s.get("false_positive_rate")),
            _number(s.get("average_execution_time_ms")),
            _number(s.get("average_wall_clock_time_ms")),
            _row_count(s.get("detector_errors")),
            _json(s.get("per_type")),
            _json(raw),
        ),
    )
    return cur.fetchone()[0]


def _insert_cases(cur, run_id, results, sql_by_case):
    for item in results:
        if not isinstance(item, dict):
            continue
        cur.execute(
            "INSERT INTO bronze.benchmark_results "
            "(benchmark_run_id, case_id, bug_type, expected_step, is_clean, sql_text, "
            " detected, right_step, false_positive, detected_bug_types, suspicious_steps, "
            " execution_time_ms, wall_clock_ms, detector_times_ms, detector_error_details, "
            " detector_errors, error, "
            " fix_proposed, fix_status, fix_passed, rows_before, rows_after) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                run_id,
                _text(item.get("case_id")),
                _text(item.get("bug_type")),
                _text(item.get("expected_step")),
                _bool(item.get("is_clean")),
                sql_by_case.get(item.get("case_id")),
                _bool(item.get("detected")),
                _bool(item.get("right_step")),
                _bool(item.get("false_positive")),
                _json(item.get("detected_bug_types")),
                _json(item.get("suspicious_steps")),
                _number(item.get("execution_time_ms")),
                _number(item.get("wall_clock_ms")),
                _json(item.get("detector_times_ms")),
                _json(item.get("detector_error_details")),
                _row_count(item.get("detector_errors")),
                _text(item.get("error")),
                # Task B: fix fields. Missing -> NULL (the benchmark sets them for every case).
                _bool(item.get("fix_proposed")),
                _text(item.get("fix_status")),
                _bool(item.get("fix_passed")),
                _row_count(item.get("rows_before")),
                _row_count(item.get("rows_after")),
            ),
        )


# --------------------------------------------------------------------------- #
# Public function
# --------------------------------------------------------------------------- #
def load_benchmark(raw, is_baseline=False, git_commit=None, cases_path=None):
    """Save one benchmark execution (the dict from benchmark_results.json). Returns benchmark_run_id.

    Every call creates a NEW run row (old rows are never updated).
    All-or-nothing: if anything fails, nothing is saved.
    """
    if not isinstance(raw, dict):
        raise TypeError("raw must be a dict (the content of benchmark_results.json)")
    summary = raw.get("summary") or {}
    results = raw.get("results") or []
    _validate(summary, results)
    git_commit = git_commit or os.getenv("GITHUB_SHA") or None  # in CI the commit SHA; else NULL

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            run_id = _insert_run(cur, raw, is_baseline, git_commit)
            _insert_cases(cur, run_id, results, _sql_by_case(cases_path))
        conn.commit()
        return run_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    arg = args[0] if args else os.path.join(BASE_DIR, "benchmark_results.json")
    if arg == "check":
        check_connection()
    else:
        with open(arg, encoding="utf-8") as f:
            run_id = load_benchmark(json.load(f), is_baseline="--baseline" in flags)
        print("Loaded benchmark run", run_id)
