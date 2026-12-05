"""Validation oracle.

* sqlite dialect: ``EXPLAIN <stmt>`` on the private in-memory schema copy. EXPLAIN only compiles
  the statement, it never executes it, so even DROP / DELETE are safe to check.
* other dialects: sqlglot when it is installed; otherwise "unavailable" (never a guess).
"""
import re
import sqlite3
from dataclasses import dataclass
from typing import Optional

from .schema import Schema

DIALECTS = ("duckdb", "sqlite", "mysql", "postgres", "mssql")
_SQLGLOT = {"duckdb": "duckdb", "sqlite": "sqlite", "mysql": "mysql", "postgres": "postgres", "mssql": "tsql"}
_SKIP_FIRST = {"ATTACH", "DETACH", "PRAGMA", "VACUUM", "LOAD_EXTENSION"}


@dataclass
class Check:
    ok: Optional[bool]          # True valid / False invalid / None cannot tell
    category: Optional[str] = None   # syntax | semantic | schema
    code: Optional[str] = None
    message: Optional[str] = None
    near: Optional[str] = None
    method: str = "none"


def classify(msg: str):
    m = msg.lower()
    near = re.search(r'near "([^"]*)"', msg)
    near = near.group(1) if near else None
    if m.startswith("no such table"):
        return "schema", "unknown_table", near
    if m.startswith("no such column") or "has no column named" in m:
        return "schema", "unknown_column", near
    if m.startswith("ambiguous column name"):
        return "semantic", "ambiguous_column", near
    if m.startswith("no such function"):
        return "semantic", "unknown_function", near
    if "misuse of aggregate" in m or "misuse of window" in m:
        return "semantic", "aggregate_misuse", near
    if "values for" in m and "columns" in m or ("has" in m and "columns but" in m):
        return "semantic", "insert_value_count", near
    if "syntax error" in m or "incomplete input" in m or "unrecognized token" in m or "unterminated" in m:
        return "syntax", "syntax_error", near
    if "no such" in m or "already exists" in m or "may not be" in m:
        return "semantic", "invalid_reference", near
    return "semantic", "validation_error", near


def check_sqlite(sql: str, schema: Optional[Schema]) -> Check:
    stmt = sql.strip().rstrip(";").strip()
    if not stmt:
        return Check(None, method="sqlite_explain")
    first = stmt.split(None, 1)[0].upper()
    if first in _SKIP_FIRST:
        return Check(None, method="sqlite_explain", message="statement type is not validated")
    db = (schema or Schema()).db
    try:
        db.execute("EXPLAIN " + stmt).fetchall()
        return Check(True, method="sqlite_explain")
    except sqlite3.Error as exc:
        cat, code, near = classify(str(exc))
        return Check(False, cat, code, str(exc), near, "sqlite_explain")
    except Exception as exc:  # noqa: BLE001 - e.g. "only one statement at a time"
        return Check(None, message=str(exc), method="sqlite_explain")


def sqlglot_available() -> bool:
    try:
        import sqlglot  # noqa: F401
        return True
    except ImportError:
        return False


def check_sqlglot(sql: str, dialect: str) -> Check:
    try:
        import sqlglot
        from sqlglot.errors import SqlglotError
    except ImportError:
        return Check(None, method="none", message="sqlglot is not installed")
    try:
        sqlglot.parse_one(sql, read=_SQLGLOT.get(dialect, dialect))
        return Check(True, method="sqlglot")
    except SqlglotError as exc:
        return Check(False, "syntax", "syntax_error", str(exc).splitlines()[0], None, "sqlglot")


def syntax_valid(sql: str, dialect: str, schema: Optional[Schema]) -> Optional[bool]:
    """True/False for SYNTAX validity (name-resolution errors do not count), None when unknown."""
    r = check_sqlite(sql, schema) if dialect == "sqlite" else check_sqlglot(sql, dialect)
    if r.ok is None:
        return None
    return True if (r.ok or r.category != "syntax") else False


def full_check(sql: str, dialect: str, schema: Optional[Schema]) -> Check:
    """Validation of the whole statement, including schema references when a schema is known."""
    if dialect == "sqlite":
        return check_sqlite(sql, schema)
    g = check_sqlglot(sql, dialect)
    if g.ok is False or schema is None or schema.is_empty:
        return g
    # parse is fine in sqlglot: approximate name resolution by compiling on the sqlite copy
    try:
        import sqlglot
        sqlite_sql = sqlglot.transpile(sql, read=_SQLGLOT.get(dialect, dialect), write="sqlite")[0]
    except Exception:  # noqa: BLE001
        return g
    r = check_sqlite(sqlite_sql, schema)
    r.method = "sqlglot+sqlite_explain(approx)"
    return r if r.ok is not None else g