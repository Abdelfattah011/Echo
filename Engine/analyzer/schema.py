"""Schema awareness: CREATE TABLE text, a sqlite3 connection, or plain column rows.

The schema is replayed into a private in-memory SQLite database that is used ONLY with
EXPLAIN (compile, never execute). User databases are never written to.
"""
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple


from .lexer import split_statements


@dataclass
class Column:
    name: str
    type: str = ""
    notnull: bool = False
    pk: bool = False
    default: Optional[str] = None


@dataclass
class Table:
    name: str
    columns: List[Column] = field(default_factory=list)
    fks: List[Tuple[str, str, str]] = field(default_factory=list)  # (from_col, ref_table, ref_col)
    unique: List[Tuple[str, ...]] = field(default_factory=list)

    def col_names(self):
        return [c.name for c in self.columns]

    def column(self, name):
        return next((c for c in self.columns if c.name.lower() == name.lower()), None)


_NORMALIZE = [
    (re.compile(r"\bAUTO_INCREMENT\b", re.I), ""),
    (re.compile(r"\b(?:BIG|SMALL)?SERIAL\b", re.I), "INTEGER"),
    (re.compile(r"\bIDENTITY\s*\(\s*\d+\s*,\s*\d+\s*\)", re.I), ""),
    (re.compile(r"\bUNSIGNED\b", re.I), ""),
    (re.compile(r"\b(?:ENGINE|DEFAULT\s+CHARSET|CHARSET|COLLATE)\s*=\s*\w+", re.I), ""),
    (re.compile(r"`([^`]*)`"), r'"\1"'),
    (re.compile(r"\[([^\]]+)\]"), r'"\1"'),
]


def _normalize_ddl(stmt: str) -> str:
    for rx, rep in _NORMALIZE:
        stmt = rx.sub(rep, stmt)
    return stmt


class Schema:
    def __init__(self):
        self.tables: Dict[str, Table] = {}
        self.warnings: List[str] = []
        self.db = sqlite3.connect(":memory:")

    # ---- constructors --------------------------------------------------- #
    @classmethod
    def from_ddl(cls, ddl: str) -> "Schema":
        s = cls()
        for a, b in split_statements(ddl or ""):
            stmt = ddl[a:b]
            try:
                s.db.execute(stmt)
            except sqlite3.Error:
                try:
                    s.db.execute(_normalize_ddl(stmt))
                except sqlite3.Error as exc:
                    s.warnings.append(f"Schema statement skipped ({exc}): {stmt[:60]}")
        s._introspect()
        return s

    @classmethod
    def from_sqlite_connection(cls, conn: sqlite3.Connection) -> "Schema":
        """Copy only the STRUCTURE (never rows) of a connected SQLite database."""
        s = cls()
        rows = conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, rowid"
        ).fetchall()
        for (stmt,) in rows:
            try:
                s.db.execute(stmt)
            except sqlite3.Error as exc:
                s.warnings.append(f"Could not copy schema object ({exc})")
        s._introspect()
        return s

    @classmethod
    def from_columns(cls, rows: Iterable[Tuple[str, str, str]]) -> "Schema":
        """rows = (table, column, type), e.g. from information_schema.columns of any database."""
        grouped: Dict[str, List[str]] = {}
        for table, column, typ in rows:
            grouped.setdefault(table, []).append(f'"{column}" {typ or ""}')
        ddl = ";\n".join(f'CREATE TABLE "{t}" ({", ".join(cols)})' for t, cols in grouped.items())
        return cls.from_ddl(ddl)

    # ---- introspection -------------------------------------------------- #
    def _introspect(self):
        self.tables.clear()
        for (name,) in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            t = Table(name)
            for _cid, cname, ctype, notnull, dflt, pk in self.db.execute(f'PRAGMA table_info("{name}")'):
                t.columns.append(Column(cname, ctype or "", bool(notnull), bool(pk), dflt))
            for fk in self.db.execute(f'PRAGMA foreign_key_list("{name}")'):
                t.fks.append((fk[3], fk[2], fk[4] if fk[4] else ""))
            for idx in self.db.execute(f'PRAGMA index_list("{name}")'):
                if idx[2]:
                    cols = tuple(r[2] for r in self.db.execute(f'PRAGMA index_info("{idx[1]}")'))
                    t.unique.append(cols)
            self.tables[name.lower()] = t
        # compile-only from here on: block ATTACH and everything that could touch files
        self.db.set_authorizer(lambda action, *a: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ATTACH else sqlite3.SQLITE_OK)

    # ---- queries -------------------------------------------------------- #
    @property
    def is_empty(self) -> bool:
        return not self.tables

    def table(self, name: str) -> Optional[Table]:
        return self.tables.get(str(name).split(".")[-1].strip('"`[]').lower())

    def tables_with_columns(self, cols: Iterable[str]) -> List[Table]:
        cols = [c.lower() for c in cols]
        return [t for t in self.tables.values() if all(c in (x.lower() for x in t.col_names()) for c in cols)]

    def column_type(self, col: str) -> Optional[str]:
        """Type of a column name when it is unambiguous across the schema."""
        types = {c.type.upper() for t in self.tables.values() for c in t.columns if c.name.lower() == col.lower()}
        return types.pop() if len(types) == 1 else None

    def has_column_anywhere(self, col: str) -> bool:
        return any(t.column(col) for t in self.tables.values())

    def relation(self, a: Table, b: Table) -> Optional[Tuple[str, str]]:
        """(col_in_a, col_in_b) from a declared foreign key between the two tables."""
        for frm, ref, rcol in a.fks:
            if ref.lower() == b.name.lower():
                return frm, rcol or next((c.name for c in b.columns if c.pk), frm)
        for frm, ref, rcol in b.fks:
            if ref.lower() == a.name.lower():
                return rcol or next((c.name for c in a.columns if c.pk), frm), frm
        return None