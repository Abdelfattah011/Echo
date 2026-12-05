"""Quote- and comment-aware SQL tokenizer (not a regex over the whole text).

Strings, quoted identifiers and comments are real tokens, so keywords inside them are never
analysed. Unclosed strings / identifiers / comments become explicit error tokens.
"""
import bisect
import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

_NUMBER = re.compile(r"(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?")
_WORD = re.compile(r"[^\W\d]\w*", re.UNICODE)
_PARAM = re.compile(r"(?:@@?|\$|:)\w+|\?")
_OPS = ["===", "!==", "<=>", "->>", "<>", "!=", "<=", ">=", "=<", "=>", "||", "::", "==", "->", "=!", "<<", ">>"]
_SINGLE_OPS = set("=<>+-*/%|&^~!")
_PUNCT = set("(),;.[]{}")


@dataclass(frozen=True)
class Tok:
    kind: str   # WORD NUMBER STRING QIDENT OP PUNCT PARAM UNCLOSED_STRING UNCLOSED_QIDENT UNCLOSED_COMMENT OTHER
    text: str
    start: int
    end: int
    line: int
    col: int

    @property
    def up(self) -> str:
        return self.text.upper()


def tokenize(sql: str) -> List[Tok]:
    toks: List[Tok] = []
    n = len(sql)
    line_starts = [0] + [m.end() for m in re.finditer(r"\n", sql)]

    def add(kind, i, j):
        ln = bisect.bisect_right(line_starts, i) - 1
        toks.append(Tok(kind, sql[i:j], i, j, ln + 1, i - line_starts[ln] + 1))

    i = 0
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j == -1 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j == -1:
                add("UNCLOSED_COMMENT", i, n)
                i = n
            else:
                i = j + 2
        elif c in "'\"`":
            j = i + 1
            closed = False
            while j < n:
                k = sql.find(c, j)
                if k == -1:
                    break
                if k + 1 < n and sql[k + 1] == c:  # doubled quote = escaped quote
                    j = k + 2
                    continue
                j, closed = k + 1, True
                break
            if closed:
                add("STRING" if c == "'" else "QIDENT", i, j)
                i = j
            else:
                add("UNCLOSED_STRING" if c == "'" else "UNCLOSED_QIDENT", i, n)
                i = n
        else:
            m = _NUMBER.match(sql, i) if (c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit())) else None
            if m:
                add("NUMBER", i, m.end())
                i = m.end()
                continue
            op = next((o for o in _OPS if sql.startswith(o, i)), None)
            if op:
                add("OP", i, i + len(op))
                i += len(op)
                continue
            m = _PARAM.match(sql, i) if c in "@$:?" else None
            if m:
                add("PARAM", i, m.end())
                i = m.end()
                continue
            m = _WORD.match(sql, i)
            if m:
                add("WORD", i, m.end())
                i = m.end()
            elif c in _SINGLE_OPS:
                add("OP", i, i + 1)
                i += 1
            elif c in _PUNCT:
                add("PUNCT", i, i + 1)
                i += 1
            else:
                add("OTHER", i, i + 1)
                i += 1
    return toks


def split_statements(sql: str) -> List[Tuple[int, int]]:
    """Character ranges (start, end) of each statement, without the ';' separator."""
    toks = tokenize(sql)
    ranges, first, last = [], None, None
    for t in toks:
        if t.kind == "PUNCT" and t.text == ";":
            if first is not None:
                ranges.append((first.start, last.end))
            first = last = None
        else:
            if first is None:
                first = t
            last = t
    if first is not None:
        ranges.append((first.start, last.end))
    return ranges


def paren_info(toks: List[Tok]):
    """depth per token ('(' and ')' belong to the OUTER level), match map, unmatched opens/closes."""
    depth: List[int] = []
    stack: List[int] = []
    match: Dict[int, int] = {}
    unmatched_close: List[int] = []
    for i, t in enumerate(toks):
        if t.kind == "PUNCT" and t.text == "(":
            depth.append(len(stack))
            stack.append(i)
        elif t.kind == "PUNCT" and t.text == ")":
            if stack:
                o = stack.pop()
                match[o] = i
                match[i] = o
                depth.append(len(stack))
            else:
                unmatched_close.append(i)
                depth.append(0)
        else:
            depth.append(len(stack))
    return depth, match, list(stack), unmatched_close