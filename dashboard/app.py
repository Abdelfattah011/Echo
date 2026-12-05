"""ECHO dashboard: ONE file.   Run:  streamlit run echo_dashboard.py

Flow: editor -> /investigate + /fix (verify) -> explainer -> panels.
Slots (search for "SLOT n"): 1 Existing dashboard, 2 Parser, 3 Runner, 4 Base detector,
5 Fan-out detector, 6 General detector, 7 Fixer & proof, 8 Explainer, 9 FastAPI client.

session_state contract:
    analysis      /investigate payload     fix_result   normalised /fix payload
    verification  verify() metrics         explanation  explainer output
    api_error     last error message
"""
import os
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
import difflib
import html
import importlib
import math
import os
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import altair as alt
import pandas as pd
import requests
import sqlglot
import streamlit as st
from sqlglot import expressions as exp

import sys as _sys
from pathlib import Path as _Path

for _root in _Path(__file__).resolve().parents:  # make `Engine` importable whatever the working directory is
    if (_root / "Engine").is_dir():
        if str(_root) not in _sys.path:
            _sys.path.insert(0, str(_root))
        break

try:  # SQL checker (syntax / schema / dialect). Optional: the dashboard works without it.
    from Engine.analyzer import Schema as SqlSchema, analyze as sql_analyze
    from Engine.analyzer.streamlit_panel import render_sql_check
    SQL_CHECK_ERROR = None
except Exception as _err:  # noqa: BLE001 - the checker is optional; show WHY it is missing instead of hiding it
    SqlSchema = sql_analyze = render_sql_check = None
    SQL_CHECK_ERROR = f"{type(_err).__name__}: {_err}"

st.set_page_config(
    page_title="ECHO | SQL Debugging & Proof",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="expanded",
)

DEFAULT_SQL = """SELECT
    o.status,
    SUM(o.amount) AS total
FROM orders o
JOIN customers c ON o.customer_id = c.customer_id
JOIN customer_addresses a ON c.customer_id = a.customer_id
GROUP BY o.status"""
NO_TOTAL = "N/A (no numeric columns)"
STEPS_PER_ROW = 4

# =====================================================================
# SHARED HELPERS (ANSI stripping, safe casts, formatting)
# =====================================================================
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")


def strip_ansi(value: Any) -> str:
    return _ANSI.sub("", "" if value is None else str(value))


def as_dict(v: Any) -> Dict[str, Any]:
    return v if isinstance(v, dict) else {}


def as_list(v: Any) -> List[Any]:
    return v if isinstance(v, list) else []


def to_plain(obj: Any) -> Any:
    """Turn pydantic models / dataclass-like results into plain dicts (in-process engine)."""
    if obj is None or isinstance(obj, (dict, list, str, int, float, bool)):
        return obj
    for attr in ("model_dump", "dict", "to_dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:  # noqa: BLE001
                continue
    return obj


def esc(v: Any, fallback: str = "") -> str:
    text = strip_ansi(v).strip()
    return html.escape(text) if text else fallback


def num(v: Any) -> Optional[float]:
    """Finite number or None (bool, NaN, inf, strings are rejected)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, Decimal)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def fmt(v: Any, empty: str = "N/A") -> str:
    n = num(v)
    if n is None:
        return empty
    return f"{int(n):,}" if n == int(n) else f"{n:,.2f}"


def delta_badge(before: Any, after: Any, unit: str = "") -> str:
    b, a = num(before), num(after)
    if b is None or a is None:
        return ""
    d = a - b
    sign = "+" if d > 0 else ("−" if d < 0 else "±")
    return f"<span class='delta'>{sign}{fmt(abs(d))}{unit}</span>"


def suspicious_step_id(analysis: Dict[str, Any]) -> Optional[str]:
    """Id of the first suspicious step, whatever shape the engine used (str or dict)."""
    value = analysis.get("first_suspicious_step")
    if isinstance(value, dict):
        value = value.get("step_id")
    if not value:
        for bug in as_list(analysis.get("detected_bugs")):
            if isinstance(bug, dict) and bug.get("suspicious_step_id"):
                value = bug.get("suspicious_step_id")
                break
    text = strip_ansi(value).strip() if value else ""
    return text or None


# =====================================================================
# SLOT 1: EXISTING DASHBOARD
# =====================================================================
# In: analysis (the /investigate payload). Paste/replace your step-trace grid, chart and
# any extra views here. It is rendered once, inside the "Step trace" section.
# --- START EXISTING DASHBOARD CODE ---
def render_existing_dashboard(analysis: Dict[str, Any]) -> None:
    traces = [s for s in as_list(analysis.get("step_trace")) if isinstance(s, dict)]
    if not traces:
        st.info("No execution step traces returned from the engine runner.")
        return
    suspect = suspicious_step_id(analysis)
    for start in range(0, len(traces), STEPS_PER_ROW):
        cols = st.columns(STEPS_PER_ROW, gap="medium")
        for i, step in enumerate(traces[start : start + STEPS_PER_ROW]):
            failed = step.get("status") == "failed"
            flagged = bool(suspect) and strip_ansi(step.get("step_id")) == suspect
            ms = step.get("execution_time_ms")
            err = f"<div class='tc-err'><b>Error:</b> {esc(step.get('error'))}</div>" if failed else ""
            css = "failed" if (failed or flagged) else "ok"
            label = "FAILED" if failed else ("SUSPICIOUS" if flagged else esc(step.get("step_type"), "STEP"))
            with cols[i]:
                st.markdown(
                    f"<div class='trace-card {css}'>"
                    f"<div class='tc-top'><span>{label}</span>"
                    f"<span class='cy'>⚡ {f'{esc(ms)}ms' if ms is not None else '—'}</span></div>"
                    f"<div class='tc-title'>{esc(step.get('step_id'))}</div>"
                    f"<div class='tc-rows'>{fmt(step.get('row_count'), '—')}</div>"
                    f"<div class='mono dim'>ROW COUNT</div>{err}</div>",
                    unsafe_allow_html=True,
                )
    valid = [
        (i, s) for i, s in enumerate(traces)
        if num(s.get("row_count")) is not None and s.get("status") == "success"
    ]
    if not valid:
        return
    try:
        # Only plain scalar columns go to Altair: raw step dicts hold nested payloads it cannot serialise.
        df = pd.DataFrame(
            [
                {
                    "step_id": strip_ansi(s.get("step_id")) or f"step_{i + 1}",
                    "step_type": strip_ansi(s.get("step_type")),
                    "row_count": num(s.get("row_count")),
                    "execution_time_ms": num(s.get("execution_time_ms")),
                    "flag": "suspicious"
                    if suspect and strip_ansi(s.get("step_id")) == suspect
                    else "normal",
                }
                for i, s in valid
            ]
        )
        chart = (
            alt.Chart(df)
            .mark_bar(cornerRadiusTopLeft=8, cornerRadiusTopRight=8, size=44)
            .encode(
                x=alt.X("step_id:N", sort=None, title=None, axis=alt.Axis(labelAngle=-15, labelColor="#a0abc2")),
                y=alt.Y("row_count:Q", title="Row count", axis=alt.Axis(labelColor="#a0abc2", titleColor="#8b95ad")),
                color=alt.Color(
                    "flag:N",
                    scale=alt.Scale(domain=["normal", "suspicious"], range=["#58e6d9", "#ff5c75"]),
                    legend=None,
                ),
                tooltip=[
                    alt.Tooltip("step_id:N", title="Step"),
                    alt.Tooltip("step_type:N", title="Type"),
                    alt.Tooltip("row_count:Q", title="Rows", format=","),
                    alt.Tooltip("execution_time_ms:Q", title="Duration (ms)"),
                ],
            )
            .properties(height=320)
            .configure(background="transparent", view=alt.ViewConfig(stroke=None))
            .configure_axis(gridColor="#1b2438", domainColor="#2b3856", tickColor="#2b3856")
        )
        st.altair_chart(chart, use_container_width=True)
    except Exception as exc:  # noqa: BLE001
        st.caption(f"Row-count chart unavailable: {strip_ansi(exc)}")
# --- END EXISTING DASHBOARD CODE ---


# =====================================================================
# SLOT 2: PARSER
# =====================================================================
# In: sql. Out: list of step dicts or None. Sidebar preview only.
# --- START PARSER CODE / ADAPTER ---
def parser_adapter(sql: str) -> Optional[List[Dict[str, Any]]]:
    try:
        from Engine.parser.parser import parse_sql_to_steps

        return parse_sql_to_steps(sql)
    except Exception:  # noqa: BLE001
        return None
# --- END PARSER CODE / ADAPTER ---


# =====================================================================
# SLOT 3: RUNNER
# =====================================================================
# In: sql. Out: analysis dict (EchoEngineRunner.analyze_query) or None.
# Used only when "In-process engine" is on. Needs api.main importable from the project root.
# --- START RUNNER CODE / ADAPTER ---
def runner_adapter(sql: str) -> Optional[Dict[str, Any]]:
    try:
        from api.main import InvestigateRequest, investigate

        return to_plain(investigate(InvestigateRequest(sql=sql)))
    except Exception:  # noqa: BLE001
        return None
# --- END RUNNER CODE / ADAPTER ---


# =====================================================================
# SLOT 4: BASE DETECTOR
# =====================================================================
# In: one bug dict. Out: True when it belongs in the "Base" tab (runner-level findings).
# --- START BASE DETECTOR CODE / ADAPTER ---
def base_detector_adapter(bug: Dict[str, Any]) -> bool:
    name = strip_ansi(bug.get("detector")).lower()
    return "runner" in name or "base" in name or not name
# --- END BASE DETECTOR CODE / ADAPTER ---


# =====================================================================
# SLOT 5: FAN-OUT DETECTOR
# =====================================================================
# --- START FAN-OUT DETECTOR CODE / ADAPTER ---
def fanout_detector_adapter(bug: Dict[str, Any]) -> bool:
    return "fanout" in strip_ansi(bug.get("detector")).lower() or "fan-out" in strip_ansi(bug.get("bug_type")).lower()
# --- END FAN-OUT DETECTOR CODE / ADAPTER ---


# =====================================================================
# SLOT 6: GENERAL DETECTOR
# =====================================================================
# --- START GENERAL DETECTOR CODE / ADAPTER ---
_GENERAL_BUG_MARKERS = (
    "performance bottleneck",
    "silent data drop",
    "severe row loss",
    "empty source",
    "complex aggregation",
)


def general_detector_adapter(bug: Dict[str, Any]) -> bool:
    # Findings do not always carry a "detector" label, so also recognise them by bug type.
    if "general" in strip_ansi(bug.get("detector")).lower():
        return True
    bug_type = strip_ansi(bug.get("bug_type")).lower()
    return any(marker in bug_type for marker in _GENERAL_BUG_MARKERS)
# --- END GENERAL DETECTOR CODE / ADAPTER ---


def group_bugs(bugs: List[Any]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {"Fan-Out": [], "General": [], "Base": []}
    for bug in bugs:
        if not isinstance(bug, dict):
            continue
        try:
            key = "Fan-Out" if fanout_detector_adapter(bug) else "General" if general_detector_adapter(bug) else "Base"
        except Exception:  # noqa: BLE001
            key = "Base"
        groups[key].append(bug)
    return groups


# =====================================================================
# SLOT 7: FIXER & verify() PROOF
# =====================================================================
# In: raw /fix payload. Out: normalised dict (never missing keys). total_* may be None.
# verification keys: passed|verified, rows_before/after, total_before/after, failed_steps_after,
# fan_out_findings_before/after, join_rows_before/after.
# --- START FIXER & PROOF CODE / ADAPTER ---
def normalize_fix(payload: Any, sql: str) -> Dict[str, Any]:
    data = as_dict(to_plain(payload))
    ver = as_dict(data.get("verification"))
    passed = ver.get("passed", ver.get("verified"))
    return {
        "applied": bool(data.get("applied")),
        "fixed_sql": strip_ansi(data.get("fixed_sql") or sql),
        "original_sql": strip_ansi(data.get("original_sql") or sql),
        "fixes": [f for f in as_list(data.get("fixes")) if isinstance(f, dict)],
        "warnings": [strip_ansi(w) for w in as_list(data.get("warnings"))],
        "analysis": as_dict(data.get("analysis")),
        "verification": {
            "provided": bool(ver),
            "passed": passed if isinstance(passed, bool) else None,
            "rows_before": ver.get("rows_before"),
            "rows_after": ver.get("rows_after"),
            "total_before": ver.get("total_before"),
            "total_after": ver.get("total_after"),
            "failed_steps_after": as_list(ver.get("failed_steps_after")),
            "fan_out_findings_before": ver.get("fan_out_findings_before"),
            "fan_out_findings_after": ver.get("fan_out_findings_after"),
            "error": strip_ansi(ver.get("error")) if ver.get("error") else None,
            "reasons": [strip_ansi(r) for r in as_list(ver.get("reasons"))],
            "checks": as_dict(ver.get("checks")),
        },
        "input_notes": [strip_ansi(n) for n in as_list(data.get("input_notes"))],
        # --- optional proposal fields (absent in older API versions -> safe defaults) ---
        "status": str(data.get("status") or ("applied" if data.get("applied") else "none")),
        "proposed_sql": strip_ansi(data.get("proposed_sql")) if data.get("proposed_sql") else "",
        "proposals": [p for p in as_list(data.get("proposals")) if isinstance(p, dict)],
        "proposal_verification": as_dict(data.get("proposal_verification")),
    }


FIX_STATUS_LABELS = {
    "verified": ("VERIFIED FIX", "t-ok"),
    "applied_unverified": ("APPLIED • NOT VERIFIED", "t-warn"),
    "applied": ("APPLIED FIX", "t-ok"),
    "suggested": ("SUGGESTED FIX • REVIEW GRAIN / LOGIC", "t-warn"),
    "manual": ("MANUAL ACTION REQUIRED", "t-bad"),
}


def build_proposal_sql(proposed_sql: str, status: str, notes: List[str]) -> str:
    """The engine's proposed script under ECHO comment lines (stripped again on the next run)."""
    label = FIX_STATUS_LABELS.get(status, ("PROPOSAL", ""))[0]
    header = f"-- ECHO {label}: not applied automatically, review it before using it.\n"
    header += "".join(f"-- ECHO note: {_one_line(n)}\n" for n in notes[:4])
    return header + strip_echo_headers(proposed_sql)
# --- END FIXER & PROOF CODE / ADAPTER ---


# ---------------------------------------------------------------------
# Advisory SQL (shown when the engine could not apply a verified rewrite)
#
# Convergence rules: every line this builder adds starts with "-- ECHO ", leading ECHO header
# lines are stripped before anything else, trailing semicolons are normalised, and a query that
# already carries a deduplicated JOIN is returned unchanged. Pasting the advisory back into the
# editor therefore never stacks headers, never adds ";;" and never rewrites twice.
# ---------------------------------------------------------------------
_ECHO_LINE = re.compile(r"^[ \t]*--[ \t]*ECHO\b.*$")
_ECHO_HEADER = re.compile(  # legacy advisory headers, removed only at the very top of the text
    r"^[ \t]*--[ \t]*((?-i:ECHO)\b|Suggested grain-safe rewrite|Advisory SQL for|Recommendation:|"
    r"Syntax error detected|Fix the SQL syntax first)",
    re.IGNORECASE,
)
# A finding is only turned into a JOIN rewrite when it is about duplicated join keys.
_REWRITABLE_LABELS = ("fan-out", "fanout", "inflated", "duplicat")


def _one_line(value: Any) -> str:
    return " ".join(strip_ansi(value).split())


def strip_echo_headers(sql: Any) -> str:
    """Remove the comment lines ECHO itself adds (same rules as Engine.parser.strip_echo_headers).

    Whole-line ``-- ECHO ...`` comments are removed wherever they are (never inside a string or a
    block comment); legacy header lines only at the top. Everything else is left untouched.
    """
    text = strip_ansi(sql).replace("\r\n", "\n").replace("\r", "\n")
    kept: List[str] = []
    in_block, in_quote = False, None
    for line in text.split("\n"):
        if not (in_block or in_quote is not None) and _ECHO_LINE.match(line):
            continue
        kept.append(line)
        i, n = 0, len(line)
        while i < n:
            ch = line[i]
            if in_block:
                end = line.find("*/", i)
                if end == -1:
                    i = n
                else:
                    in_block, i = False, end + 2
            elif in_quote:
                if ch == in_quote:
                    if i + 1 < n and line[i + 1] == in_quote:
                        i += 2
                        continue
                    in_quote = None
                i += 1
            elif line[i:i + 2] == "--":
                i = n
            elif line[i:i + 2] == "/*":
                in_block, i = True, i + 2
            elif ch in ("'", '"', "`"):
                in_quote, i = ch, i + 1
            else:
                i += 1
    while kept and (not kept[0].strip() or _ECHO_HEADER.match(kept[0])):
        kept.pop(0)
    return "\n".join(kept).strip()


def _strip_terminators(sql: str) -> str:
    return re.sub(r"[;\s]+$", "", sql)


def _terminate(sql: str, terminator: str) -> str:
    """Append ``;`` without letting a trailing ``-- comment`` swallow it."""
    if not terminator:
        return sql
    last_line = sql.rsplit("\n", 1)[-1]
    return f"{sql}\n{terminator}" if "--" in last_line else f"{sql}{terminator}"


def _flatten_and(node: Any) -> List[Any]:
    node = node.unnest()
    if isinstance(node, exp.And):
        return _flatten_and(node.this) + _flatten_and(node.expression)
    return [node]


def _has_dedupe_join(select: Any) -> bool:
    """True when a JOIN target is already a one-row-per-key sub-query (QUALIFY or DISTINCT)."""
    for join in select.args.get("joins") or []:
        target = join.this
        if isinstance(target, exp.Subquery):
            inner = target.this
            if isinstance(inner, exp.Select) and (
                inner.args.get("qualify") is not None or inner.args.get("distinct") is not None
            ):
                return True
    return False


def inflating_join_indexes(traces: List[Any]) -> Optional[set]:
    """0-based positions (in JOIN order of the main query) of JOIN steps whose row count GREW.

    Returns None when the trace carries no usable JOIN information.
    """
    previous: Optional[float] = None
    join_index = -1
    grown: set = set()
    saw_join = False
    for step in traces:
        if not isinstance(step, dict) or step.get("status") == "failed":
            continue
        scope = str(step.get("scope") or "main")
        if "/" in scope or scope.startswith("cte:"):
            continue  # only the main query pipeline
        rows = num(step.get("row_count"))
        kind = str(step.get("step_type") or "").upper()
        if kind == "JOIN":
            saw_join = True
            join_index += 1
            if rows is not None and previous is not None and rows > previous:
                grown.add(join_index)
        if kind in ("BASE_TABLE", "JOIN", "WHERE") and rows is not None:
            previous = rows
    return grown if saw_join else None


def _select_uses_star(select: Any) -> bool:
    for item in select.expressions:
        if isinstance(item, exp.Star) or (isinstance(item, exp.Column) and item.is_star):
            return True
    return False


def _dedupe_joins(select: Any, only: Optional[set] = None) -> List[Dict[str, Any]]:
    """Reduce the chosen JOIN targets to one row per join key (AST based, columns preserved).

    * If the query never reads a column of the joined table other than its join key, the target
      becomes ``SELECT DISTINCT <keys>`` (deterministic, nothing arbitrary).
    * Otherwise it becomes ``SELECT * ... QUALIFY ROW_NUMBER() ... = 1`` so every column stays
      available (which duplicate is kept is then arbitrary).
    Returns one dict per rewritten join: {"alias", "keys", "arbitrary"}.
    """
    changes: List[Dict[str, Any]] = []
    star = _select_uses_star(select)
    for position, join in enumerate(list(select.args.get("joins") or [])):
        if only is not None and position not in only:
            continue
        target = join.this
        if not isinstance(target, exp.Table) or not target.name:
            continue
        side = str(join.side or "").upper()
        kind = str(join.kind or "").upper()
        if side in ("RIGHT", "FULL") or kind in ("CROSS", "SEMI", "ANTI", "POSITIONAL", "ASOF"):
            continue
        if join.method or join.args.get("using") or join.args.get("on") is None:
            continue
        alias = target.alias or target.name
        keys: List[str] = []
        pure_keys = True
        for cond in _flatten_and(join.args["on"]):
            if (isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column)
                    and isinstance(cond.expression, exp.Column)):
                a, b = cond.this, cond.expression
                a_right, b_right = a.table == alias, b.table == alias
                if a_right != b_right:
                    name = (a if a_right else b).name
                    if name and name not in keys:
                        keys.append(name)
                    continue
            pure_keys = False
            break
        if not pure_keys or not keys:
            continue

        key_set = set(keys)
        # Columns of the joined table other than its keys. An UNQUALIFIED column may belong to any
        # table, so it counts too: SELECT DISTINCT <keys> would otherwise drop a column the query uses.
        other_columns = [
            c for c in select.find_all(exp.Column)
            if (c.table == alias or not c.table) and c.name not in key_set
        ]
        needs_all_columns = bool(other_columns) or star
        bare = target.copy()
        bare.set("alias", None)
        relation = bare.sql(dialect="duckdb")
        alias_sql = exp.to_identifier(alias).sql(dialect="duckdb")
        key_sql = ", ".join(exp.to_identifier(k).sql(dialect="duckdb") for k in keys)
        if needs_all_columns:
            # No ORDER BY: ordering by the partition key itself would only pretend to be deterministic.
            text = (
                f"SELECT * FROM {relation} AS {alias_sql} "
                f"QUALIFY ROW_NUMBER() OVER (PARTITION BY {key_sql}) = 1"
            )
        else:
            text = f"SELECT DISTINCT {key_sql} FROM {relation} AS {alias_sql}"
        inner = sqlglot.parse_one(text, read="duckdb")
        join.set("this", inner.subquery(alias))
        changes.append({"alias": alias, "keys": keys, "arbitrary": needs_all_columns})
    return changes


def build_advisory_sql(
    raw_sql: Any,
    bug_name: str,
    suggested_fix: str,
    traces: Optional[List[Any]] = None,
    allow_rewrite: bool = True,
    reason: str = "",
) -> str:
    """Advisory SQL for a finding the engine could not fix automatically. Never raises.

    The SQL itself is only rewritten when ALL of these hold: ``allow_rewrite`` (the engine did not
    already judge the finding and refuse), the finding is about duplicated join keys, the script is
    exactly ONE statement (so no other statement can be lost) and a JOIN really increased the rows.
    In every other case the user's SQL comes back unchanged, under ``-- ECHO`` comment lines that
    are stripped again on the next run.
    """
    clean = strip_echo_headers(raw_sql)
    body = _strip_terminators(clean)
    if not body:
        return ""
    label = _one_line(bug_name) or "Detected Issue"
    recommendation = _one_line(suggested_fix) or "Verify join uniqueness per grain before aggregating."
    note = _one_line(reason)
    note_line = f"-- ECHO engine note: {note}\n" if note else ""
    terminator = ";" if clean.rstrip().endswith(";") else ""
    lowered = label.lower()

    if "syntax" in lowered or "parse" in lowered:
        return (
            f"-- ECHO advisory: syntax error detected ({label}); automated rewrite skipped.\n"
            f"-- ECHO advisory: fix the SQL syntax first, then re-run the analysis.\n"
            f"{note_line}{_terminate(body, terminator)}"
        )

    plain_header = (
        f"-- ECHO advisory for: {label}\n"
        f"-- ECHO recommendation: {recommendation}\n"
        f"{note_line}"
    )
    unchanged = f"{plain_header}{_terminate(body, terminator)}"
    if not allow_rewrite or not any(word in lowered for word in _REWRITABLE_LABELS):
        return unchanged
    try:
        statements = sqlglot.parse(body, read="duckdb")
    except Exception:  # noqa: BLE001
        return unchanged
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return unchanged  # several statements (or not a SELECT): never rewrite a part of a script
    tree = statements[0]

    if _has_dedupe_join(tree):  # already rewritten: return unchanged (convergence)
        return f"-- ECHO suggested grain-safe rewrite (already applied)\n{_terminate(body, terminator)}"

    grown = inflating_join_indexes(as_list(traces)) if traces else None
    if grown is not None and not grown:
        return (
            f"-- ECHO advisory for: {label}\n"
            f"-- ECHO note: no JOIN increased the row count in the step trace, so no rewrite is suggested.\n"
            f"-- ECHO recommendation: {recommendation}\n"
            f"{note_line}{_terminate(body, terminator)}"
        )

    if tree.args.get("joins"):
        try:
            rewritten = tree.copy()
            changes = _dedupe_joins(rewritten, grown)
            if changes:
                notes = "".join(
                    f"-- ECHO note: '{c['alias']}' reduced to one row per ({', '.join(c['keys'])})"
                    + ("; which duplicate is kept is arbitrary, add an ORDER BY to choose it.\n"
                       if c["arbitrary"] else " using SELECT DISTINCT.\n")
                    for c in changes
                )
                pretty = rewritten.sql(dialect="duckdb", pretty=True).rstrip(";")
                return f"-- ECHO suggested grain-safe rewrite (JOIN fan-out)\n{notes}{pretty};"
        except Exception:  # noqa: BLE001
            pass
    return unchanged


# =====================================================================
# SLOT 8: LLM EXPLAINER
# =====================================================================
# In: analysis, fix report, verification. Out: {plain_text, summary, why_it_happened,
# fix_and_proof, source: "llm"|"fallback"}. Set EXPLAINER_MODULES to your explainer module path.
# --- START EXPLAINER CODE / ADAPTER ---
EXPLAINER_MODULES = (
    "Engine.explainer.llm_explainer",
    "Engine.explainer.explainer",
    "Engine.explainer",
    "Engine.llm_explainer",
)


def _build_explainer(module):
    """Explainer for the sidebar choice. None = the module default (ECHO_LLM_* environment)."""
    import os

    mode = st.session_state.get("llm_mode", "Auto (environment)")
    if mode.startswith("Auto"):
        return None
    url, model = st.session_state.get("llm_url") or "", st.session_state.get("llm_model") or ""
    key = (mode, url, model)
    cached = st.session_state.get("_explainer_cache")
    if cached and cached[0] == key:  # keep the instance: it remembers that a server was down
        return cached[1]
    env = {} if mode.startswith("Deterministic") else {
        **os.environ, "ECHO_LLM_PROVIDER": "ollama", "ECHO_LLM_BASE_URL": url, "ECHO_LLM_MODEL": model}
    explainer = module.LLMExplainer(env=env)
    st.session_state["_explainer_cache"] = (key, explainer)
    return explainer


def check_llm(url: str, model: str) -> Dict[str, Any]:
    for path in EXPLAINER_MODULES:
        try:
            return importlib.import_module(path).check_llm_health(url, model)
        except Exception:  # noqa: BLE001
            continue
    return {"ok": False, "error": "explainer module not found", "models": [], "model_available": None}


def explainer_adapter(analysis: Dict[str, Any], fix_report: Dict[str, Any], ver: Dict[str, Any]) -> Dict[str, Any]:
    analysis, fix_report, ver = as_dict(analysis), as_dict(fix_report), as_dict(ver)
    for path in EXPLAINER_MODULES:
        try:
            module = importlib.import_module(path)
            raw = module.explain_report(analysis, fix_report, ver if ver.get("provided") else None,
                                        explainer=_build_explainer(module))
            if isinstance(raw, dict) and raw.get("plain_text"):
                raw["source"] = "llm" if raw.get("source") == "llm" else "fallback"
                return raw
        except Exception:  # noqa: BLE001
            continue
    bugs = [b for b in as_list(analysis.get("detected_bugs")) if isinstance(b, dict)]
    if not bugs:
        t = "ECHO found no issues in this query."
        return {
            "plain_text": t,
            "summary": t,
            "why_it_happened": "Nothing to explain.",
            "fix_and_proof": "No fix was needed.",
            "source": "fallback",
            "fallback_reason": "explainer module not found",
        }
    top = bugs[0]
    summary = (
        f"ECHO found {len(bugs)} issue(s). Most important: {strip_ansi(top.get('bug_type'))} "
        f"(severity {strip_ansi(top.get('severity'))})."
    )
    why = strip_ansi(top.get("description")) or "See the detector evidence."
    if not fix_report.get("applied"):
        proof = "No automatic fix was applied."
    elif ver.get("passed") is True:
        proof = "A fix was applied and verification passed."
    elif ver.get("passed") is False:
        proof = "A fix was applied but verification did NOT pass."
    else:
        proof = "A fix was applied but has not been verified yet."
    return {
        "plain_text": f"{summary}\n\nWhy it happened: {why}\n\nFix and proof: {proof}",
        "summary": summary,
        "why_it_happened": why,
        "fix_and_proof": proof,
        "source": "fallback",
        "fallback_reason": "explainer module not found",
    }
# --- END EXPLAINER CODE / ADAPTER ---


# =====================================================================
# SLOT 9: FASTAPI (api/main.py) CLIENT
# =====================================================================
# POST /investigate {sql}, POST /fix {sql, verify}, GET /health. Each returns (data, error).
# --- START API INTEGRATION CODE / ADAPTER ---
def _http_detail(resp: Optional[requests.Response]) -> str:
    """Best human-readable message from an error response (FastAPI puts it in 'detail')."""
    if resp is None:
        return ""
    try:
        body = resp.json()
        detail = body.get("detail") if isinstance(body, dict) else None
        if detail:
            return strip_ansi(detail if isinstance(detail, str) else str(detail))
    except ValueError:
        pass
    return strip_ansi(resp.text[:300]) if getattr(resp, "text", "") else ""


def _post(api_url: str, path: str, body: Dict[str, Any]) -> Tuple[Optional[Dict], Optional[str]]:
    try:
        resp = requests.post(f"{api_url}{path}", json=body, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        return (data, None) if isinstance(data, dict) else (None, "API response must be a JSON object.")
    except requests.HTTPError as exc:
        detail = _http_detail(exc.response)
        return None, f"{api_url}{path} returned an error: {detail or strip_ansi(exc)}"
    except requests.RequestException as exc:
        return None, f"Could not reach {api_url}{path}: {strip_ansi(exc)}"
    except ValueError as exc:
        return None, f"Invalid JSON from {path}: {strip_ansi(exc)}"


def api_investigate(api_url: str, sql: str):
    return _post(api_url, "/investigate", {"sql": sql})


def api_fix(api_url: str, sql: str, verify: bool = True):
    return _post(api_url, "/fix", {"sql": sql, "verify": verify})


def api_save_benchmark(api_url: str, sql: str, in_process: bool = False) -> Tuple[Optional[Dict], Optional[str]]:
    """POST /save-benchmark (or the same function in-process). Returns (answer, error text)."""
    if in_process:
        try:
            from api.main import SaveBenchmarkRequest, save_benchmark

            return to_plain(save_benchmark(SaveBenchmarkRequest(sql=sql))), None
        except Exception as exc:  # noqa: BLE001
            return None, strip_ansi(getattr(exc, "detail", None) or exc)
    data, err = _post(api_url, "/save-benchmark", {"sql": sql})
    if err and "returned an error:" in err:
        err = err.split("returned an error:", 1)[1].strip()
    return data, err


@st.cache_data(ttl=5, show_spinner=False)
def _cached_health(api_url: str) -> bool:
    try:
        return requests.get(f"{api_url}/health", timeout=3).ok
    except requests.RequestException:
        return False


def api_health(api_url: str) -> bool:
    # Cached for a few seconds: an offline API must not add a 3 s timeout to every rerun.
    return _cached_health(api_url)
# --- END API INTEGRATION CODE / ADAPTER ---


CSS = """
<style>
/* ECHO style v2 */
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap');
:root{--bg:#0a0e16;--bg2:#0f1521;--panel:#121927;--line:#1f2a3f;--line2:#2b3a57;
--text:#e8ecf6;--dim:#97a3bd;--brand:#8b9bff;--cy:#4fd1c5;--ok:#3ddc97;--warn:#f5b041;--bad:#ff6b81;--info:#4fd1c5;
--r:14px;--rs:10px;--shadow:0 8px 24px -14px rgba(0,0,0,.7)}
html,body,.stApp{font-family:Inter,system-ui,sans-serif;color:var(--text)}
.stApp{background:radial-gradient(circle at 8% 0%,rgba(139,155,255,.07),transparent 32%),var(--bg)}
header[data-testid=stHeader]{background:transparent}footer{visibility:hidden}
[data-testid=stAppDeployButton],.stDeployButton{display:none!important}
.block-container{max-width:1360px;padding:2.4rem 3rem 4rem}
@media(max-width:900px){.block-container{padding:1.2rem 1rem 3rem}}
.mono{font-family:'JetBrains Mono',ui-monospace,monospace}.dim{color:var(--dim);font-size:12px}.cy{color:var(--cy)}
hr{border-color:var(--line);margin:1.4rem 0}
::-webkit-scrollbar{width:8px;height:8px}::-webkit-scrollbar-thumb{background:#243049;border-radius:6px}

/* readable text everywhere (Streamlit leaves some widget text dark) */
.stApp p,.stApp li,.stApp label,.stApp h1,.stApp h2,.stApp h3,.stApp h4,.stApp h5,.stApp h6,
[data-testid=stWidgetLabel] *,[data-testid=stExpander] summary,[data-testid=stExpander] summary *,
[data-testid=stSidebar] h1,[data-testid=stSidebar] h2,[data-testid=stSidebar] h3,[data-testid=stSidebar] h4,
[data-testid=stSidebar] label,[data-testid=stSidebar] summary{color:var(--text)}
[data-testid=stCaptionContainer],[data-testid=stCaptionContainer] *{color:var(--dim)!important}

/* sidebar */
[data-testid=stSidebar]{background:#0b101a;border-right:1px solid var(--line)}
[data-testid=stSidebarContent]{padding:1.5rem 1.1rem}
.brand{display:flex;align-items:center;gap:10px;font-size:26px;font-weight:800;letter-spacing:-.6px;color:var(--text)}
.brand span{color:var(--brand)}
.caption{font:500 10.5px 'JetBrains Mono',monospace;color:var(--dim);letter-spacing:1.2px;text-transform:uppercase}
.nav{display:flex;align-items:center;gap:11px;padding:10px 12px;margin-bottom:6px;border:1px solid var(--line);
border-radius:var(--rs);background:rgba(255,255,255,.02);font:500 11.5px 'JetBrains Mono',monospace;color:#cfd6e6;
transition:border-color .2s,background .2s}
.nav:hover{border-color:var(--line2);background:rgba(139,155,255,.06)}
.nav i{width:7px;height:7px;border-radius:50%;background:var(--cy)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}

/* hero */
.eyebrow{display:inline-block;padding:4px 11px;border:1px solid rgba(79,209,197,.28);border-radius:99px;
background:rgba(79,209,197,.07);color:var(--cy);font:600 11px 'JetBrains Mono',monospace;letter-spacing:2px}
.hero{font-size:clamp(34px,4.4vw,52px);font-weight:800;line-height:1.08;letter-spacing:-1.6px;margin:14px 0 12px}
.hero b{color:var(--brand)}
.lead{color:var(--dim);font-size:15px;line-height:1.75;max-width:68ch}
.sec{font-size:19px;font-weight:700;letter-spacing:-.3px;margin:36px 0 4px}.sub{color:var(--dim);font-size:13px;margin-bottom:14px}

/* badges + cards */
.t-ok{--c:var(--ok)}.t-info{--c:var(--cy)}.t-warn{--c:var(--warn)}.t-bad{--c:var(--bad)}.t-idle{--c:#5c6786}
.badge{display:inline-flex;align-items:center;gap:8px;padding:5px 12px;border-radius:99px;border:1px solid var(--c,var(--cy));
color:var(--c,var(--cy));background:color-mix(in srgb,var(--c,var(--cy)) 10%,transparent);font:600 11.5px 'JetBrains Mono',monospace;letter-spacing:.7px}
.badge.live::before{content:"";width:7px;height:7px;border-radius:50%;background:var(--c,var(--cy));animation:pulse 1.8s ease-in-out infinite}
.panel{position:relative;overflow:hidden;background:var(--panel);border:1px solid var(--line);
border-radius:var(--r);padding:20px 22px;margin:8px 0 16px;box-shadow:var(--shadow)}
.panel::after{content:"";position:absolute;inset:0 0 auto 0;height:2px;background:var(--c,var(--brand));opacity:.55}
.panel.glow{border-color:color-mix(in srgb,var(--c) 45%,transparent)}
.kpi{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--c);border-radius:var(--r);
padding:16px 18px;box-shadow:var(--shadow)}
.kpi .l{font-size:12px;color:var(--dim);font-weight:600}.kpi .v{font-size:28px;font-weight:800;letter-spacing:-.5px;margin:4px 0}
.kpi .s{font:500 11.5px 'JetBrains Mono',monospace;color:var(--c)}

/* pipeline stepper: dots and line on top, labels underneath (no line through the text) */
.stages{display:grid;grid-template-columns:repeat(6,1fr);gap:0;margin:10px 0 4px}
.stage{position:relative;padding:30px 10px 4px 0;font-size:13px}
.stage::before{content:"";position:absolute;left:0;top:8px;width:11px;height:11px;border-radius:50%;background:var(--c)}
.stage::after{content:"";position:absolute;left:20px;right:10px;top:13px;height:1px;background:var(--line2)}
.stage:last-child::after{display:none}
.stage b{display:block;color:var(--text)}.stage i{font:500 11px 'JetBrains Mono',monospace;color:var(--c);font-style:normal}
@media(max-width:800px){.stages{grid-template-columns:1fr 1fr}}

/* proof */
.cmp{display:grid;grid-template-columns:1fr auto 1fr;gap:12px;align-items:center;margin-top:10px}
.cmp .n{font-size:26px;font-weight:800;letter-spacing:-.4px}.cmp .arrow{color:var(--dim);font-size:20px}
.delta{display:inline-block;margin-top:12px;padding:3px 10px;border-radius:8px;background:rgba(79,209,197,.12);color:var(--cy);
font:600 12px 'JetBrains Mono',monospace}
.diff{background:#080b13;border:1px solid var(--line);border-radius:12px;padding:12px 0;overflow-x:auto;font:12.5px/1.65 'JetBrains Mono',monospace;white-space:pre}
.diff div{padding:0 16px}.diff .a{background:rgba(61,220,151,.12);color:#9bf3cf}.diff .d{background:rgba(255,107,129,.12);color:#ffb0bd}.diff .h{color:var(--dim)}

/* findings + explainer */
.bug{border:1px solid color-mix(in srgb,var(--c) 40%,transparent);border-left:3px solid var(--c);border-radius:12px;padding:14px 16px;margin:9px 0;
background:color-mix(in srgb,var(--c) 5%,transparent)}
.bug b{font-size:15px}.bug p{color:#cdd3e4;font-size:13px;line-height:1.7;margin:7px 0 0}
.explain h4{margin:16px 0 4px;font-size:12px;color:var(--dim);font-weight:600;letter-spacing:.3px}
.explain p{font-size:15px;line-height:1.8;margin:0;max-width:78ch;color:var(--text)}

/* step cards */
.trace-card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:16px;min-height:160px;margin-bottom:14px;
transition:border-color .2s}
.trace-card:hover{border-color:var(--brand)}
.trace-card.ok{border-color:#1f4a3a}.trace-card.failed{border-color:var(--bad);background:#241320}
.tc-top{display:flex;justify-content:space-between;font:600 11px 'JetBrains Mono',monospace;color:var(--dim);margin-bottom:8px}
.tc-title{font-size:15px;font-weight:700;margin-bottom:12px;word-break:break-all;color:var(--text)}.tc-rows{font-size:26px;font-weight:800;color:var(--text)}
.tc-err{color:var(--bad);font-size:11.5px;margin-top:9px}

/* inputs, buttons, tabs */
div[data-testid=stTextArea] textarea{background:#080b13!important;color:#d4e0ff!important;border:1px solid var(--line2)!important;border-radius:12px!important;
padding:16px!important;font-family:'JetBrains Mono',monospace!important;font-size:13.5px!important;line-height:1.7!important}
div[data-testid=stTextArea] textarea:focus{border-color:var(--brand)!important;box-shadow:0 0 0 3px rgba(139,155,255,.16)!important}
div[data-testid=stTextInput] input{background:#080b13!important;color:#d4e0ff!important;border:1px solid var(--line2)!important;border-radius:var(--rs)!important;font-family:'JetBrains Mono',monospace!important;font-size:13px!important}
.stButton>button{border-radius:var(--rs)!important;min-height:48px!important;font-weight:600!important;transition:filter .2s,border-color .2s!important}
.stButton>button[kind=primary]{background:linear-gradient(135deg,#6f7df0,#3aa7b8)!important;border:1px solid #8b9bff!important;color:#fff!important;box-shadow:0 6px 16px -8px rgba(111,125,240,.7)!important}
.stButton>button[kind=primary]:hover{filter:brightness(1.1)!important}
.stButton>button[kind=secondary]{background:rgba(255,255,255,.03)!important;border:1px solid var(--line2)!important;color:var(--text)!important}
.stTabs [data-baseweb=tab]{font-weight:600;color:var(--dim)}
.stTabs [aria-selected=true]{color:var(--text)}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
"""
st.markdown(CSS, unsafe_allow_html=True)


def section(title: str, sub: str = "") -> None:
    st.markdown(f"<div class='sec'>{esc(title)}</div><div class='sub'>{esc(sub)}</div>", unsafe_allow_html=True)


def kpi(label: str, value: str, sub: str, tone: str) -> str:
    return (
        f"<div class='kpi t-{tone}'><div class='l'>{esc(label)}</div>"
        f"<div class='v'>{esc(value)}</div><div class='s'>{esc(sub)}</div></div>"
    )


def stage(name: str, sub: str, tone: str) -> str:
    return f"<div class='stage t-{tone}'><b>{esc(name)}</b><i>{esc(sub)}</i></div>"


def sql_diff_html(before: str, after: str) -> str:
    lines = list(
        difflib.unified_diff(before.splitlines(), after.splitlines(), "original", "fixed", lineterm="", n=2)
    )
    if not lines:
        return "<div class='diff'><div class='h'>No differences: the query was left untouched.</div></div>"
    out = []
    for ln in lines:
        cls = (
            "a"
            if ln.startswith("+") and not ln.startswith("+++")
            else "d"
            if ln.startswith("-") and not ln.startswith("---")
            else "h"
        )
        out.append(f"<div class='{cls}'>{html.escape(ln) or ' '}</div>")
    return "<div class='diff'>" + "".join(out) + "</div>"


# =====================================================================
# SIDEBAR
# =====================================================================
with st.sidebar:
    st.markdown(
        "<div class='brand'><span>◈</span> ECHO</div>"
        "<div class='caption'>Enterprise SQL Intelligence Engine</div>",
        unsafe_allow_html=True,
    )
    st.divider()
    st.markdown("#### 🔗 API connection")
    api_url = st.text_input("API URL endpoint", os.getenv("ECHO_API_URL", "http://127.0.0.1:8000"),
                            key="api_url_input").strip().rstrip("/")
    in_process = st.toggle(
        "In-process engine (no HTTP)",
        value=False,
        key="in_process_toggle",
        help="Imports api.main directly instead of calling the API.",
    )
    online = in_process or api_health(api_url)
    st.markdown(
        f"<span class='badge live t-{'ok' if online else 'bad'}'>{'ENGINE ONLINE' if online else 'ENGINE OFFLINE'}</span>",
        unsafe_allow_html=True,
    )
    st.divider()
    st.markdown("#### 🔗 Quick links")
    st.page_link("pages/1_Scoreboard.py", label="Benchmark Scoreboard", icon="📊")
    with st.expander("🧠 Explainer (local Ollama)"):
        st.selectbox("Mode", ["Auto (environment)", "Ollama (local)", "Deterministic only"], key="llm_mode",
                     help="Code always decides. The LLM only words the explanation; any doubt falls back to the deterministic text.")
        st.text_input("Ollama base URL", os.getenv("ECHO_LLM_BASE_URL", "http://localhost:11434/v1"), key="llm_url")
        st.text_input("Model", os.getenv("ECHO_LLM_MODEL", "llama3.2"), key="llm_model")
        if st.button("Check connection", key="llm_check"):
            health = check_llm(st.session_state["llm_url"], st.session_state["llm_model"])
            if not health.get("ok"):
                st.error(f"Ollama not reachable: {strip_ansi(health.get('error'))}. Explanations use the deterministic fallback.")
            elif health.get("model_available") is False:
                st.warning(f"Server is up but the model is missing. Run: ollama pull {strip_ansi(st.session_state['llm_model'])}")
            else:
                st.success(f"Ollama is up. {len(health.get('models') or [])} model(s) installed.")
    with st.expander("🔎 SQL checker settings"):
        st.selectbox("SQL dialect", ["duckdb", "sqlite", "mysql", "postgres", "mssql"], key="chk_dialect",
                     help="duckdb = the dialect ECHO runs and writes its fixes in.")
        st.text_area("Schema (CREATE TABLE statements, optional)", key="chk_schema", height=140,
                     help="Without a schema, table and column names are never reported as missing.")
        st.checkbox("The schema above is complete", value=True, key="chk_schema_complete",
                    help="Untick it if some tables are missing from the text: missing names become 'potential'.")
    st.markdown("#### ⚡ System modules")
    st.markdown(
        "".join(
            f"<div class='nav'><i></i>{m}</div>"
            for m in (
                "AST PARSER & SECURITY GUARD",
                "DUCKDB STEP TRACE RUNNER",
                "FAN-OUT & ANOMALY DETECTORS",
                "FIXGENERATOR + VERIFY()",
                "PLAIN-WORDS EXPLAINER",
            )
        ),
        unsafe_allow_html=True,
    )
    with st.expander("Parsed statements"):
        steps = parser_adapter(st.session_state.get("sql_input", DEFAULT_SQL)) or []
        st.write(f"{len(steps)} step(s)" if steps else "Parser slot empty or unavailable.")
    st.divider()
    st.caption("Advanced SQL diagnostics & observability for enterprise data pipelines.")
    st.caption("DEPI Capstone Project • 2026 Edition")

# =====================================================================
# HERO + WORKSPACE
# =====================================================================
st.markdown(
    "<span class='eyebrow'>ENTERPRISE OBSERVABILITY & DIAGNOSTICS</span>"
    "<div class='hero'>Trace the bug.<br><b>Prove the fix.</b></div>"
    "<div class='lead'>Code finds the anomaly, rewrites the query and proves the result on fresh sandboxes. "
    "The explanation only puts those facts into plain words.</div>",
    unsafe_allow_html=True,
)
st.divider()

section(
    "SQL workspace",
    "Paste a query. ECHO traces every step, detects anomalies, fixes what is safe and verifies the fix.",
)
ed, side = st.columns([3, 1.1], gap="large")
with ed:
    sql = st.text_area("SQL", DEFAULT_SQL, height=270, key="sql_input", label_visibility="collapsed")
with side:
    st.markdown(
        """<div class='panel t-info'><div class='caption'>Security & compliance</div>
    <div style='font-weight:700;margin:8px 0'>Read-only guard</div>
    <div class='dim' style='line-height:1.9;font-size:12.5px'>• Strict AST protection<br>• Blocks DROP / DELETE / UPDATE<br>
• Isolated in-memory DuckDB<br>• Fresh sandbox per request</div></div>""",
        unsafe_allow_html=True,
    )
b1, b2, _ = st.columns([1.7, 1, 4], gap="medium")
run = b1.button("🚀 Investigate, fix and prove", type="primary", use_container_width=True, key="run_btn",
                help="Traces the query, detects bugs, fixes and proves the fix, explains it, "
                     "and checks syntax / schema / dialect (the SQL is never executed by the checker).")
if b2.button("Clear results", use_container_width=True, key="clear_btn"):
    for k in ("analysis", "fix_result", "verification", "explanation", "api_error", "save_result", "sql_check"):
        st.session_state.pop(k, None)
    st.rerun()

# =====================================================================
# PIPELINE (code decides, explainer explains)
# =====================================================================
def check_sql_text(text: str) -> Dict[str, Any]:
    """Run the SQL checker (it never executes the SQL). Always returns a dict, never raises."""
    if sql_analyze is None:
        return {"sql": text, "unavailable": SQL_CHECK_ERROR or "unknown error"}
    try:
        schema_text = st.session_state.get("chk_schema", "") or ""
        schema = SqlSchema.from_ddl(schema_text) if schema_text.strip() else None
        return {
            "sql": text,
            "schema_warnings": list(schema.warnings) if schema else [],
            "result": sql_analyze(text, schema, st.session_state.get("chk_dialect", "duckdb"),
                                  bool(st.session_state.get("chk_schema_complete", True))),
        }
    except Exception as exc:  # noqa: BLE001 - the checker must never break the investigation
        return {"sql": text, "unavailable": f"{type(exc).__name__}: {exc}"}


# Stage 1 of the pipeline: the checker looks at the editor SQL first. When it has a validated correction,
# the engine (run, detect, fix, verify) continues on the corrected query instead of the broken one.
engine_sql = sql
if run and sql.strip():
    _pre = check_sql_text(sql)
    st.session_state["sql_check"] = _pre
    _res = as_dict(_pre.get("result"))
    if (_res.get("fixed_query") and _res["fixed_query"] != sql
            and as_dict(_res.get("validation")).get("status") in ("valid", "valid_syntax")):
        engine_sql = _res["fixed_query"]
        st.session_state["engine_sql"] = engine_sql
    else:
        st.session_state.pop("engine_sql", None)
    st.session_state.pop("fix_check", None)

if run:
    if not sql.strip():
        st.warning("Enter a SQL query before running.")
    else:
        st.session_state.pop("save_result", None)
        with st.spinner("Tracing steps, rewriting and verifying…"):
            err: Optional[str] = None
            fix_err: Optional[str] = None
            analysis_raw: Any = None
            fix_raw: Any = None
            if in_process:
                analysis_raw = runner_adapter(engine_sql)
                if analysis_raw is None:
                    err = "In-process engine failed. Run Streamlit from the project root so api.main is importable."
                else:
                    try:
                        from api.main import FixRequest, fix as fix_endpoint

                        fix_raw = to_plain(fix_endpoint(FixRequest(sql=engine_sql, verify=True)))
                    except Exception as exc:  # noqa: BLE001
                        fix_err = f"In-process fix failed: {strip_ansi(exc)}"
            else:
                analysis_raw, err = api_investigate(api_url, engine_sql)
                if not err:
                    fix_raw, fix_err = api_fix(api_url, engine_sql, True)
        if err:
            st.session_state["api_error"] = err
            for k in ("analysis", "fix_result", "verification", "explanation"):
                st.session_state.pop(k, None)
        else:
            analysis_plain = as_dict(to_plain(analysis_raw))
            fix_norm = normalize_fix(fix_raw, engine_sql)
            try:
                explanation = explainer_adapter(
                    fix_norm["analysis"] or analysis_plain, fix_norm, fix_norm["verification"]
                )
            except Exception:  # noqa: BLE001
                explanation = {}
            # A failed /fix call must not throw away a successful /investigate result.
            st.session_state.update(
                analysis=analysis_plain,
                fix_result=fix_norm,
                verification=fix_norm["verification"],
                api_error=fix_err,
                explanation=explanation,
            )
            if fix_norm.get("applied"):  # ECHO's own fix goes back through the checker (same dialect)
                st.session_state["fix_check"] = check_sql_text(fix_norm["fixed_sql"])

def render_check_block() -> None:
    """The checker is stage 1 of the pipeline: one line when clean, expanded when it found problems."""
    chk = as_dict(st.session_state.get("sql_check"))
    if not chk:
        return
    if chk.get("unavailable"):
        st.caption("SQL checker unavailable (" + strip_ansi(chk["unavailable"]) + "). Copy Engine/analyzer/ into the "
                   "project root and restart. The rest of the pipeline is not affected.")
        return
    res = as_dict(chk.get("result"))
    if not res or render_sql_check is None:
        return
    status = res.get("status")
    label = {"ok": "✅ SQL check: no problems", "warning": "⚠️ SQL check: potential issues",
             "error": "❌ SQL check: problems found"}.get(status, "SQL check")
    label += f" · {as_dict(res.get('validation')).get('status', 'unavailable')} · {res.get('dialect', '')}"
    if st.session_state.get("engine_sql"):
        label += " · the pipeline ran on the corrected query"
    with st.expander(label, expanded=status != "ok"):
        if chk.get("sql") != sql:
            st.caption("The editor changed since this check; press 'Investigate, fix and prove' again to refresh it.")
        for _w in as_list(chk.get("schema_warnings")):
            st.caption(strip_ansi(_w))
        render_sql_check(res, key_prefix="chk", editor_key="sql_input")


analysis = as_dict(st.session_state.get("analysis"))
fix = as_dict(st.session_state.get("fix_result"))
ver = as_dict(st.session_state.get("verification"))
expl = as_dict(st.session_state.get("explanation"))

if st.session_state.get("api_error"):
    (st.warning if analysis else st.error)(st.session_state["api_error"])
for _note in as_list(fix.get("input_notes")):
    st.caption(strip_ansi(_note))

if not analysis:
    render_check_block()
    st.markdown(
        """<div class='panel' style='text-align:center;padding:60px 24px;margin-top:28px'>
    <div style='font-size:46px;color:var(--brand)'>◈</div>
    <div style='font-size:23px;font-weight:800;margin:10px 0'>Ready for investigation</div>
    <div class='dim' style='font-size:14px;line-height:1.8;max-width:560px;margin:0 auto'>
    Run a query to see the pipeline status, the fixed SQL with its proof and a plain-words explanation.</div></div>""",
        unsafe_allow_html=True,
    )
else:
    bugs = [b for b in as_list(analysis.get("detected_bugs")) if isinstance(b, dict)]
    traces = [t for t in as_list(analysis.get("step_trace")) if isinstance(t, dict)]
    failed = sum(1 for t in traces if t.get("status") == "failed")
    syntax = any(t.get("step_type") == "SYNTAX_ERROR" for t in traces)
    passed = ver.get("passed")

    # ---------------- command bar -----------------------------------------
    section("Pipeline overview", "Every value here is produced by the engine, never by the language model.")
    if failed:
        health = ("Failed", f"{failed} failed step(s)", "bad")
    elif any(not (str(b.get("severity")).lower() == "low" and str(b.get("confidence")).lower() == "low")
             for b in bugs):
        health = ("Warning", f"{len(bugs)} anomaly(ies)", "warn")
    elif bugs:
        health = ("Optimal", f"{len(bugs)} informational note(s)", "ok")
    else:
        health = ("Optimal", "no anomalies", "ok")
    verdict = (
        ("PASSED", "verify() passed", "ok")
        if passed is True
        else ("FAILED", "verify() failed", "bad")
        if passed is False
        else ("PENDING", "no fix to verify" if not fix.get("applied") else "not verified yet", "info")
    )
    k1, k2, k3, k4 = st.columns(4, gap="medium")
    k1.markdown(kpi("Total steps", str(len(traces)), f"{len(traces) - failed} succeeded", "info"), unsafe_allow_html=True)
    k2.markdown(
        kpi(
            "Detected anomalies",
            str(len(bugs)),
            "clean query" if not bugs else "action required",
            "ok" if not bugs else "warn",
        ),
        unsafe_allow_html=True,
    )
    k3.markdown(kpi("Pipeline health", health[0], health[1], health[2]), unsafe_allow_html=True)
    k4.markdown(kpi("Verification", verdict[0], verdict[1], verdict[2]), unsafe_allow_html=True)

    fixed_ok = bool(fix.get("applied"))
    _cs = as_dict(as_dict(st.session_state.get("sql_check")).get("result")).get("status")
    st.markdown(
        "<div class='panel'><div class='stages'>"
        + "".join(
            (
                stage("Check", {"ok": "clean", "warning": "potential", "error": "issues"}.get(_cs, "n/a"),
                      {"ok": "ok", "warning": "warn", "error": "bad"}.get(_cs, "idle")),
                stage("Parse", "syntax error" if syntax else "ok", "bad" if syntax else "ok"),
                stage("Run", "failed" if failed else "ok", "bad" if failed else "ok"),
                stage("Detect", f"{len(bugs)} finding(s)" if bugs else "clean", "warn" if bugs else "ok"),
                stage("Fix", "applied" if fixed_ok else (fix.get("status") if fix.get("status") in ("suggested", "manual") else "none"),
                      "ok" if fixed_ok else ("warn" if fix.get("status") in ("suggested", "manual") else "idle")),
                stage("Verify", verdict[0].lower(), verdict[2] if passed is not None else "idle"),
            )
        )
        + "</div></div>",
        unsafe_allow_html=True,
    )

    render_check_block()

    # ---------------- fix and proof ---------------------------------------
    section("Fix and proof", "Rewrites SQL when safe and verified, or provides a structured fix and telemetry proof.")
    original_sql = fix.get("original_sql") or sql
    fixed_sql = fix.get("fixed_sql") or sql

    # First / last step that actually produced numbers (a failed step has no row count).
    measured = [t for t in traces if t.get("status") != "failed" and num(t.get("row_count")) is not None]
    first_step = as_dict(measured[0]) if measured else {}
    last_step = as_dict(measured[-1]) if measured else {}
    r_start, r_end = num(first_step.get("row_count")), num(last_step.get("row_count"))
    s_start, s_end = num(first_step.get("sum_value")), num(last_step.get("sum_value"))

    top_bug = as_dict(bugs[0]) if bugs else {}
    bug_name = str(top_bug.get("bug_type") or "")
    suggested_fix = str(top_bug.get("suggested_fix") or "").strip()

    # Why the engine did not apply a fix (its own refusal reason, e.g. "key already unique").
    engine_reason = next(iter(as_list(fix.get("warnings"))), None) or next(
        (w for f in as_list(fix.get("fixes")) for w in as_list(as_dict(f).get("warnings"))),
        None,
    )
    # The engine is the single authority on rewrites. When it evaluated the findings and declined,
    # the dashboard must not override it with a rewrite of its own: it shows the SQL unchanged.
    engine_judged = bool(as_list(fix.get("fixes")))
    # "No automatic rewrite exists ..." says nothing useful: show the real cause (the database's
    # own message, e.g. "Table ... does not exist! Did you mean ...") instead.
    bug_detail = strip_ansi(top_bug.get("description"))
    if bug_detail and (not engine_reason or str(engine_reason).startswith("No automatic rewrite exists")):
        engine_reason = bug_detail
    advisory_sql = ""
    proposals = [p for p in as_list(fix.get("proposals")) if isinstance(p, dict)]
    fix_status = str(fix.get("status") or "none")
    proposal_notes = [n for p in proposals for n in as_list(p.get("notes"))]
    if not fixed_ok and fix.get("proposed_sql"):
        advisory_sql = build_proposal_sql(fix["proposed_sql"], fix_status, [strip_ansi(n) for n in proposal_notes])
    elif not fixed_ok and bugs:
        try:
            advisory_sql = build_advisory_sql(
                original_sql, bug_name, suggested_fix, traces,
                allow_rewrite=not engine_judged, reason=strip_ansi(engine_reason or ""),
            )
        except Exception:  # noqa: BLE001 - advisory is best-effort, never crash the page
            advisory_sql = strip_echo_headers(original_sql)

    if not fixed_ok:
        if not bugs:
            st.markdown(
                "<div class='panel t-ok'><span class='badge'>CLEAN • NO FIX NEEDED</span>"
                "<p class='dim' style='margin:12px 0 0;font-size:13px'>"
                "No anomalies were detected in this query. All steps executed cleanly.</p></div>",
                unsafe_allow_html=True,
            )
        else:
            reason = engine_reason
            rec_text = (
                suggested_fix
                or "Ensure each joined table is unique at the join/aggregation grain before summing measures."
            )
            badge_text, badge_class = FIX_STATUS_LABELS.get(fix_status, ("FIX &amp; TELEMETRY PROOF", "t-warn"))
            st.markdown(
                f"<div class='panel {badge_class}'><span class='badge'>{badge_text}</span>"
                f"<div style='font-weight:700;margin:12px 0 6px'>Issue: {esc(bug_name, 'Anomaly')}</div>"
                f"<p class='dim' style='margin:0;font-size:13px;line-height:1.7'>{esc(rec_text)}</p>"
                f"<div class='dim' style='margin-top:10px;font-size:12px'>Engine note: {esc(reason, 'Advisory fix provided.')}</div></div>",
                unsafe_allow_html=True,
            )

            tab_names = ["Recommended SQL Fix", "Telemetry Proof"] + (["Review notes & diagnostics"] if proposals else [])
            tabs = st.tabs(tab_names)
            t_adv, t_cmp = tabs[0], tabs[1]
            if proposals:
                with tabs[2]:
                    for proposal in proposals:
                        label = FIX_STATUS_LABELS.get(str(proposal.get("status")), ("PROPOSAL", ""))[0]
                        st.markdown(f"**{esc(proposal.get('bug_type'), 'Finding')}** — {label}")
                        for note in as_list(proposal.get("notes")):
                            st.markdown("- " + esc(strip_ansi(note)))
                        if proposal.get("diagnostic_sql"):
                            st.caption("Diagnostic query (read-only; run it to see the problem rows):")
                            st.code(strip_ansi(proposal["diagnostic_sql"]), language="sql")
                        for alt in as_list(proposal.get("alternatives")):
                            with st.expander("Alternative statement"):
                                st.code(strip_ansi(alt), language="sql")
                    preview = as_dict(fix.get("proposal_verification"))
                    if preview:
                        st.caption(
                            "Preview check on a sandbox copy — this is NOT a verified fix: "
                            f"rows {fmt(num(preview.get('rows_before')))} → {fmt(num(preview.get('rows_after')))}, "
                            f"checks {'passed' if preview.get('passed') else 'did not all pass'}."
                        )
            with t_adv:
                st.code(advisory_sql or "-- No advisory SQL available for this query.", language="sql")
            with t_cmp:
                p1, p2, p3 = st.columns([1.2, 1.2, 1], gap="medium")
                p1.markdown(
                    f"<div class='panel t-info'><div class='caption'>Trace Rows</div><div class='cmp'>"
                    f"<div><div class='dim'>{esc(first_step.get('step_id'), 'start')}</div><div class='n'>{fmt(r_start)}</div></div>"
                    f"<div class='arrow'>→</div>"
                    f"<div><div class='dim'>{esc(last_step.get('step_id'), 'end')}</div><div class='n'>{fmt(r_end)}</div></div></div>"
                    f"{delta_badge(r_start, r_end, ' rows')}</div>",
                    unsafe_allow_html=True,
                )
                p2.markdown(
                    f"<div class='panel t-info'><div class='caption'>Trace Sum</div><div class='cmp'>"
                    f"<div><div class='dim'>{esc(first_step.get('step_id'), 'start')}</div><div class='n'>{fmt(s_start, NO_TOTAL)}</div></div>"
                    f"<div class='arrow'>→</div>"
                    f"<div><div class='dim'>{esc(last_step.get('step_id'), 'end')}</div><div class='n'>{fmt(s_end, NO_TOTAL)}</div></div></div>"
                    f"{delta_badge(s_start, s_end)}</div>",
                    unsafe_allow_html=True,
                )
                trace_tone, trace_label = ("bad", "TRACE HAS FAILURES") if failed else ("ok", "TRACE COMPLETE")
                p3.markdown(
                    f"<div class='panel t-{trace_tone}'><div class='caption'>Proof Status</div>"
                    f"<div style='margin:12px 0'><span class='badge live' style='font-size:14px'>{trace_label}</span></div>"
                    f"<div class='dim'>Steps executed: {len(traces)}</div>"
                    f"<div class='dim'>First suspicious: {esc(suspicious_step_id(analysis), 'none')}</div></div>",
                    unsafe_allow_html=True,
                )
    else:
        _fv = as_dict(as_dict(as_dict(st.session_state.get("fix_check")).get("result")).get("validation"))
        if _fv:
            st.caption(f"SQL checker on the fixed query: {strip_ansi(_fv.get('status'))} "
                       f"({strip_ansi(_fv.get('method'))})")
        t_fixed, t_diff = st.tabs(["Fixed SQL", "Original vs fixed"])
        with t_fixed:
            st.code(fixed_sql, language="sql")
        with t_diff:
            st.markdown(sql_diff_html(original_sql, fixed_sql), unsafe_allow_html=True)
        for f in as_list(fix.get("fixes")):
            f = as_dict(f)
            if f.get("applied") and f.get("explanation"):
                st.caption(f"Engine note ({strip_ansi(f.get('strategy_used'))}): {strip_ansi(f.get('explanation'))}")
            validation = as_dict(f.get("validation"))
            if f.get("applied") and validation.get("needs_review"):
                st.warning(
                    "Best-guess repair: it parses and plans on the database, but only you know what the query "
                    "was meant to do. Review it before using it."
                )
                for alt in as_list(validation.get("alternatives")):
                    with st.expander("Other possible repair"):
                        st.code(strip_ansi(alt), language="sql")

        if not ver.get("provided"):
            st.info("verify() did not return metrics for this fix.")
        else:
            tone = "ok" if passed is True else "bad" if passed is False else "warn"
            glow = "glow" if passed is not None else ""
            c1, c2, c3 = st.columns([1.2, 1.2, 1], gap="medium")
            c1.markdown(
                f"<div class='panel t-{tone} {glow}'><div class='caption'>Rows</div><div class='cmp'>"
                f"<div><div class='dim'>before</div><div class='n'>{fmt(ver.get('rows_before'))}</div></div><div class='arrow'>→</div>"
                f"<div><div class='dim'>after</div><div class='n'>{fmt(ver.get('rows_after'))}</div></div></div>"
                f"{delta_badge(ver.get('rows_before'), ver.get('rows_after'), ' rows')}</div>",
                unsafe_allow_html=True,
            )
            no_total = num(ver.get("total_before")) is None and num(ver.get("total_after")) is None
            size = 17 if no_total else 28
            c2.markdown(
                f"<div class='panel t-{tone} {glow}'><div class='caption'>Total</div><div class='cmp'>"
                f"<div><div class='dim'>before</div><div class='n' style='font-size:{size}px'>{fmt(ver.get('total_before'), NO_TOTAL)}</div></div>"
                f"<div class='arrow'>→</div>"
                f"<div><div class='dim'>after</div><div class='n' style='font-size:{size}px'>{fmt(ver.get('total_after'), NO_TOTAL)}</div></div></div>"
                f"{delta_badge(ver.get('total_before'), ver.get('total_after'))}</div>",
                unsafe_allow_html=True,
            )
            badge = "PASS" if passed is True else "FAIL" if passed is False else "UNVERIFIED"
            still = [esc(s) for s in as_list(ver.get("failed_steps_after"))]
            err_html = f"<div class='tc-err'>{esc(ver.get('error'))}</div>" if ver.get("error") else ""
            if passed is False and as_list(ver.get("reasons")):
                err_html += "".join(
                    f"<div class='tc-err'>Not verified: {esc(r)}</div>" for r in as_list(ver.get("reasons"))
                )
            c3.markdown(
                f"<div class='panel t-{tone} {glow}'><div class='caption'>Verification</div>"
                f"<div style='margin:12px 0'><span class='badge live' style='font-size:15px'>{badge}</span></div>"
                f"<div class='dim'>Fan-out findings: {fmt(ver.get('fan_out_findings_before'))} → {fmt(ver.get('fan_out_findings_after'))}</div>"
                f"<div class='dim'>Failed steps after fix: {', '.join(still) if still else 'none'}</div>{err_html}</div>",
                unsafe_allow_html=True,
            )

        # ---------------- save to benchmark (only after a verified fix) -------
        if passed is True:
            section(
                "Save to benchmark",
                "Keep this solved case as a permanent test: ECHO must keep catching this bug in future runs.",
            )
            if st.button("💾 Save to benchmark", key="save_benchmark_btn",
                         help="Saves the ORIGINAL query (the one that has the bug)."):
                with st.spinner("Saving the case…"):
                    saved_result, saved_error = api_save_benchmark(api_url, original_sql, in_process)
                st.session_state["save_result"] = {"sql": original_sql, "result": saved_result, "error": saved_error}
            outcome = as_dict(st.session_state.get("save_result"))
            if outcome.get("sql") == original_sql:
                if outcome.get("error"):
                    st.markdown(
                        f"<div class='panel t-bad'><span class='badge'>NOT SAVED</span>"
                        f"<p class='dim' style='margin:12px 0 0;font-size:13px;line-height:1.7'>{esc(outcome['error'])}</p></div>",
                        unsafe_allow_html=True,
                    )
                else:
                    answer = as_dict(outcome.get("result"))
                    tone, label = {
                        "saved": ("ok", "SAVED"),
                        "duplicate": ("info", "ALREADY SAVED"),
                        "rejected": ("warn", "NOT SAVED"),
                    }.get(str(answer.get("status") or ""), ("warn", "NO CLEAR ANSWER"))
                    facts = " · ".join(
                        part for part in (
                            esc(answer.get("case_id")),
                            esc(answer.get("bug_type")),
                            f"step {esc(answer.get('expected_step'))}" if answer.get("expected_step") else "",
                        ) if part
                    )
                    st.markdown(
                        f"<div class='panel t-{tone}'><span class='badge'>{label}</span>"
                        f"<p class='dim' style='margin:12px 0 0;font-size:13px;line-height:1.7'>"
                        f"{esc(answer.get('message'), 'The API gave no message.')}</p>"
                        + (f"<div class='dim mono' style='margin-top:8px'>{facts}</div>" if facts else "")
                        + "</div>",
                        unsafe_allow_html=True,
                    )

    # ---------------- explainer -------------------------------------------
    section("Plain-words explanation", "Written from the engine's facts. It cannot change a finding, a number or the verdict.")
    display_expl = dict(expl)
    if bugs and not fixed_ok:
        rec_summary = suggested_fix or "Deduplicate join keys on the right/many side before aggregating."
        enriched_fix_proof = (
            f"Recommended fix: {rec_summary} "
            f"Telemetry proof: rows {fmt(r_start)} → {fmt(r_end)}, sum {fmt(s_start, NO_TOTAL)} → {fmt(s_end, NO_TOTAL)}."
        )
        display_expl["fix_and_proof"] = enriched_fix_proof
        if display_expl.get("plain_text"):
            display_expl["plain_text"] = str(display_expl["plain_text"]).replace(
                "No automatic fix was applied.",
                enriched_fix_proof,
            )

    if display_expl:
        is_llm = display_expl.get("source") == "llm"
        model_name = esc(display_expl.get("model"))
        tone, label = (
            ("info", "LLM" + (f" · {model_name}" if model_name else ""))
            if is_llm
            else ("warn", "Deterministic fallback" + (f" · {model_name} not used" if model_name else ""))
        )
        parts = "".join(
            f"<h4>{title}</h4><p>{esc(display_expl.get(key))}</p>"
            for title, key in (
                ("What happened", "summary"),
                ("Why it happened", "why_it_happened"),
                ("Fix and proof", "fix_and_proof"),
            )
            if display_expl.get(key)
        ) or f"<p>{esc(display_expl.get('plain_text'), 'No explanation available.')}</p>"
        st.markdown(
            f"<div class='panel explain t-{tone}'><span class='badge'>Source: {label}</span>{parts}"
            f"<div class='dim' style='margin-top:18px'>Code made the decision. The explanation only restates it.</div></div>",
            unsafe_allow_html=True,
        )
        if display_expl.get("fallback_reason") and not is_llm:
            st.caption(f"Fallback reason: {strip_ansi(display_expl.get('fallback_reason'))}")
        with st.expander("Full explanation text"):
            st.text(strip_ansi(display_expl.get("plain_text")))
    else:
        st.info("No explanation available yet.")

    # ---------------- detectors -------------------------------------------
    section("Detector breakdown", "Findings from the fan-out detector, the general detector and the base runner.")
    groups = group_bugs(bugs)
    for tab, (name, items) in zip(st.tabs([f"{n} ({len(i)})" for n, i in groups.items()]), groups.items()):
        with tab:
            if not items:
                st.markdown(f"<div class='dim'>No {name.lower()} findings.</div>", unsafe_allow_html=True)
            for b in items:
                sev = esc(b.get("severity"), "Medium")
                tone = "bad" if sev in ("Critical", "High") else "warn"
                hint = f"<p><b>Suggested fix:</b> {esc(b.get('suggested_fix'))}</p>" if b.get("suggested_fix") else ""
                st.markdown(
                    f"<div class='bug t-{tone}'><b>{esc(b.get('bug_type'), 'Finding')}</b> "
                    f"<span class='badge' style='margin-left:8px'>{sev}</span><p>{esc(b.get('description'))}</p>{hint}"
                    f"<div class='dim mono' style='margin-top:8px'>step: {esc(b.get('suspicious_step_id'), 'n/a')}</div></div>",
                    unsafe_allow_html=True,
                )
                if b.get("evidence"):
                    with st.expander("Evidence"):
                        st.json(b["evidence"])

    # ---------------- step trace (slot 1) ---------------------------------
    section("Step trace", "Row volume and duration across each phase of the query.")
    try:
        render_existing_dashboard(analysis)
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Existing dashboard slot failed: {strip_ansi(exc)}")

    with st.expander("Inspect raw engine payloads"):
        st.json({"analysis": analysis, "fix_result": fix, "explanation": expl}, expanded=False)

st.markdown(
    "<div style='border-top:1px solid var(--line);padding-top:22px;margin-top:56px;color:#5a6582;font:11.5px "
    '"JetBrains Mono",monospace;letter-spacing:1.2px\'>ECHO · ENTERPRISE SQL INTELLIGENCE & OBSERVABILITY PLATFORM'
    "<span style='float:right'>TRACE THE BUG. PROVE THE FIX.</span></div>",
    unsafe_allow_html=True,
)