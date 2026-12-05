"""Lightweight SQL syntax checker that works *without* any schema.

ECHO must never block a valid query just because CREATE TABLE statements are missing.
This module uses sqlglot to verify that a statement parses correctly under a given dialect.
No table/column validation is performed here — that is handled separately when a schema is available.
"""

from typing import Dict

# Map our dialect names to sqlglot dialect names where they differ.
_DIALECT_MAP: Dict[str, str] = {
    "sqlite": "sqlite",
    "mysql": "mysql",
    "postgres": "postgres",
    "postgresql": "postgres",
    "mssql": "mssql",
    "sqlserver": "mssql",
}


def is_syntax_valid(sql: str, dialect: str = "sqlite") -> bool:
    """Return True when *sql* parses successfully with sqlglot under *dialect*.

    The check is purely syntactic — no schema, no execution, no side effects.
    Unknown dialects fall back to sqlite so we never reject on dialect mismatch.
    """
    if not isinstance(sql, str) or not sql.strip():
        return False

    sqlglot_dialect = _DIALECT_MAP.get(dialect.lower(), "sqlite")

    try:
        import sqlglot

        sqlglot.parse_one(sql, read=sqlglot_dialect)
        return True
    except Exception:
        return False


def detect_dialect(sql: str) -> str:
    """Best-effort dialect detection. Returns 'sqlite' when ambiguous."""
    # Very light heuristics — never raise.
    upper = sql.upper()
    if "TOP " in upper and "LIMIT" not in upper:
        return "mssql"
    if "SERIAL" in upper or "ILIKE" in upper:
        return "postgres"
    if "AUTO_INCREMENT" in upper or "BACKTICK" in upper:
        return "mysql"
    return "sqlite"
