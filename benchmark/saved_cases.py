"""Saved benchmark cases: the "Save to benchmark" button.

Put this file in benchmark/ (next to run_benchmark.py).

Two public functions:

    save_to_benchmark(sql)             -> used by POST /save-benchmark in main.py
    load_saved_cases(valid_bug_types)  -> used by load_cases() in run_benchmark.py

How a saved case is made
------------------------
ECHO analyses the SQL on a copy of the BENCHMARK database (not the demo sandbox), so the
case is only saved if it really works there. The bug ECHO finds gives the case its
bug_type and expected_step. Nothing is saved when ECHO finds no benchmark bug, when the
query fails on the benchmark data, or when the same SQL is already a case.

Safe in CI: load_saved_cases() returns [] when there is no DATABASE_URL, no psycopg2 or
no table. It never raises, so the quality gate cannot break because of it.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger("echo.benchmark.saved")

CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}
TABLE = "bronze.saved_benchmark_cases"


class SavedCasesUnavailable(RuntimeError):
    """The database or the benchmark data is not reachable (the API answers 503)."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def normalize_sql(sql):
    """Whitespace collapsed and trailing ';' removed, so the same query always gets the same hash."""
    text = re.sub(r"\s+", " ", str(sql or "")).strip()
    return text.rstrip(";").strip()


def sql_hash(sql):
    return hashlib.sha256(normalize_sql(sql).encode("utf-8")).hexdigest()


def case_id_for(saved_case_id):
    return f"SAVED_{int(saved_case_id):03d}"


def _connect(timeout=3):
    try:
        from dotenv import load_dotenv  # same .env file that loader.py reads

        load_dotenv()
    except ImportError:
        pass
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SavedCasesUnavailable("DATABASE_URL is not set")
    try:
        import psycopg2  # lazy: CI does not need it

        return psycopg2.connect(url, connect_timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - missing package, wrong password, server down ...
        raise SavedCasesUnavailable(f"cannot connect to the database ({type(exc).__name__})") from exc


def _seeded_hashes(cases_file):
    """sql hash -> case_id for the cases in generated_cases.json (to refuse copies of them)."""
    try:
        with Path(cases_file).open("r", encoding="utf-8") as f:
            cases = json.load(f)
    except (OSError, ValueError):
        return {}
    return {
        sql_hash(c["sql"]): c.get("case_id")
        for c in cases
        if isinstance(c, dict) and c.get("sql")
    }


# --------------------------------------------------------------------------- #
# Read: used by run_benchmark.load_cases()
# --------------------------------------------------------------------------- #
def load_saved_cases(valid_bug_types):
    """Active saved cases as benchmark case dicts. Never raises: any problem returns []."""
    try:
        conn = _connect()
    except SavedCasesUnavailable as exc:
        logger.info("Saved cases skipped (%s).", exc)
        return []

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT saved_case_id, bug_type, expected_step, sql_text "
                f"FROM {TABLE} WHERE is_active ORDER BY saved_case_id"
            )
            rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001 - for example the table does not exist yet
        logger.warning("Saved cases skipped (cannot read %s: %s).", TABLE, exc)
        return []
    finally:
        conn.close()

    cases = []
    for saved_id, bug_type, expected_step, sql in rows:
        case_id = case_id_for(saved_id)
        # One bad row must never stop the whole benchmark (load_cases raises on unknown types).
        if bug_type not in valid_bug_types or not expected_step or not (sql or "").strip():
            logger.warning("Saved case %s skipped: invalid bug_type, step or SQL.", case_id)
            continue
        cases.append({
            "case_id": case_id,
            "bug_type": bug_type,
            "expected_step": expected_step,
            "sql": sql,
            "is_clean": False,
        })
    return cases


# --------------------------------------------------------------------------- #
# Write: used by POST /save-benchmark
# --------------------------------------------------------------------------- #
def _find_bug(sql, database_file, runner_class, accepted):
    """Run ECHO on a copy of the benchmark database. Returns (bug, category, error)."""
    import duckdb  # lazy

    with tempfile.TemporaryDirectory(prefix="echo_save_") as temp_dir:
        case_db = Path(temp_dir) / "case.duckdb"
        shutil.copy2(database_file, case_db)
        connection = duckdb.connect(str(case_db))
        try:
            engine = runner_class(connection, collect_column_metrics=False)
            analysis = engine.analyze_sql(sql)
        except Exception as exc:  # noqa: BLE001
            return None, None, f"ECHO could not analyse this query on the benchmark data ({type(exc).__name__})."
        finally:
            connection.close()

    candidates = []
    for bug in analysis.get("detected_bugs", []) or []:
        label = bug.get("bug_type")
        category = next((name for name, labels in accepted.items() if label in labels), None)
        if category and bug.get("suspicious_step_id"):
            rank = CONFIDENCE_RANK.get(str(bug.get("confidence") or "").lower(), 0)
            candidates.append((rank, bug, category))
    if not candidates:
        return None, None, "ECHO found none of the 5 benchmark bug types in this query on the benchmark data."

    candidates.sort(key=lambda item: -item[0])  # best confidence first; ties keep ECHO's order
    _, bug, category = candidates[0]
    return bug, category, None


def save_to_benchmark(sql, database_file=None):
    """Turn one investigated query into a permanent benchmark case.

    Returns a dict: {"status": "saved" | "duplicate" | "rejected", "case_id", "bug_type",
    "expected_step", "message"}. Raises SavedCasesUnavailable when the database is down.
    """
    # Lazy imports: run_benchmark imports this module, so importing it at the top would loop.
    from benchmark.run_benchmark import ACCEPTED_BUG_TYPES, CASES_FILE, DATABASE_FILE
    from Engine.runner.runner import EchoEngineRunner

    def result(status, message, case_id=None, bug_type=None, expected_step=None):
        return {"status": status, "message": message, "case_id": case_id,
                "bug_type": bug_type, "expected_step": expected_step}

    sql = (sql or "").strip()
    if not sql:
        return result("rejected", "The SQL is empty.")

    database_file = Path(database_file or DATABASE_FILE)
    if not database_file.exists():
        raise SavedCasesUnavailable(f"benchmark database not found: {database_file.name}")

    digest = sql_hash(sql)
    seeded = _seeded_hashes(CASES_FILE)
    if digest in seeded:
        return result("duplicate", f"This query is already benchmark case {seeded[digest]}.", seeded[digest])

    bug, category, error = _find_bug(sql, database_file, EchoEngineRunner, ACCEPTED_BUG_TYPES)
    if error:
        return result("rejected", error)
    expected_step = bug["suspicious_step_id"]

    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {TABLE} (sql_text, sql_hash, bug_type, expected_step) "
                f"VALUES (%s, %s, %s, %s) ON CONFLICT (sql_hash) DO NOTHING RETURNING saved_case_id",
                (sql, digest, category, expected_step),
            )
            row = cur.fetchone()
            if row is None:  # same SQL saved before
                cur.execute(f"SELECT saved_case_id FROM {TABLE} WHERE sql_hash = %s", (digest,))
                existing = case_id_for(cur.fetchone()[0])
                conn.commit()
                return result("duplicate", f"This query is already saved as {existing}.", existing, category, expected_step)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    case_id = case_id_for(row[0])
    return result("saved", f"Saved as {case_id}: {category} at {expected_step}.", case_id, category, expected_step)
