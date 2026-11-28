"""Name-invariance test for the ECHO detector.

Goal: prove that detection depends on the *structure* of the query and the
data, not on table/column names or on one particular set of random values.

How it works:
1. Build a source database: a copy of the benchmark DB, or a fresh one
   generated with --data-seed (different random 'orders' data).
2. Copy it and rename every table and column to random names.
3. Rewrite every benchmark SQL query with the same mapping, and re-derive
   expected_step from the parser.
4. Run all cases on both databases and compare the findings.

Any difference means the detector (or parser) depends on names/data
values it should not depend on.

Usage:
    python -m benchmark.name_invariance_test
    python -m benchmark.name_invariance_test --seed 7 --data-seed 0.9
    python -m benchmark.name_invariance_test --keep-id-suffix
"""

import argparse
import json
import logging
import random
import re
import shutil
import string
import sys
import tempfile
from pathlib import Path

import duckdb


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("echo.name_invariance")

# Splitting on this keeps quoted string literals at odd indexes, so that
# values such as 'Completed' are never touched by the renaming.
LITERAL_RE = re.compile(r"('(?:[^']|'')*')")


# ---------------------------------------------------------
# Renaming helpers
# ---------------------------------------------------------

def read_schema(conn):
    """Return [(table, column), ...] for all tables in the main schema."""
    return conn.execute(
        """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = 'main'
        ORDER BY table_name, ordinal_position
        """
    ).fetchall()


def build_mapping(tables, columns, rng, keep_id_suffix):
    """Create unique random names for every table and column."""
    used = set(tables) | set(columns)

    def fresh(prefix, suffix=""):
        while True:
            token = "".join(
                rng.choices(string.ascii_lowercase + string.digits, k=6)
            )
            name = f"{prefix}_{token}{suffix}"
            if name not in used:
                used.add(name)
                return name

    table_map = {table: fresh("tbl") for table in sorted(tables)}
    column_map = {
        column: fresh(
            "col",
            "_id" if keep_id_suffix and column.endswith("_id") else "",
        )
        for column in sorted(columns)
    }

    overlap = set(table_map) & set(column_map)
    if overlap:
        raise ValueError(
            f"Names used both as table and column: {sorted(overlap)}"
        )

    return table_map, column_map


def rewrite_sql(sql, name_map):
    """Rename identifiers outside of string literals (whole words only)."""
    pattern = re.compile(
        r"\b("
        + "|".join(
            re.escape(name)
            for name in sorted(name_map, key=len, reverse=True)
        )
        + r")\b"
    )

    parts = LITERAL_RE.split(sql)
    for index in range(0, len(parts), 2):
        parts[index] = pattern.sub(
            lambda match: name_map[match.group(1)],
            parts[index],
        )

    return "".join(parts)


def rename_database(db_path, schema, table_map, column_map):
    conn = duckdb.connect(str(db_path))
    try:
        for table, column in schema:
            conn.execute(
                f'ALTER TABLE "{table}" '
                f'RENAME COLUMN "{column}" TO "{column_map[column]}"'
            )
        for table, new_table in table_map.items():
            conn.execute(f'ALTER TABLE "{table}" RENAME TO "{new_table}"')
    finally:
        conn.close()


def remap_expected_step(case, new_sql):
    """Find the same step (by position) in the parse of the renamed SQL."""
    if case.get("is_clean", False):
        return None

    from Engine.parser.parser import parse_sql_to_steps

    old_steps = parse_sql_to_steps(case["sql"])
    new_steps = parse_sql_to_steps(new_sql)

    old_ids = [step.get("step_id") for step in old_steps]
    if case["expected_step"] not in old_ids:
        raise ValueError(
            f"{case['case_id']}: expected_step not found in parsed steps."
        )

    position = old_ids.index(case["expected_step"])

    if (
        len(old_steps) != len(new_steps)
        or old_steps[position].get("step_type")
        != new_steps[position].get("step_type")
    ):
        raise ValueError(
            f"{case['case_id']}: parser output changed shape after "
            "renaming. The parser itself depends on names."
        )

    return new_steps[position]["step_id"]


def remap_case(case, name_map):
    new_sql = rewrite_sql(case["sql"], name_map)
    new_case = dict(case)
    new_case["sql"] = new_sql
    new_case["expected_step"] = remap_expected_step(case, new_sql)
    return new_case


# ---------------------------------------------------------
# Running and comparing
# ---------------------------------------------------------

def run_all(cases, db_path, run_case):
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        return [run_case(case, conn) for case in cases]
    finally:
        conn.close()


def signature(result):
    """What must stay identical after renaming."""
    return {
        "error": result["error"] is not None,
        "detected": result["detected"],
        "right_step": result["right_step"],
        "false_positive": result["false_positive"],
        "labels": sorted(
            {label for label in result["detected_bug_types"] if label}
        ),
        "detector_errors": result["detector_errors"],
    }


# ---------------------------------------------------------
# Main
# ---------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Check that ECHO detection does not depend on names."
    )
    parser.add_argument(
        "--seed", type=int, default=None,
        help="Seed for the random names (printed so a run can be repeated).",
    )
    parser.add_argument(
        "--data-seed", type=float, default=None,
        help="Generate fresh data with this setseed value (-1..1) "
             "instead of copying the existing benchmark database.",
    )
    parser.add_argument(
        "--keep-id-suffix", action="store_true",
        help="Keep the '_id' suffix on renamed ID columns (to tell apart "
             "a name-based vs. a suffix-based dependency).",
    )
    parser.add_argument(
        "--keep-files", action="store_true",
        help="Do not delete the temporary databases.",
    )
    args = parser.parse_args()

    from benchmark import run_benchmark as rb

    seed = (
        args.seed if args.seed is not None else random.randrange(1 << 30)
    )
    rng = random.Random(seed)
    logger.info("Name seed: %s (repeat with --seed %s)", seed, seed)

    workdir = Path(tempfile.mkdtemp(prefix="echo_invariance_"))
    original_db = workdir / "original.duckdb"
    renamed_db = workdir / "renamed.duckdb"

    if args.data_seed is not None:
        from benchmark.data_generator import generate_benchmark_data

        logger.info("Generating fresh data with data seed %s", args.data_seed)
        generate_benchmark_data(str(original_db), seed=args.data_seed)
    else:
        shutil.copy(rb.DATABASE_FILE, original_db)

    shutil.copy(original_db, renamed_db)

    conn = duckdb.connect(str(original_db), read_only=True)
    try:
        schema = read_schema(conn)
    finally:
        conn.close()

    tables = {table for table, _ in schema}
    columns = {column for _, column in schema}

    table_map, column_map = build_mapping(
        tables, columns, rng, args.keep_id_suffix
    )
    name_map = {**table_map, **column_map}

    rename_database(renamed_db, schema, table_map, column_map)

    mapping_file = workdir / "mapping.json"
    mapping_file.write_text(
        json.dumps(
            {"seed": seed, "tables": table_map, "columns": column_map},
            indent=4,
        ),
        encoding="utf-8",
    )

    original_cases = rb.load_cases()
    renamed_cases = [remap_case(case, name_map) for case in original_cases]

    logger.info("Running %d cases on the original names...",
                len(original_cases))
    original_results = run_all(original_cases, original_db, rb.run_case)

    logger.info("Running %d cases on the renamed schema...",
                len(renamed_cases))
    renamed_results = run_all(renamed_cases, renamed_db, rb.run_case)

    differences = []
    for before, after in zip(original_results, renamed_results):
        sig_before = signature(before)
        sig_after = signature(after)
        if sig_before != sig_after:
            differences.append((before["case_id"], sig_before, sig_after))

    print("\n" + "=" * 68)
    print("NAME INVARIANCE TEST")
    print("=" * 68)
    print(f"Cases compared:   {len(original_cases)}")
    print(f"Differences:      {len(differences)}")
    print(f"Name seed:        {seed}")
    print(f"Data seed:        {args.data_seed}")

    for case_id, before, after in differences:
        print(f"\n{case_id}")
        print(f"  original: {before}")
        print(f"  renamed:  {after}")

    if differences:
        print(f"\nRESULT: FAILED. Files kept in: {workdir}")
        print(f"Name mapping: {mapping_file}")
        sys.exit(1)

    print("\nRESULT: PASSED. Detection is independent of names.")

    if args.keep_files:
        print(f"Files kept in: {workdir}")
    else:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
