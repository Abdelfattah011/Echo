"""Public entry point: analyze(sql, schema=None, dialect="sqlite") -> structured result dict.

Key design change (Universal SQL Analyzer):
- Syntax validation NEVER requires a schema. It uses sqlglot directly (see engine.syntax_check).
- Semantic / schema validation runs ONLY when a real Schema object is supplied.
- When schema is missing, analysis still proceeds and a non-blocking hint is added.
"""

import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional

from . import oracle
from .lexer import split_statements
from .rules import AUTO_FIX_THRESHOLD, Issue, Rules, Stmt, keyword_typo_issue
from .schema import Schema

# --------------------------------------------------------------------------- #
# New: schema-free syntax check
# --------------------------------------------------------------------------- #
from Engine.syntax_check import is_syntax_valid, detect_dialect  # noqa: E402

log = logging.getLogger("echo.analyzer")
MAX_FIX_ROUNDS = 12
MAX_SQL_CHARS = 200_000
SEV_RANK = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}


def _validator(dialect, schema):
    """Pure syntax validator — works with or without a schema."""
    return lambda s: is_syntax_valid(s, dialect)


def _full_validator(dialect, schema):
    """Semantic + schema validator — only meaningful when a schema exists."""
    def check(s):
        r = oracle.full_check(s, dialect, schema)
        if r.ok is None:
            return None
        if r.ok or (r.category == "schema" and (schema is None or schema.is_empty)):
            return True
        return False
    return check


def _detect(sql, schema, dialect) -> List[Issue]:
    st = Stmt(sql, schema, dialect, _validator(dialect, schema), _full_validator(dialect, schema))
    issues = Rules(st).run()
    if not any(i.confirmed and i.category == "syntax" for i in issues):
        try:
            typo = keyword_typo_issue(st)
            if typo:
                issues.append(typo)
        except Exception:  # noqa: BLE001
            log.exception("keyword typo detection failed")
    return issues


def _oracle_issues(sql, schema, dialect, schema_complete, existing: List[Issue]) -> List[Issue]:
    """Whatever the real engine (EXPLAIN) still rejects after the rules ran."""
    r = oracle.full_check(sql, dialect, schema)
    if r.ok is not False:
        return []
    have_schema = schema is not None and not schema.is_empty
    line = col = None
    if r.near:
        m = re.search(re.escape(r.near), sql, re.I)
        if m:
            pre = sql[:m.start()]
            line, col = pre.count("\n") + 1, m.start() - (pre.rfind("\n") + 1) + 1
    if any(i.confirmed and i.category == "syntax" for i in existing):
        return []  # the statement is already known to be broken: engine follow-up errors are noise
    if r.category == "schema":
        if not have_schema:   # cannot verify without a schema: never a confirmed error
            return []
        return [Issue(r.code, "schema", "High", f"{r.message}. The supplied schema has no such object.",
                      schema_complete, line, col, needs_input="Check the name against the schema, or supply the complete schema.",
                      source="engine")]
    same = {"aggregate_misuse": "aggregate_in_where"}
    if any(i.code in (r.code, same.get(r.code)) or (r.category == "syntax" and i.category == "syntax" and i.confirmed) for i in existing):
        return []
    cat = "syntax" if r.category == "syntax" else "semantic"
    return [Issue(r.code, cat, "High", f"Database engine rejects the statement: {r.message}.", True, line, col,
                  needs_input="No safe automatic repair; please review this part of the query.", source="engine")]


def _repair(sql, schema, dialect):
    """Apply confident fixes one at a time (re-analysing after each) until nothing more can be fixed."""
    applied, seen, cur = [], {sql}, sql
    engine_ok = _full_validator(dialect, schema)
    for _ in range(MAX_FIX_ROUNDS):
        issues = _detect(cur, schema, dialect)
        # When no schema is available, fall back to pure syntax validation so repairs are still suggested.
        engine_accepts = engine_ok(cur) is True if schema is not None else is_syntax_valid(cur, dialect)
        fix = next((i for i in sorted(issues, key=lambda i: SEV_RANK.get(i.severity, 9))
                    if i.confirmed and i.fixed_sql and i.fix_confidence >= AUTO_FIX_THRESHOLD
                    and not (engine_accepts and i.category == "syntax")
                    and i.fixed_sql != cur and i.fixed_sql not in seen), None)
        if fix is None:
            break
        applied.append(fix)
        cur = fix.fixed_sql
        seen.add(cur)
    return cur, applied


def _finish(piece, schema, dialect, schema_complete):
    """Checks on one final single statement: remaining issues, unapplied suggestions, validation."""
    remaining = _detect(piece, schema, dialect)
    remaining += _oracle_issues(piece, schema, dialect, schema_complete, remaining)
    suggestions = [{"code": i.code, "sql": i.fixed_sql, "confidence": i.fix_confidence, "note": i.fix_note,
                    "needs_input": i.needs_input} for i in remaining if i.fixed_sql and i.fixed_sql != piece]
    check = oracle.full_check(piece, dialect, schema)
    if check.ok is True:
        validation = {"status": "valid", "method": check.method}
    elif check.ok is False and check.category == "schema" and (schema is None or schema.is_empty):
        validation = {"status": "valid_syntax", "method": check.method,
                      "detail": "Syntax is valid; table/column names could not be verified without a schema."}
    elif check.ok is False:
        validation = {"status": "invalid", "method": check.method, "detail": check.message, "category": check.category}
    else:
        validation = {"status": "unavailable", "method": check.method,
                      "detail": check.message or "No validator for this dialect (install sqlglot)."}
    return remaining, suggestions, validation


def _analyze_statement(sql, schema, dialect, schema_complete) -> Dict[str, Any]:
    original = _detect(sql, schema, dialect)
    original += _oracle_issues(sql, schema, dialect, schema_complete, original)
    fixed, applied = _repair(sql, schema, dialect)
    pieces = [fixed[a:b] for a, b in split_statements(fixed)] or [fixed]  # a fix may split one statement in two
    remaining, suggestions, validations = [], [], []
    for piece in pieces:
        r, s_, v = _finish(piece, schema, dialect, schema_complete)
        remaining += r; suggestions += s_; validations.append(v)
    bad = [v for v in validations if v["status"] == "invalid"]
    partial = None
    if fixed != sql and any(v["status"] == "invalid" and v.get("category") == "syntax" for v in validations):
        # the repaired text still does not parse: never present it as the corrected query
        partial, fixed, applied_partial = fixed, sql, applied
        applied = []
        remaining, suggestions, v0 = _finish(sql, schema, dialect, schema_complete)
        validation = v0
        return {"issues": original, "fixed": fixed, "applied": applied, "remaining": remaining,
                "suggestions": suggestions, "validation": validation,
                "partial": partial, "partial_applied": applied_partial}
    if bad:
        validation = bad[0]
    elif all(v["status"] == "valid" for v in validations):
        validation = validations[0]
    else:
        validation = next((v for v in validations if v["status"] != "valid"), validations[0])
    return {"issues": original, "fixed": fixed, "applied": applied, "remaining": remaining,
            "suggestions": suggestions, "validation": validation}


# --------------------------------------------------------------------------- #
# Hint text when schema is missing (non-blocking, informational only)
# --------------------------------------------------------------------------- #
SCHEMA_HINT = (
    "Tip: Provide your CREATE TABLE statements or connect a database to enable deeper schema validation, "
    "including table names, column names, data types, and relationships."
)


def analyze(sql: str, schema: Optional[Schema] = None, dialect: str = "sqlite", schema_complete: bool = True,
            requirement: Optional[str] = None,
            llm: Optional[Callable[[str], str]] = None) -> Dict[str, Any]:
    """Analyse one SQL string (one or many statements). Never raises; never executes the SQL."""
    dialect = (dialect or "sqlite").lower()
    dialect = {"postgresql": "postgres", "tsql": "mssql", "sqlserver": "mssql"}.get(dialect, dialect)
    base = {"status": "ok", "error_type": None, "dialect": dialect, "original_query": sql, "fixed_query": sql,
            "errors": [], "applied_fixes": [], "remaining_issues": [], "suggested_fixes": [], "explanation": "",
            "confidence": 1.0, "requires_schema": False, "needs_input": [], "validation": {"status": "unavailable"},
            "hints": []}
    try:
        if dialect not in oracle.DIALECTS:
            raise ValueError(f"Unsupported dialect '{dialect}'. Use one of {', '.join(oracle.DIALECTS)}.")
        if not (sql or "").strip():
            raise ValueError("The SQL is empty.")
        if len(sql) > MAX_SQL_CHARS:
            raise ValueError("The SQL is too large to analyse.")
        ranges = split_statements(sql) or [(0, len(sql))]
        errors, applied, remaining, sugg, asks, validations = [], [], [], [], [], []
        pieces, last, fixed_script = [], 0, sql
        replacements, partials = [], []
        for n, (a, b) in enumerate(ranges, 1):
            res = _analyze_statement(sql[a:b], schema, dialect, schema_complete)
            for i in res["issues"]:
                d = i.to_dict(); d["statement"] = n; errors.append(d)
            for i in res["applied"]:
                applied.append({"statement": n, "code": i.code, "note": i.fix_note, "confidence": i.fix_confidence})
            for i in res["remaining"]:
                d = i.to_dict(); d["statement"] = n; remaining.append(d)
                if i.needs_input:
                    asks.append(i.needs_input)
            for s in res["suggestions"]:
                s["statement"] = n; sugg.append(s)
            validations.append(res["validation"])
            replacements.append((a, b, res["fixed"]))
            if res.get("partial"):
                partials.append({"statement": n, "partial_fix": res["partial"],
                                 "steps": [i.fix_note for i in res["partial_applied"] if i.fix_note],
                                 "still_invalid": res["validation"].get("detail")})
        for a, b, text in sorted(replacements, reverse=True):
            fixed_script = fixed_script[:a] + text + fixed_script[b:]

        # Also consider LLM suggestions for fixing (not just remaining issues)
        if llm is not None:
            llm_results = llm_review(fixed_script, schema, requirement, llm, dialect)
            for d in llm_results:
                if d.get("suggestion") and d["suggestion"].get("confidence", 0) >= 0.7:
                    # Apply high-confidence LLM fixes (lowered threshold for LLM since they're oracle-validated)
                    fix_issue = d["suggestion"]
                    fixed_script = fix_issue["sql"]
                    applied.append({"code": fix_issue["code"], "note": fix_issue["note"], "confidence": fix_issue["confidence"]})
                    # Re-analyze after LLM fix
                    issues = _detect(fixed_script, schema, dialect)
                    # ... could iterate, but for now just apply one
                remaining.append(d["issue"]);
                if d.get("suggestion") and d["suggestion"].get("confidence", 0) < 0.7:
                    sugg.append(d["suggestion"])
        confirmed = [e for e in errors if e["confirmed"]]
        top = min(errors, key=lambda e: SEV_RANK.get(e["severity"], 9)) if errors else None
        status = "error" if confirmed else ("warning" if errors else "ok")
        explanation = " ".join(a_["note"] for a_ in applied if a_["note"])
        if not applied and top:
            explanation = top["message"]
        bad = [v for v in validations if v["status"] == "invalid"]

        # Non-blocking hint when schema is missing.
        if schema is None or schema.is_empty:
            base["hints"].append(SCHEMA_HINT)

        base.update({
            "status": status, "error_type": (min(confirmed or errors, key=lambda e: SEV_RANK.get(e["severity"], 9))["category"]
                                             if errors else None),
            "fixed_query": fixed_script, "errors": errors, "applied_fixes": applied, "remaining_issues": remaining,
            "suggested_fixes": sugg, "explanation": explanation,
            "confidence": round(min([a_["confidence"] for a_ in applied], default=1.0), 2),
            "requires_schema": schema is None or schema.is_empty,
            "needs_input": list(dict.fromkeys(asks)),
            "validation": bad[0] if bad else (validations[0] if len(validations) == 1 else
                                              {"status": "valid" if all(v["status"] == "valid" for v in validations) else "partial",
                                               "method": validations[0].get("method")}),
            "statements": len(ranges), "partial_fixes": partials,
        })
    except Exception as exc:  # noqa: BLE001 - useful message, never a traceback
        (log.warning if isinstance(exc, ValueError) else log.exception)("analyze failed: %s", exc)
        base.update({"status": "error", "error_type": "engine",
                     "errors": [{"code": "analysis_failed", "category": "engine", "severity": "High", "confirmed": True,
                                 "message": str(exc) if isinstance(exc, ValueError) else f"Analysis failed: {type(exc).__name__}",
                                 "line": None, "column": None, "source": "engine"}]})
    return base


# --------------------------------------------------------------------------- #
# Optional LLM review: structured JSON in, validated JSON out
# --------------------------------------------------------------------------- #
PROMPT = """You review SQL. Dialect: {dialect}.
Schema (authoritative, do not invent tables or columns):
{schema}
User requirement: {requirement}
SQL:
{sql}

Return ONLY JSON: {{"issues":[{{"message":str,"kind":"syntax|semantic|logical","confirmed":bool,
"fixed_query":str|null,"explanation":str,"confidence":0..1}}]}}
Mark an issue confirmed only if the SQL is provably wrong. Unusual-looking SQL is not an error."""


def _schema_text(schema: Optional[Schema]) -> str:
    if not schema or schema.is_empty:
        return "(not available)"
    return "\n".join(f"{t.name}({', '.join(c.name + ' ' + c.type for c in t.columns)})" for t in schema.tables.values())


def llm_review(sql, schema, requirement, call_llm, dialect="sqlite") -> List[Dict[str, Any]]:
    """Ask an LLM for extra logical findings. Handles timeouts / invalid JSON; rejects any fix that does
    not validate or that mentions tables outside the schema. Findings are never 'confirmed' by the LLM alone."""
    try:
        raw = call_llm(PROMPT.format(dialect=dialect, schema=_schema_text(schema), requirement=requirement or "(none given)", sql=sql))
        text = raw.strip()
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
        data = json.loads(text)
        items = data["issues"] if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
    except Exception as exc:  # noqa: BLE001 - timeout, bad JSON, provider error
        log.warning("LLM review skipped: %s", type(exc).__name__)
        return []
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("message"):
            continue
        fixed = it.get("fixed_query")
        conf = it.get("confidence")
        conf = float(conf) if isinstance(conf, (int, float)) and 0 <= conf <= 1 else 0.5
        suggestion = None
        if isinstance(fixed, str) and fixed.strip() and fixed.strip() != sql.strip():
            ok = oracle.full_check(fixed, dialect, schema)
            if ok.ok is True:
                suggestion = {"code": "llm_fix", "sql": fixed, "confidence": min(conf, 0.7),
                              "note": it.get("explanation"), "needs_input": "Review: suggested by the LLM."}
            else:
                log.info("LLM fix rejected (does not validate): %s", ok.message)
        issue = Issue("llm_" + str(it.get("kind", "logical")), str(it.get("kind", "logical")), "Low" if conf < 0.7 else "Medium",
                      str(it["message"]), False, source="llm").to_dict()
        out.append({"issue": issue, "suggestion": suggestion})
    return out
