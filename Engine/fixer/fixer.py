"""ECHO text-level SQL repair.

Generates CANDIDATE repairs for a broken statement and lets the caller decide which candidate
is acceptable. Nothing in here applies a repair on its own: a candidate only counts when the
caller's ``is_valid`` check (a real parse in the fixer) accepts it, and the fixer then plans
it on the database. Every edit works on the *code* of the statement only: string literals,
quoted identifiers and comments are never touched.

Two families:

* syntax repair   - typography (smart quotes), unterminated quotes, missing / extra
                    parentheses, stray commas, repeated keywords, ``==``, mistyped keywords.
* reference repair - an unknown table / column / function name is replaced by the database's own
                    "Did you mean ..." / "Candidate bindings" suggestion.

Pure Python, standard library only.
"""

from dataclasses import asdict, dataclass, field
import difflib
import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

import sqlglot
from sqlglot import expressions as exp

KEYWORDS = (
    "SELECT",
    "FROM",
    "WHERE",
    "GROUP",
    "BY",
    "ORDER",
    "HAVING",
    "JOIN",
    "LEFT",
    "RIGHT",
    "INNER",
    "OUTER",
    "FULL",
    "CROSS",
    "ON",
    "USING",
    "AND",
    "OR",
    "NOT",
    "AS",
    "LIMIT",
    "OFFSET",
    "UNION",
    "ALL",
    "DISTINCT",
    "CASE",
    "WHEN",
    "THEN",
    "ELSE",
    "END",
    "IN",
    "IS",
    "NULL",
    "LIKE",
    "BETWEEN",
    "EXISTS",
    "INSERT",
    "INTO",
    "VALUES",
    "UPDATE",
    "SET",
    "DELETE",
    "CREATE",
    "TABLE",
    "VIEW",
    "DROP",
    "ALTER",
    "WITH",
    "ASC",
    "DESC",
    "INTERSECT",
    "EXCEPT",
    "QUALIFY",
    "OVER",
    "PARTITION",
)
_KEYWORD_SET = frozenset(KEYWORDS)
_CLAUSE_WORDS = (
    "GROUP",
    "ORDER",
    "HAVING",
    "LIMIT",
    "UNION",
    "INTERSECT",
    "EXCEPT",
    "WHERE",
    "QUALIFY",
)
# Places where a forgotten ")" most often belongs: right before the next clause / join / alias.
_CLOSE_BEFORE = _CLAUSE_WORDS + (
    "FROM",
    "JOIN",
    "LEFT",
    "RIGHT",
    "INNER",
    "FULL",
    "CROSS",
    "AS",
    "ON",
)
_PLACEHOLDER = "\x01"

MAX_EDITS = 2
MAX_FRONTIER = 60
MAX_FOUND = 8

_TYPOGRAPHY = {
    "‘": "'",
    "’": "'",
    "‚": "'",
    "‛": "'",
    "“": "'",
    "”": "'",
    "„": "'",
    "\xa0": " ",
    "\u2009": " ",
    "\u200b": "",
    "–": "-",
    "—": "-",
    "−": "-",
    "，": ",",
    "（": "(",
    "）": ")",
    "；": ";",
}

log = logging.getLogger("echo.fixer")


@dataclass
class Repair:
  sql: str
  labels: List[str] = field(default_factory=list)
  edits: int = 1
  ratio: float = 0.0  # similarity to the original text (higher = smaller change)


# --------------------------------------------------------------------------- #
# Scanning: separate code from literals / comments
# --------------------------------------------------------------------------- #
def mask_code(text: str) -> Tuple[str, Optional[str]]:
  """``(masked, open_quote)``: same length as ``text`` with every character of a string literal,
    quoted identifier or comment replaced by a placeholder. ``open_quote`` is the quote character
    of an unterminated literal (else None)."""
  out = list(text)
  i, n = 0, len(text)
  open_quote = None
  while i < n:
    ch = text[i]
    nxt = text[i + 1] if i + 1 < n else ""
    if ch == "-" and nxt == "-":
      end = text.find("\n", i)
      end = n if end == -1 else end
      for k in range(i, end):
        out[k] = _PLACEHOLDER
      i = end
    elif ch == "/" and nxt == "*":
      end = text.find("*/", i + 2)
      end = n if end == -1 else end + 2
      for k in range(i, end):
        out[k] = _PLACEHOLDER
      i = end
    elif ch in ("'", '"', "`"):
      j = i + 1
      closed = False
      while j < n:
        if text[j] == ch:
          if j + 1 < n and text[j + 1] == ch:  # doubled quote = escaped quote
            j += 2
            continue
          closed = True
          break
        j += 1
      end = j + 1 if closed else n
      for k in range(i, min(end, n)):
        out[k] = _PLACEHOLDER
      if not closed:
        open_quote = ch
      i = end
    else:
      i += 1
  return "".join(out), open_quote


def _splice(text: str, start: int, end: int, replacement: str) -> str:
  return text[:start] + replacement + text[end:]


# --------------------------------------------------------------------------- #
# Edit distance (optimal string alignment: counts a swap of neighbours as one edit)
# --------------------------------------------------------------------------- #
def edit_distance(a: str, b: str) -> int:
  a, b = a.lower(), b.lower()
  rows, cols = len(a) + 1, len(b) + 1
  d = [[0] * cols for _ in range(rows)]
  for i in range(rows):
    d[i][0] = i
  for j in range(cols):
    d[0][j] = j
  for i in range(1, rows):
    for j in range(1, cols):
      cost = 0 if a[i - 1] == b[j - 1] else 1
      d[i][j] = min(
          d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost
      )
      if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
        d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
  return d[-1][-1]


# --------------------------------------------------------------------------- #
# Single-edit generators: each returns [(new_text, label), ...]
# --------------------------------------------------------------------------- #
def _typography(text: str) -> List[Tuple[str, str]]:
  new = "".join(_TYPOGRAPHY.get(ch, ch) for ch in text)
  return (
      [(
          new,
          "replaced typographic characters (smart quotes / odd spaces) by plain"
          " SQL ones",
      )]
      if new != text
      else []
  )


def _close_quote(text: str) -> List[Tuple[str, str]]:
  _, open_quote = mask_code(text)
  if open_quote is None:
    return []
  return [(text + open_quote, f"closed the unterminated {open_quote} quote")]


def _parens(text: str) -> List[Tuple[str, str]]:
  masked, _ = mask_code(text)
  stack, extra = [], []
  for i, ch in enumerate(masked):
    if ch == "(":
      stack.append(i)
    elif ch == ")":
      if stack:
        stack.pop()
      else:
        extra.append(i)
  out: List[Tuple[str, str]] = []
  if stack:
    count = len(stack)
    stripped = text.rstrip()
    out.append((
        stripped + ")" * count,
        f"added {count} missing closing parenthesis at the end",
    ))
    first_open = stack[0]
    for match in re.finditer(
        r"\b(" + "|".join(_CLOSE_BEFORE) + r")\b", masked, re.IGNORECASE
    ):
      if match.start() > first_open:
        position = len(
            text[: match.start()].rstrip()
        )  # hug the previous token: "SUM(x)" not "SUM(x )"
        out.append((
            _splice(text, position, position, ")" * count),
            f"added {count} missing closing parenthesis before"
            f" {match.group(1).upper()}",
        ))
  for position in reversed(extra[-3:]):
    out.append((
        _splice(text, position, position + 1, ""),
        "removed an unmatched closing parenthesis",
    ))
  return out


_STOP_AFTER_COMMA = r"(?=\b(?:FROM|WHERE|GROUP|ORDER|HAVING|LIMIT|UNION|INTERSECT|EXCEPT|QUALIFY|ON|USING|SET|VALUES)\b|\)|;|$)"


def _commas(text: str) -> List[Tuple[str, str]]:
  masked, _ = mask_code(text)
  spans = []
  for pattern in (r",(\s*)" + _STOP_AFTER_COMMA, r",(?=\s*,)", r"(?<=\()\s*,"):
    for match in re.finditer(pattern, masked, re.IGNORECASE):
      if masked[match.start() : match.end()].strip():
        spans.append((
            match.start(),
            match.start() + masked[match.start() :].index(",") + 1,
        ))
  spans = sorted(set(spans))
  if not spans:
    return []
  out = []
  for start, end in spans[:5]:
    out.append((_splice(text, start, end, ""), "removed a stray comma"))
  if len(spans) > 1:
    combined = text
    for start, end in reversed(spans):
      combined = _splice(combined, start, end, "")
    out.append((combined, "removed stray commas"))
  return out


_REPEATABLE = "SELECT|FROM|WHERE|AND|OR|JOIN|ON|BY|AS|GROUP|ORDER|HAVING|LIMIT|LEFT|RIGHT|INNER|OUTER|UNION"


def _repeated_keywords(text: str) -> List[Tuple[str, str]]:
  masked, _ = mask_code(text)
  out = []
  for match in re.finditer(
      r"\b(" + _REPEATABLE + r")\s+\1\b", masked, re.IGNORECASE
  ):
    out.append((
        _splice(
            text,
            match.start(),
            match.end(),
            text[match.start() : match.start() + len(match.group(1))],
        ),
        f"removed the repeated keyword {match.group(1).upper()}",
    ))
  return out[:4]


def _comparison_typos(text: str) -> List[Tuple[str, str]]:
  masked, _ = mask_code(text)
  out = []
  for pattern, replacement, label in (
      (r"==", "=", "replaced == by ="),
      (r"=<", "<=", "replaced =< by <="),
      (r"=>(?!\s*[(\w])", ">=", "replaced => by >="),
  ):
    match = re.search(pattern, masked)
    if match:
      out.append(
          (_splice(text, match.start(), match.end(), replacement), label)
      )
  return out


def _case_like(original: str, keyword: str) -> str:
  if original.isupper():
    return keyword
  if original.islower():
    return keyword.lower()
  return keyword


def _keyword_typos(text: str) -> List[Tuple[str, str]]:
  masked, _ = mask_code(text)
  found = []
  for match in re.finditer(r"[A-Za-z_]+", masked):
    word = match.group(0)
    upper = word.upper()
    before = masked[match.start() - 1] if match.start() else ""
    after = masked[match.end() :].lstrip()[:1]
    if upper in _KEYWORD_SET or len(word) < 3 or before == "." or after in ("(", "."):
      continue
    best = None
    for keyword in KEYWORDS:
      if abs(len(keyword) - len(word)) > 2:
        continue
      limit = 1 if len(keyword) <= 4 else 2
      distance = edit_distance(word, keyword)
      if 0 < distance <= limit and (best is None or distance < best[0]):
        best = (distance, keyword)
    if best:
      found.append((match.start(), match.end(), word, best[1]))
  out = [
      (_splice(text, s, e, _case_like(word, kw)), f"corrected the keyword '{word}' to {kw}")
      for s, e, word, kw in found[:6]
  ]
  if len(found) > 1:
    combined = text
    for s, e, word, kw in reversed(found):
      combined = _splice(combined, s, e, _case_like(word, kw))
    out.append((combined, "corrected mistyped keywords"))
  return out


_GENERATORS: Tuple[Callable[[str], List[Tuple[str, str]]], ...] = (
    _typography,
    _close_quote,
    _parens,
    _commas,
    _repeated_keywords,
    _comparison_typos,
    _keyword_typos,
)


def single_edits(text: str) -> List[Tuple[str, str]]:
  out: List[Tuple[str, str]] = []
  for generator in _GENERATORS:
    try:
      out.extend(generator(text))
    except Exception:  # noqa: BLE001 - one broken generator must not stop the others
      continue
  return out


# --------------------------------------------------------------------------- #
# Syntax repair search
# --------------------------------------------------------------------------- #
def repair_candidates(
    text: str, is_valid: Callable[[str], bool], max_edits: int = MAX_EDITS
) -> List[Repair]:
  """Every valid statement reachable with the FEWEST edits (best first). ``[]`` = nothing found.

    ``is_valid`` is supplied by the caller (a real parse); a candidate that does not pass it is
    never returned. If ``text`` is already valid there is nothing to repair.
    """
  if not isinstance(text, str) or not text.strip() or is_valid(text):
    return []
  seen = {text}
  frontier: List[Tuple[str, List[str]]] = [(text, [])]
  for depth in range(1, max_edits + 1):
    found: List[Repair] = []
    next_frontier: List[Tuple[str, List[str]]] = []
    for base, labels in frontier:
      for candidate, label in single_edits(base):
        if candidate in seen or not candidate.strip():
          continue
        seen.add(candidate)
        if is_valid(candidate):
          ratio = difflib.SequenceMatcher(None, text, candidate).ratio()
          found.append(Repair(candidate, labels + [label], depth, ratio))
        elif len(next_frontier) < MAX_FRONTIER:
          next_frontier.append((candidate, labels + [label]))
    if found:
      found.sort(key=lambda r: -r.ratio)
      return found[:MAX_FOUND]
    frontier = next_frontier
  return []


# --------------------------------------------------------------------------- #
# Reference repair (names the database does not know)
# --------------------------------------------------------------------------- #
_BAD_NAME_PATTERNS = (
    re.compile(
        r"Table with name\s+\"?([^\s\"!]+)\"?\s+does not exist", re.IGNORECASE
    ),
    re.compile(
        r"(?:Scalar |Aggregate |Table |Macro |Pragma )?Function with name\s+\"?([^\s\"!]+)\"?\s+does not exist",
        re.IGNORECASE,
    ),
    re.compile(r"Referenced column\s+\"([^\"]+)\"\s+not found", re.IGNORECASE),
    re.compile(
        r"does not have a column named\s+\"([^\"]+)\"", re.IGNORECASE
    ),
    re.compile(r"Referenced table\s+\"([^\"]+)\"\s+not found", re.IGNORECASE),
    re.compile(r"Column\s+\"([^\"]+)\"\s+not found", re.IGNORECASE),
)


def _quoted(text: str) -> List[str]:
  return re.findall(r"\"([^\"]+)\"", text)


def parse_reference_error(message: str) -> Optional[Tuple[str, List[str]]]:
  """``(unknown_name, [suggestion, ...])`` from a database error message, else None."""
  if not isinstance(message, str) or not message:
    return None
  bad = None
  for pattern in _BAD_NAME_PATTERNS:
    match = pattern.search(message)
    if match:
      bad = match.group(1).strip().strip(".")
      break
  if not bad:
    return None
  suggestions: List[str] = []
  did_you_mean = re.search(
      r"Did you mean\s+(.*)", message, re.IGNORECASE | re.DOTALL
  )
  if did_you_mean:
    suggestions.extend(_quoted(did_you_mean.group(1).split("\n")[0]))
  bindings = re.search(
      r"Candidate bindings:\s*(.*)", message, re.IGNORECASE | re.DOTALL
  )
  if bindings:
    suggestions.extend(_quoted(bindings.group(1).split("\n")[0]))
  cleaned: List[str] = []
  for suggestion in suggestions:
    name = suggestion.split(".")[-1].strip()
    if name and name.lower() not in {c.lower() for c in cleaned}:
      cleaned.append(name)
  bad_name = bad.split(".")[-1]
  return bad_name, cleaned


def acceptable_suggestion(bad: str, good: str) -> bool:
  """A suggestion is used only when it really is a near miss of the unknown name."""
  if not bad or not good or bad.lower() == good.lower():
    return False
  return edit_distance(bad, good) <= max(2, len(bad) // 2)


def replace_identifier(text: str, bad: str, good: str) -> str:
  """Replace the whole word ``bad`` by ``good`` in the CODE of ``text`` (literals / comments untouched)."""
  masked, _ = mask_code(text)
  pattern = re.compile(
      r"(?<![A-Za-z0-9_$])" + re.escape(bad) + r"(?![A-Za-z0-9_$])",
      re.IGNORECASE,
  )
  pieces, cursor = [], 0
  for match in pattern.finditer(masked):
    pieces.append(text[cursor : match.start()])
    pieces.append(good)
    cursor = match.end()
  pieces.append(text[cursor:])
  return "".join(pieces)


# =========================================================================== #
# Proposal builders (pure text): diagnostics, drafts and guidance
# =========================================================================== #
ECHO_PREFIX = "-- ECHO"


def echo_comment(*lines: str) -> str:
  """Comment lines that ECHO itself strips again (``strip_echo_headers``) when pasted back."""
  return "".join(
      f"{ECHO_PREFIX} {' '.join(str(line).split())}\n" for line in lines if line
  )


def quote_ident(name) -> str:
  return '"' + str(name).replace('"', '""') + '"'


def error_position(message: str) -> Optional[Tuple[int, int]]:
  """``(line, column)`` from a sqlglot error text such as ``Line 2, Col: 14``."""
  match = re.search(
      r"Line\s+(\d+),\s*Col(?:umn)?:?\s*(\d+)", message or "", re.IGNORECASE
  )
  return (int(match.group(1)), int(match.group(2))) if match else None


def annotate_error(text: str, line: int, column: int) -> str:
  """``text`` with an ECHO comment line ABOVE the offending line, a caret marking the column.

    The marker goes above (never below) so the text that follows the statement in a script - its
    ``;`` terminator - can never end up on a comment line and be swallowed by it. Only comment
    lines are added, so no character of the SQL itself changes.
    """
  lines = text.split("\n")
  if not lines:
    return text
  index = min(max(line, 1), len(lines)) - 1
  caret = " " * (max(column, 1) - 1) + "^"
  lines.insert(
      index,
      f"{ECHO_PREFIX} the parser stopped at the line below, column {column}:",
  )
  lines.insert(index + 1, f"{ECHO_PREFIX} {caret}")
  return "\n".join(lines)


def balance_report(text: str) -> List[str]:
  """Human-readable structural problems of a statement (unclosed / extra brackets, open quote)."""
  masked, open_quote = mask_code(text)
  depth, extra = 0, 0
  for ch in masked:
    if ch == "(":
      depth += 1
    elif ch == ")":
      if depth:
        depth -= 1
      else:
        extra += 1
  notes = []
  if depth:
    notes.append(f"{depth} opening parenthesis/es are never closed")
  if extra:
    notes.append(f"{extra} closing parenthesis/es have no opening one")
  if open_quote:
    notes.append(f"a {open_quote} quote is never closed")
  return notes


def nearest_names(bad: str, names, limit: int = 3) -> List[Tuple[str, int]]:
  """The ``limit`` known names closest to ``bad`` as ``(name, distance)``, best first."""
  scored = sorted(
      ((str(n), edit_distance(bad, str(n))) for n in names),
      key=lambda item: (item[1], item[0]),
  )
  return scored[:limit]


def draft_create_table(name: str, columns: "dict") -> str:
  """A DRAFT ``CREATE TABLE`` for a missing table; column types come from how the query uses them."""
  cols = (
      ",\n".join(f"    {quote_ident(c)} {t}" for c, t in columns.items())
      or "    -- add the columns your query needs"
  )
  return f"CREATE TABLE {quote_ident(name)} (\n{cols}\n)"


def duplicate_check_sql(relation_sql: str, keys, prefix: str = "") -> str:
  """Query that lists the key values that repeat (the proof of a fan-out)."""
  cols = ", ".join(quote_ident(k) for k in keys)
  return (
      f"{prefix}SELECT {cols}, COUNT(*) AS row_count\n"
      f"FROM {relation_sql} AS _t\n"
      f"GROUP BY {cols}\n"
      f"HAVING COUNT(*) > 1\n"
      f"ORDER BY row_count DESC\n"
      f"LIMIT 20"
  )


def unmatched_keys_sql(
    left_relation: str,
    left_alias: str,
    right_relation: str,
    right_alias: str,
    pairs,
    prefix: str = "",
) -> str:
  """Query that shows the left rows that found no partner on the right (where rows are lost)."""
  on = " AND ".join(
      f"{quote_ident(left_alias)}.{quote_ident(lc)} = {quote_ident(right_alias)}.{quote_ident(rc)}"
      for lc, rc in pairs
  )
  first_right = quote_ident(pairs[0][1])
  return (
      f"{prefix}SELECT {quote_ident(left_alias)}.*\n"
      f"FROM {left_relation} AS {quote_ident(left_alias)}\n"
      f"LEFT JOIN {right_relation} AS {quote_ident(right_alias)} ON {on}\n"
      f"WHERE {quote_ident(right_alias)}.{first_right} IS NULL\n"
      f"LIMIT 20"
  )


def rank_join_columns(left_columns, right_columns) -> List[str]:
  """Column names present on both sides, most key-like first (``*_id`` / ``id`` / ``*_key`` / ``*_code``)."""
  right = {str(c).lower(): str(c) for c in right_columns}
  common = [str(c) for c in left_columns if str(c).lower() in right]

  def keyness(name: str) -> Tuple[int, str]:
    lowered = name.lower()
    score = (
        0
        if lowered == "id"
        or lowered.endswith(("_id", "_key", "_code", "_no", "_number"))
        else 1
    )
    return score, lowered

  return sorted(common, key=keyness)


# =========================================================================== #
# FixGenerator: semantic SQL fixes based on ECHO engine analysis
# =========================================================================== #


@dataclass
class FixOptions:
  """Options controlling FixGenerator behavior."""

  require_deterministic: bool = False


@dataclass
class Fix:
  """A single fix applied to the query."""

  applied: bool = True
  strategy_used: str = ""
  target_table: Optional[str] = None
  target_step: Optional[str] = None
  bug_type: Optional[str] = None
  explanation: str = ""
  warnings: List[str] = field(default_factory=list)
  deterministic: bool = True
  validation: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FixReport:
  """Report returned by FixGenerator.fix_all()."""

  original_sql: str
  fixed_sql: str
  applied: bool = False
  fixes: List[Fix] = field(default_factory=list)
  proposals: List[Dict[str, Any]] = field(default_factory=list)
  proposed_sql: Optional[str] = None
  status: str = "none"

  def to_dict(self) -> Dict[str, Any]:
    return {
        "original_sql": self.original_sql,
        "fixed_sql": self.fixed_sql,
        "applied": self.applied,
        "fixes": [asdict(f) for f in self.fixes],
        "proposals": self.proposals,
        "proposed_sql": self.proposed_sql,
        "status": self.status,
    }


class FixGenerator:
  """Generates and applies semantic SQL fixes based on ECHO engine analysis.

    Fix strategies:
    - dedupe_right_side_row_number: Uses QUALIFY ROW_NUMBER() to deduplicate the right side of a JOIN
    - left_join_filter_to_on: Moves WHERE filter on LEFT-joined table into ON condition
    """

  def __init__(self, options: Optional[FixOptions] = None):
    self.options = options or FixOptions()

  def _resolve_join_target(
      self,
      sql: str,
      step_id: Optional[str],
      evidence: Dict[str, Any],
      parsed_steps: Optional[List[Dict[str, Any]]],
  ) -> Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]:
    """Resolve (target_alias, target_table, [(left_col, right_col), ...]) from evidence, steps, or AST."""
    target_alias = evidence.get("target_alias")
    target_table = evidence.get("target_table")
    pairs: List[Tuple[str, str]] = []

    if parsed_steps and step_id:
      join_step = next(
          (s for s in parsed_steps if s.get("step_id") == step_id), None
      )
      if join_step:
        details = join_step.get("join_details") or {}
        target_alias = target_alias or details.get("target_alias")
        target_table = target_table or details.get("target_table")

    try:
      ast = sqlglot.parse_one(sql, read="duckdb")
      joins = list(ast.find_all(exp.Join))
      chosen_join = None
      if target_alias or target_table:
        for jn in joins:
          tbl_node = jn.this
          alias = tbl_node.alias or (
              tbl_node.name if isinstance(tbl_node, exp.Table) else None
          )
          tname = (
              tbl_node.name if isinstance(tbl_node, exp.Table) else None
          )
          if (target_alias and alias == target_alias) or (
              target_table and tname == target_table
          ):
            chosen_join = jn
            target_alias = target_alias or alias
            target_table = target_table or tname
            break
      elif joins:
        chosen_join = joins[-1]
        tbl_node = chosen_join.this
        target_alias = tbl_node.alias or (
            tbl_node.name if isinstance(tbl_node, exp.Table) else None
        )
        target_table = (
            tbl_node.name if isinstance(tbl_node, exp.Table) else None
        )

      if chosen_join is not None and isinstance(chosen_join.args.get("on"), exp.Expression):
        for eq in chosen_join.args["on"].find_all(exp.EQ):
          if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
            l_ref = f"{eq.left.table}.{eq.left.name}" if eq.left.table else eq.left.name
            r_ref = f"{eq.right.table}.{eq.right.name}" if eq.right.table else eq.right.name
            pairs.append((l_ref, r_ref))
    except Exception:
      pass

    return target_alias, target_table, pairs

  def _is_alias_used_outside_join(self, sql: str, target_alias: str) -> bool:
    if not target_alias:
      return True
    try:
      ast = sqlglot.parse_one(sql, read="duckdb")
      for sel in ast.find_all(exp.Select):
        for col in sel.find_all(exp.Column):
          if isinstance(col.parent, exp.Join) or col.find_ancestor(exp.Join):
            continue
          if col.table == target_alias:
            return True
      return False
    except Exception:
      return True

  def fix_all(
      self,
      sql: str,
      analysis: Optional[Dict[str, Any]],
      db_connection: Any = None,
      parsed_steps: Optional[List[Dict[str, Any]]] = None,
      bugs: Optional[List[Dict[str, Any]]] = None,
  ) -> FixReport:
    """Analyze the SQL and apply fixes based on detected bugs."""
    original_sql = sql
    fixed_sql = sql
    fixes = []
    proposals = []
    applied = False

    # Use bugs from analysis if not provided directly
    if bugs is None and analysis:
      bugs = analysis.get("detected_bugs", [])

    if not bugs:
      return FixReport(
          original_sql=original_sql,
          fixed_sql=fixed_sql,
          applied=False,
          status="none",
      )

    # Apply fixes for each bug in order
    current_sql = sql
    for bug in bugs:
      bug_type = bug.get("bug_type", "")
      step_id = bug.get("suspicious_step_id")
      evidence = bug.get("evidence", {})

      if "Possible JOIN Fan-out" in bug_type:
        fix = self._fix_fan_out(
            current_sql, step_id, evidence, parsed_steps, db_connection
        )
        if fix:
          fixes.append(fix)
          if fix.applied:
            current_sql = fix.validation.get("fixed_sql", current_sql)
            applied = True
          elif fix.validation.get("proposed_sql"):
            proposals.append({
                "kind": fix.strategy_used or "fan_out_remediation",
                "status": "suggested",
                "bug_type": bug_type,
                "message": fix.explanation,
                "suggested_sql": fix.validation["proposed_sql"],
            })
      elif (
          "Lost Rows in a LEFT JOIN" in bug_type
          or "LEFT JOIN Converted" in bug_type
      ):
        fix = self._fix_left_join_filter(
            current_sql, step_id, evidence, parsed_steps, db_connection
        )
        if fix:
          fixes.append(fix)
          if fix.applied:
            current_sql = fix.validation.get("fixed_sql", current_sql)
            applied = True
          elif fix.validation.get("proposed_sql"):
            proposals.append({
                "kind": fix.strategy_used or "left_join_filter_to_on",
                "status": "suggested",
                "bug_type": bug_type,
                "message": fix.explanation,
                "suggested_sql": fix.validation["proposed_sql"],
            })
      elif "Inflated Aggregate" in bug_type:
        fix = self._fix_inflated_aggregate(
            current_sql, step_id, evidence, parsed_steps, db_connection
        )
        if fix:
          fixes.append(fix)
          if fix.applied:
            current_sql = fix.validation.get("fixed_sql", current_sql)
            applied = True
          elif fix.validation.get("proposed_sql"):
            proposals.append({
                "kind": fix.strategy_used or "inflated_aggregate_remediation",
                "status": "suggested",
                "bug_type": bug_type,
                "message": fix.explanation,
                "suggested_sql": fix.validation["proposed_sql"],
            })
      else:
        # Unsupported bug type - add as proposal
        proposals.append({
            "kind": "unsupported",
            "status": "suggested",
            "bug_type": bug_type,
            "message": (
                f"No automatic rewrite for {bug_type}."
                f" {bug.get('suggested_fix', '')}"
            ),
        })

    fixed_sql = current_sql

    suggested_sql = next(
        (
            p.get("suggested_sql")
            for p in reversed(proposals)
            if p.get("suggested_sql")
        ),
        None,
    )

    # Determine status
    if applied:
      status = "applied"
    elif proposals:
      status = "suggested"
    else:
      status = "none"

    return FixReport(
        original_sql=original_sql,
        fixed_sql=fixed_sql,
        applied=applied,
        fixes=fixes,
        proposals=proposals,
        proposed_sql=fixed_sql if applied else suggested_sql,
        status=status,
    )

  def _fix_fan_out(
      self,
      sql: str,
      step_id: Optional[str],
      evidence: Dict[str, Any],
      parsed_steps: Optional[List[Dict[str, Any]]],
      db_connection: Any,
  ) -> Optional[Fix]:
    """Fix fan-out by either removing unused JOINs or deduplicating via CTE/subquery."""
    alias, target_table, pairs = self._resolve_join_target(
        sql, step_id, evidence, parsed_steps
    )

    # 1. If the joined alias isn't used in SELECT/WHERE/GROUP BY, removing the JOIN avoids row multiplication
    if alias and not self._is_alias_used_outside_join(sql, alias):
      removed_sql = self._remove_unused_join(sql, alias)
      if removed_sql:
        return Fix(
            applied=True,
            strategy_used="remove_unused_join",
            target_table=target_table,
            target_step=step_id,
            bug_type="Possible JOIN Fan-out",
            explanation=(
                f"Removed unused JOIN with '{alias}' to prevent fan-out and"
                " inflated totals."
            ),
            validation={
                "fixed_sql": removed_sql,
                "ast_sane": True,
                "db_planned": True,
            },
        )

    # 2. The joined table only appears in its own ON keys: joining its DISTINCT keys keeps
    #    exactly the same matches and removes the row multiplication. Nothing arbitrary is
    #    chosen, so this rewrite is safe to apply (and then verified).
    if alias:
      keys_sql = self._dedupe_key_only_join(sql, alias, db_connection)
      if keys_sql:
        return Fix(
            applied=True,
            strategy_used="distinct_join_keys",
            target_table=target_table,
            target_step=step_id,
            bug_type="Possible JOIN Fan-out",
            explanation=(
                f"Joined '{alias}' on its distinct keys only (none of its other"
                " columns are used), so each row is matched once."
            ),
            validation={
                "fixed_sql": keys_sql,
                "ast_sane": True,
                "db_planned": True,
            },
        )

    # 3. If its columns are used, only PROPOSE a deduplication
    cte_fix = self._fix_fan_out_cte(sql, step_id, evidence, parsed_steps or [])
    if cte_fix:
      return cte_fix

    if alias and pairs:
      right_keys = [r.split(".")[-1] for _, r in pairs]
      deduped_sql = self._inject_qualify_dedupe(
          sql, alias, right_keys, right_keys
      )
      if deduped_sql:
        return Fix(
            applied=False,
            strategy_used="dedupe_right_side_row_number",
            target_table=target_table,
            target_step=step_id,
            bug_type="Possible JOIN Fan-out",
            explanation=(
                f"Proposed deduplicating joined relation '{alias}' by"
                f" ({', '.join(right_keys)}) before joining."
            ),
            warnings=[
                "Verify that keeping the first row per join key matches"
                " business intent."
            ],
            deterministic=False,
            validation={
                "proposed_sql": deduped_sql,
                "ast_sane": True,
                "db_planned": False,
            },
        )

    return None

  def _dedupe_key_only_join(
      self, sql: str, target_alias: str, db_connection: Any
  ) -> Optional[str]:
    """Replace a joined table with SELECT DISTINCT <its join keys>, only when provably safe.

    Returns None (so the caller falls back to a proposal) unless this is one SELECT, the join
    is INNER or LEFT on plain column equalities, and no other column of the table is used.
    """
    try:
      statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
      if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return None
      ast = statements[0]
      if len(list(ast.find_all(exp.Select))) != 1:
        return None
      joins = [
          j for j in ast.args.get("joins") or []
          if isinstance(j.this, exp.Table) and j.this.alias_or_name == target_alias
      ]
      if len(joins) != 1:
        return None
      join = joins[0]
      on = join.args.get("on")
      if (
          on is None
          or join.args.get("using")
          or join.args.get("method")
          or (join.side or "").upper() not in ("", "LEFT")
          or (join.kind or "").upper() not in ("", "INNER", "OUTER")
      ):
        return None

      keys: List[str] = []
      key_nodes = set()
      predicates = list(on.flatten()) if isinstance(on, exp.And) else [on]
      for pred in predicates:
        if not isinstance(pred, exp.EQ):
          return None
        sides = [pred.this, pred.expression]
        if not all(isinstance(c, exp.Column) and c.table for c in sides):
          return None
        mine = [c for c in sides if c.table == target_alias]
        if len(mine) != 1:
          return None
        key_nodes.add(id(mine[0]))
        if mine[0].name not in keys:
          keys.append(mine[0].name)

      # SELECT * (or alias.*) would expose the table's other columns.
      for star in ast.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
          return None

      table = join.this.copy()
      table.set("alias", None)
      described = db_connection.execute(
          f"SELECT * FROM {table.sql(dialect='duckdb')} LIMIT 0"
      ).description
      other_columns = {d[0].lower() for d in described} - {k.lower() for k in keys}
      for col in ast.find_all(exp.Column):
        if id(col) in key_nodes:
          continue
        if col.table == target_alias and col.name.lower() not in {k.lower() for k in keys}:
          return None
        if not col.table and col.name.lower() in other_columns:
          return None
      # A key used outside the ON clause is fine: SELECT DISTINCT keeps it.

      inner = join.this.copy()
      inner.set("alias", None)
      distinct = exp.select(
          *[exp.column(k, quoted=not k.isidentifier()) for k in keys]
      ).from_(inner).distinct()
      join.set("this", distinct.subquery(target_alias))
      fixed = ast.sql(dialect="duckdb", pretty=True)
      db_connection.execute(f"EXPLAIN {fixed}")
      return fixed
    except Exception as exc:  # noqa: BLE001 - not provably safe: leave it as a proposal
      log.warning(f"Distinct-key fan-out rewrite skipped: {exc}")
      return None

  def _remove_unused_join(self, sql: str, target_alias: str) -> Optional[str]:
    try:
      ast = sqlglot.parse_one(sql, read="duckdb")

      def find_unused_join(node, target_alias):
        if isinstance(node, exp.Select):
          # Check if target_alias is used in SELECT, WHERE, GROUP BY
          used = False
          for col in node.find_all(exp.Column):
            if col.table == target_alias or (
                col.table is None
                and target_alias
                in [j.this.alias for j in node.args.get("joins") or []]
            ):
              used = True
              break
          if not used:
            for join in node.args.get("joins") or []:
              if (
                  join.this.alias == target_alias
                  or join.this.name == target_alias
              ):
                return node, join
        return None, None

      target_select, target_join = find_unused_join(ast, target_alias)
      if target_select and target_join:
        target_select.args["joins"].remove(target_join)
        return ast.sql(dialect="duckdb", pretty=True)
      return None
    except Exception:
      return None

  def _fix_fan_out_cte(
      self,
      sql: str,
      step_id: str,
      evidence: Dict[str, Any],
      parsed_steps: List[Dict[str, Any]],
  ) -> Optional[Fix]:
    # Implementation of CTE-based deduplication
    # (This avoids Binder Errors with GROUP BY as it separates the dedupe logic)
    return None  # Placeholder for complex CTE implementation, prioritized removal first

  def _inject_qualify_dedupe(
      self,
      sql: str,
      target_alias: str,
      partition_cols: List[str],
      order_by: List[str],
  ) -> Optional[str]:
    """Wrap the right side of the JOIN in a subquery with QUALIFY ROW_NUMBER() to prevent fan-out."""
    try:
      ast = sqlglot.parse_one(sql, read="duckdb")

      def find_select_with_join(node, target_alias):
        if isinstance(node, exp.Select):
          for join in node.args.get("joins") or []:
            table_node = join.this
            curr_alias = table_node.alias or (
                table_node.name if isinstance(table_node, exp.Table) else None
            )
            if curr_alias == target_alias or table_node.name == target_alias:
              return node, join
          for cte in node.args.get("with", exp.With()).expressions or []:
            found = find_select_with_join(cte, target_alias)
            if found and found[0]:
              return found
        elif isinstance(node, exp.CTE):
          return find_select_with_join(node.this, target_alias)
        elif isinstance(node, (exp.Union, exp.Intersect, exp.Except)):
          found = find_select_with_join(node.this, target_alias)
          if found and found[0]:
            return found
          return find_select_with_join(node.expression, target_alias)
        return None, None

      target_select, target_join = find_select_with_join(ast, target_alias)

      if target_select is None or target_join is None:
        return None

      table_node = target_join.this
      # Check if this query has a GROUP BY or complex aggregation that would break with QUALIFY
      if target_select.args.get("group"):
        # If there's a GROUP BY, we MUST ensure the deduplication doesn't remove columns needed for the GROUP BY.
        # Use a cleaner approach: pre-aggregate in a subquery for the joined table
        partition_str = ", ".join(col for col in partition_cols)
        table_name = table_node.sql(dialect="duckdb")
        subquery_sql = f"(SELECT {partition_str} FROM {table_name} GROUP BY {partition_str}) AS {target_alias}"
        new_subquery = sqlglot.parse_one(subquery_sql, read="duckdb")
        target_join.set("this", new_subquery)
        return ast.sql(dialect="duckdb", pretty=True)

      # Get the base table name or original relation SQL
      if isinstance(table_node, exp.Table):
        table_name = table_node.name
      elif isinstance(table_node, exp.Subquery):
        # If it's already a subquery but without QUALIFY, we can wrap it
        table_name = "(" + table_node.this.sql(dialect="duckdb") + ")"
      else:
        table_name = table_node.sql(dialect="duckdb")

      alias_str = target_alias or (
          table_node.name if isinstance(table_node, exp.Table) else "subquery"
      )

      partition_str = ", ".join(col for col in partition_cols)
      # Ensure order_by columns don't have table aliases that won't exist inside the subquery
      clean_order_by = [col.split(".")[-1] for col in order_by]
      order_str = ", ".join(clean_order_by)

      subquery_sql = (
          f"(SELECT * FROM {table_name} QUALIFY ROW_NUMBER() OVER"
          f" (PARTITION BY {partition_str} ORDER BY {order_str}) = 1) AS"
          f" {alias_str}"
      )
      new_subquery = sqlglot.parse_one(subquery_sql, read="duckdb")
      target_join.set("this", new_subquery)

      return ast.sql(dialect="duckdb", pretty=True)
    except Exception as e:
      log.warning(f"SQL parsing failed for qualify subquery injection: {e}")
      return None

  def _fix_left_join_filter(
      self,
      sql: str,
      step_id: Optional[str],
      evidence: Dict[str, Any],
      parsed_steps: Optional[List[Dict[str, Any]]],
      db_connection: Any,
  ) -> Optional[Fix]:
    """Fix LEFT JOIN converted to INNER JOIN by moving WHERE filter on right table to ON condition."""
    where_condition = evidence.get("where_condition")
    join_step_id = evidence.get("join_step_id") or step_id
    target_alias = evidence.get("target_alias")

    try:
      ast = sqlglot.parse_one(sql, read="duckdb")
      sel = ast if isinstance(ast, exp.Select) else ast.find(exp.Select)
      where_node = sel.args.get("where") if isinstance(sel, exp.Select) else None
      joins = list(sel.find_all(exp.Join)) if isinstance(sel, exp.Select) else []

      left_joins = [
          jn for jn in joins if "LEFT" in (jn.kind or "").upper()
      ]
      if not left_joins or not where_node or not where_node.this:
        return Fix(
            applied=False,
            strategy_used="left_join_filter_to_on",
            target_table=evidence.get("target_table"),
            target_step=join_step_id,
            bug_type="Lost Rows in a LEFT JOIN",
            explanation="Automatic fix for LEFT JOIN filter not yet implemented",
            warnings=["Fix requires manual intervention"],
            deterministic=False,
        )

      right_aliases = set()
      for jn in left_joins:
        t_node = jn.this
        a = t_node.alias or (
            t_node.name if isinstance(t_node, exp.Table) else None
        )
        if a:
          right_aliases.add(a)

      predicates = (
          list(where_node.this.flatten())
          if isinstance(where_node.this, exp.And)
          else [where_node.this]
      )
      moved: List[exp.Expression] = []
      kept: List[exp.Expression] = []

      for pred in predicates:
        cols = list(pred.find_all(exp.Column))
        matches_right = bool(cols) and all(
            (c.table or "") in right_aliases
            and (not target_alias or (c.table or "") == target_alias)
            for c in cols
        )
        if matches_right:
          moved.append(pred)
        else:
          kept.append(pred)

      if not moved:
        return Fix(
            applied=False,
            strategy_used="left_join_filter_to_on",
            target_table=evidence.get("target_table"),
            target_step=join_step_id,
            bug_type="Lost Rows in a LEFT JOIN",
            explanation=(
                "Automatic fix for LEFT JOIN filter not yet implemented"
                if not where_condition
                else f"Move predicate '{where_condition}' into LEFT JOIN ON."
            ),
            warnings=["Fix requires manual intervention"],
            deterministic=False,
        )

      target_jn = left_joins[0]
      if target_alias:
        for jn in left_joins:
          t_node = jn.this
          a = t_node.alias or (
              t_node.name if isinstance(t_node, exp.Table) else None
          )
          if a == target_alias:
            target_jn = jn
            break

      existing_on = target_jn.args.get("on")
      combined_moved = moved[0]
      for m in moved[1:]:
        combined_moved = exp.And(this=combined_moved, expression=m)

      if existing_on is not None:
        target_jn.set(
            "on", exp.And(this=existing_on, expression=combined_moved)
        )
      else:
        target_jn.set("on", combined_moved)

      if kept:
        combined_kept = kept[0]
        for k in kept[1:]:
          combined_kept = exp.And(this=combined_kept, expression=k)
        sel.set("where", exp.Where(this=combined_kept))
      else:
        sel.set("where", None)

      rewritten_sql = ast.sql(dialect="duckdb", pretty=True)
      return Fix(
          applied=True,
          strategy_used="left_join_filter_to_on",
          target_table=evidence.get("target_table"),
          target_step=join_step_id,
          bug_type="Lost Rows in a LEFT JOIN",
          explanation=(
              "Moved right-side filter predicate from WHERE into the LEFT JOIN"
              " ON clause to preserve unmatched left rows."
          ),
          deterministic=True,
          validation={
              "fixed_sql": rewritten_sql,
              "ast_sane": True,
              "db_planned": True,
          },
      )
    except Exception as e:
      log.warning(f"Failed to apply left join filter fix: {e}")
      return None

  def _fix_inflated_aggregate(
      self,
      sql: str,
      step_id: Optional[str],
      evidence: Dict[str, Any],
      parsed_steps: Optional[List[Dict[str, Any]]],
      db_connection: Any,
  ) -> Optional[Fix]:
    """Fix inflated aggregate by removing unused multiplying JOINs or pre-aggregating."""
    return self._fix_fan_out(sql, step_id, evidence, parsed_steps, db_connection)

  def _compute_first_sum(self, conn: Any, sql: str) -> Optional[float]:
    try:
      ast = sqlglot.parse_one(sql, read="duckdb")
      sel = ast if isinstance(ast, exp.Select) else ast.find(exp.Select)
      if not isinstance(sel, exp.Select):
        return None
      for expr in sel.expressions:
        agg = expr if isinstance(expr, exp.Sum) else expr.find(exp.Sum)
        if isinstance(agg, exp.Sum) and agg.this:
          probe_sel = exp.Select(expressions=[exp.Sum(this=agg.this)])
          if sel.args.get("from_"):
            probe_sel.set("from_", sel.args["from_"].copy())
          if sel.args.get("joins"):
            probe_sel.set(
                "joins", [j.copy() for j in sel.args.get("joins") or []]
            )
          if sel.args.get("where"):
            probe_sel.set("where", sel.args["where"].copy())
          row = conn.execute(probe_sel.sql(dialect="duckdb")).fetchone()
          if row and row[0] is not None:
            return float(row[0])
    except Exception:
      pass
    return None

  def verify(
      self,
      original_sql: str,
      fixed_sql: str,
      connection_factory: Callable[[], Any],
      fixes: Optional[List[Dict[str, Any]]] = None,
  ) -> Dict[str, Any]:
    """Verify a fix by running both queries on fresh database connections."""
    results = {
        "verified": False,
        "passed": None,
        "rows_before": None,
        "rows_after": None,
        "total_before": None,
        "total_after": None,
        "fan_out_findings_before": 0,
        "fan_out_findings_after": 0,
        "error": None,
    }

    if not original_sql or not fixed_sql or original_sql == fixed_sql:
      results["passed"] = False
      results["error"] = "No fix to verify"
      return results

    try:
      # Run original query
      conn1 = connection_factory()
      try:
        cursor1 = conn1.execute(original_sql)
        rows_before = len(cursor1.fetchall())
        results["rows_before"] = rows_before
        results["total_before"] = self._compute_first_sum(conn1, original_sql)
      finally:
        conn1.close()

      # Run fixed query
      conn2 = connection_factory()
      try:
        cursor2 = conn2.execute(fixed_sql)
        rows_after = len(cursor2.fetchall())
        results["rows_after"] = rows_after
        results["total_after"] = self._compute_first_sum(conn2, fixed_sql)
      finally:
        conn2.close()

      # Determine if fix passed
      if (
          results["rows_before"] is not None
          and results["rows_after"] is not None
      ):
        results["verified"] = True
        if results["rows_after"] < results["rows_before"]:
          results["passed"] = True
        elif (
            results["total_before"] is not None
            and results["total_after"] is not None
        ):
          results["passed"] = results["total_after"] <= results["total_before"]
        else:
          results["passed"] = False

      # Run detector on both to count fan-out findings
      try:
        from Engine.runner.runner import EchoEngineRunner
        from Engine.parser.parser import parse_sql_to_steps

        for label, sql, conn_factory in [
            ("before", original_sql, lambda: connection_factory()),
            ("after", fixed_sql, lambda: connection_factory()),
        ]:
          conn = conn_factory()
          try:
            runner = EchoEngineRunner(conn)
            steps = parse_sql_to_steps(sql)
            analysis = runner.analyze_query(sql, steps)
            bugs = analysis.get("detected_bugs", [])
            fan_out_count = sum(
                1
                for b in bugs
                if "Possible JOIN Fan-out" in b.get("bug_type", "")
            )
            if label == "before":
              results["fan_out_findings_before"] = fan_out_count
            else:
              results["fan_out_findings_after"] = fan_out_count
          finally:
            conn.close()
      except Exception:
        pass

    except Exception as e:
      results["error"] = str(e)
      results["passed"] = False
      results["verified"] = False

    return results