"""Streamlit rendering for the analyzer result.

Every widget key is built from `key_prefix` plus an index, so the panel can be rendered several times
(or in several pages) without StreamlitDuplicateElementKey. `st_module` exists only for testing.
"""
from typing import Any, Dict, Optional

SEVERITY_ICON = {"Critical": "🛑", "High": "🔴", "Medium": "🟠", "Low": "🟡"}
BADGE = {"ok": "✅ No problems found", "warning": "⚠️ Potential issues", "error": "❌ Problems found"}


def _apply(st, editor_key: str, sql: str):
    """on_click callback: runs BEFORE the next rerun, the only moment a widget's state may be set."""
    st.session_state[editor_key] = sql


def render_sql_check(result: Dict[str, Any], key_prefix: str = "chk", editor_key: Optional[str] = None,
                     st_module: Any = None) -> None:
    st = st_module
    if st is None:
        import streamlit as st  # noqa: PLC0415
    p = key_prefix
    original, fixed = result.get("original_query", ""), result.get("fixed_query", "")
    st.subheader(BADGE.get(result.get("status"), "SQL check"))

    # Show schema hint if schema is missing
    if result.get("requires_schema"):
        st.info("💡 Tip: Provide your CREATE TABLE statements or connect a database to enable deeper schema validation, including table names, column names, data types, and relationships.")

    left, right = st.columns(2)
    left.markdown("**Original query**")
    left.code(original, language="sql")
    right.markdown("**Corrected query**")
    right.code(fixed, language="sql")        # st.code already has a copy button
    v = result.get("validation") or {}
    if fixed == original:
        right.caption("No automatic change was made.")
    detail = f" - {v['detail']}" if v.get("detail") else ""
    right.caption(f"Validation: {v.get('status', 'unavailable')} ({v.get('method', 'none')}){detail}")
    if result.get("explanation") and fixed != original:
        st.caption(result["explanation"])
    if editor_key and fixed != original:
        st.button("Use corrected SQL in editor", key=f"{p}_apply", on_click=_apply, args=(st, editor_key, fixed))

    errors = result.get("errors") or []
    if errors:
        st.markdown("#### SQL error report")
    for e in errors:
        loc = f" - line {e['line']}, column {e['column']}" if e.get("line") else ""
        kind = "confirmed" if e.get("confirmed") else "potential"
        st.markdown(f"{SEVERITY_ICON.get(e.get('severity'), '')} **{e.get('severity')} · {e.get('category')} · {kind}** "
                    f"— {e.get('message')}{loc}")

    for i, part in enumerate(result.get("partial_fixes") or []):
        with st.expander(f"Partial repair {i + 1} (still not valid)"):
            st.code(part.get("partial_fix", ""), language="sql")
            st.caption(f"Still invalid: {part.get('still_invalid')}")
    for i, s in enumerate(result.get("suggested_fixes") or []):
        with st.expander(f"Suggested fix {i + 1}: {s.get('code')} (confidence {s.get('confidence')})"):
            st.code(s.get("sql", ""), language="sql")
            if s.get("note"):
                st.caption(s["note"])
            if s.get("needs_input"):
                st.caption("Needs your decision: " + s["needs_input"])
            if editor_key:
                st.button("Use this suggestion in editor", key=f"{p}_apply_s{i}", on_click=_apply,
                          args=(st, editor_key, s.get("sql", "")))
    for i, q in enumerate(result.get("needs_input") or []):
        st.warning(q)