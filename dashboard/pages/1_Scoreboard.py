"""ECHO Scoreboard: how well ECHO finds each known bug type.

Where the numbers come from (first one that works):
  1. Gold, the team's analytics tables in PostgreSQL (gold.gold_scoreboard), when the
     DATABASE_URL environment variable is set and the database answers.
  2. benchmark/benchmark_results.json, written by the benchmark runner. Real numbers too,
     just read straight from the file.
The page says which source it is showing. It never invents a number: a value the source
does not have is shown as "n/a".
"""
import json
import os
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import altair as alt
import pandas as pd
import streamlit as st

st.set_page_config(page_title="ECHO | Scoreboard", page_icon="◈", layout="wide")

ROOT = Path(__file__).resolve().parents[2]
APP_FILE = ROOT / "dashboard" / "app.py"
RESULTS_FILE = ROOT / "benchmark" / "benchmark_results.json"
OVERALL = "ALL"
BUG_ORDER = ["JOIN Fan-out", "Inflated Totals", "Lost Rows in a LEFT JOIN", "NULL Join Keys", "Key Type Mismatch"]
COLUMNS = [
    "benchmark_run_id", "mode", "run_date", "is_baseline", "git_commit", "bug_type", "is_overall",
    "total_cases", "broken_cases", "clean_cases", "detected", "detection_rate", "right_step",
    "right_step_rate", "right_step_coverage", "false_alarms", "false_alarm_rate",
    "fixes_proposed", "fixes_passed", "fix_pass_rate", "error_cases",
]

# --------------------------------------------------------------------------- #
# Same look as the main page: reuse the CSS of dashboard/app.py when we can.
# --------------------------------------------------------------------------- #
FALLBACK_CSS = (
    "<style>.stApp{background:#0a0e16;color:#e8ecf6}[data-testid=stSidebar]{background:#0b101a}"
    ".stApp p,.stApp h1,.stApp h2,.stApp h3,.stApp label{color:#e8ecf6}"
    "[data-testid=stAppDeployButton]{display:none!important}</style>"
)
PAGE_CSS = """
<style>
.srow{display:grid;grid-template-columns:210px 1fr 190px;gap:16px;align-items:center;padding:11px 0;border-bottom:1px solid var(--line)}
.srow:last-child{border-bottom:none}
.sname{font-weight:600;font-size:14px}
.sbar{height:9px;border-radius:99px;background:#1a2336;overflow:hidden}
.sbar i{display:block;height:100%;border-radius:99px;background:var(--c,var(--cy))}
.sval{font:500 12.5px 'JetBrains Mono',monospace;color:var(--dim);text-align:right}
.sval b{color:var(--text);font-weight:600}
.shead{display:grid;grid-template-columns:210px 1fr 190px;gap:16px;padding-bottom:8px;border-bottom:1px solid var(--line2);
font:600 10.5px 'JetBrains Mono',monospace;color:var(--dim);letter-spacing:1.2px;text-transform:uppercase}
.shead span:last-child{text-align:right}
@media(max-width:900px){.srow,.shead{grid-template-columns:1fr}.sval,.shead span:last-child{text-align:left}}
</style>
"""


@st.cache_resource
def shared_css() -> str:
    try:
        match = re.search(r'CSS = """(.*?)"""', APP_FILE.read_text(encoding="utf-8"), re.S)
        if match and "<style>" in match.group(1):
            return match.group(1)
    except OSError:
        pass
    return FALLBACK_CSS


st.markdown(shared_css() + PAGE_CSS, unsafe_allow_html=True)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def num(v: Any) -> Optional[float]:
    """A finite number or None (None, NaN, strings and booleans are rejected)."""
    if v is None or isinstance(v, (bool, str)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def pct(v: Any) -> str:
    n = num(v)
    if n is None:
        return "n/a"
    return f"{n:.0f}%" if abs(n - round(n)) < 0.005 else f"{n:.1f}%"


def count(v: Any) -> str:
    n = num(v)
    return "n/a" if n is None else f"{int(n):,}"


def tone_for_rate(v: Any) -> str:
    n = num(v)
    if n is None:
        return "idle"
    return "ok" if n >= 90 else "warn" if n >= 60 else "bad"


def esc(v: Any) -> str:
    import html

    return html.escape("" if v is None else str(v))


def kpi(label: str, value: str, sub: str, tone: str) -> str:
    return (
        f"<div class='kpi t-{tone}'><div class='l'>{esc(label)}</div>"
        f"<div class='v'>{esc(value)}</div><div class='s'>{esc(sub)}</div></div>"
    )


# --------------------------------------------------------------------------- #
# Data sources
# --------------------------------------------------------------------------- #
def _clean_frame(df: pd.DataFrame) -> pd.DataFrame:
    for col in df.columns:
        if col in ("benchmark_run_id", "mode", "git_commit", "bug_type", "run_date", "is_baseline", "is_overall"):
            continue
        df[col] = df[col].map(num).astype(object).where(df[col].map(num).notna(), None)
    df["run_date"] = pd.to_datetime(df["run_date"], errors="coerce", utc=True)
    return df


@st.cache_data(ttl=60, show_spinner=False)
def _gold_frame(url: str) -> pd.DataFrame:
    """All rows of gold.gold_scoreboard. Raises on any problem, so a failure is never cached."""
    import psycopg2

    conn = psycopg2.connect(url, connect_timeout=3)
    try:
        with conn.cursor() as cur:
            cur.execute("select * from gold.gold_scoreboard order by run_date, benchmark_run_id")
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        raise LookupError("gold.gold_scoreboard has no rows yet")
    df = pd.DataFrame(rows, columns=names)
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = None
    return _clean_frame(df[COLUMNS].copy())


def load_gold() -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    """Gold as a table, or (None, why not)."""
    url = os.getenv("DATABASE_URL")
    if not url:
        return None, "DATABASE_URL is not set"
    try:
        return _gold_frame(url), None
    except Exception as exc:  # noqa: BLE001 - any failure just means "use the file instead"
        first_line = (str(exc).strip().splitlines() or [""])[0]
        return None, f"{type(exc).__name__}: {first_line}"


@st.cache_data(ttl=30, show_spinner=False)
def load_file() -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    """The benchmark runner's own result file, shaped like the Gold table."""
    if not RESULTS_FILE.exists():
        return None, f"{RESULTS_FILE.name} was not found"
    try:
        data = json.loads(RESULTS_FILE.read_text(encoding="utf-8"))
        summary = data["summary"]
        mode = str(data.get("mode") or "full")
    except (OSError, ValueError, KeyError) as exc:
        return None, f"{RESULTS_FILE.name} could not be read ({type(exc).__name__})"
    stamp = datetime.fromtimestamp(RESULTS_FILE.stat().st_mtime).astimezone()
    base = {"benchmark_run_id": "file", "mode": mode, "run_date": stamp, "is_baseline": None, "git_commit": None}
    rows: List[Dict[str, Any]] = []
    for name, item in as_dict(summary.get("per_type")).items():
        rows.append({
            **base, "bug_type": name, "is_overall": False,
            "total_cases": item.get("total"), "broken_cases": item.get("total"), "clean_cases": None,
            "detected": item.get("detected"), "detection_rate": item.get("detection_rate"),
            "right_step": item.get("right_step"), "right_step_rate": item.get("right_step_accuracy"),
            "right_step_coverage": item.get("right_step_coverage"),
        })
    rows.append({
        **base, "bug_type": OVERALL, "is_overall": True,
        "total_cases": summary.get("total_cases"), "broken_cases": summary.get("broken_cases"),
        "clean_cases": summary.get("clean_cases"), "detected": summary.get("detected_cases"),
        "detection_rate": summary.get("detection_rate"),
        "right_step": None, "right_step_rate": summary.get("right_step_accuracy"),
        "right_step_coverage": summary.get("right_step_coverage"),
        "false_alarms": summary.get("false_positives"), "false_alarm_rate": summary.get("false_positive_rate"),
        "error_cases": summary.get("failed_cases"),
    })
    df = pd.DataFrame(rows)
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = None
    return _clean_frame(df[COLUMNS].copy()), None


def as_dict(v: Any) -> Dict[str, Any]:
    return v if isinstance(v, dict) else {}


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #
st.markdown(
    "<span class='eyebrow'>BENCHMARK RESULTS</span>"
    "<div class='hero' style='font-size:clamp(30px,3.6vw,44px)'>Scoreboard</div>"
    "<div class='lead'>How well ECHO finds bugs we already know about, measured on the benchmark. "
    "These numbers are measured, not estimated.</div>",
    unsafe_allow_html=True,
)

gold_df, gold_problem = load_gold()
if gold_df is not None:
    frame, source_label, source_tone = gold_df, "SOURCE: GOLD (POSTGRESQL)", "ok"
    problem = None
else:
    frame, problem = load_file()
    source_label, source_tone = "SOURCE: BENCHMARK FILE", "info"

if frame is None:
    st.markdown(
        "<div class='panel t-warn'><span class='badge'>NO RESULTS YET</span>"
        "<p class='dim' style='margin:12px 0 0;font-size:13px;line-height:1.7'>"
        "No benchmark results were found. Run the benchmark once "
        "(<code>python -m benchmark.data_generator</code> then <code>python -m benchmark.run_benchmark</code>) "
        "and reload this page.</p>"
        f"<div class='dim' style='margin-top:10px;font-size:12px'>Gold: {esc(gold_problem)}. File: {esc(problem)}.</div></div>",
        unsafe_allow_html=True,
    )
    st.stop()

modes = [m for m in ("full", "quick") if m in set(frame["mode"])] or sorted(set(frame["mode"]))
mode = modes[0]
if len(modes) > 1:
    mode = st.radio("Benchmark set", modes, horizontal=True,
                    help="full = every case. quick = the small subset that runs on every pull request.")
frame = frame[frame["mode"] == mode]
runs = frame.drop_duplicates("benchmark_run_id").sort_values("run_date", na_position="first")
latest_id = runs.iloc[-1]["benchmark_run_id"]
latest = frame[frame["benchmark_run_id"] == latest_id]
overall_rows = latest[latest["bug_type"] == OVERALL]
if overall_rows.empty:
    st.warning("This run has no overall (ALL) row, so the headline numbers cannot be shown.")
    st.stop()
overall = overall_rows.iloc[0]

run_date = overall["run_date"]
when = run_date.strftime("%Y-%m-%d %H:%M") if pd.notna(run_date) else "unknown date"
commit = f" · commit {esc(str(overall['git_commit'])[:7])}" if overall["git_commit"] else ""
baseline = " · <b>baseline run</b>" if overall["is_baseline"] is True else ""
st.markdown(
    f"<span class='badge live t-{source_tone}'>{source_label}</span>"
    f"<span class='dim' style='margin-left:12px'>{esc(mode)} · {esc(when)}{commit}{baseline}</span>",
    unsafe_allow_html=True,
)
if gold_df is None and gold_problem and gold_problem != "DATABASE_URL is not set":
    st.caption(f"Gold is not reachable right now ({gold_problem}), so the benchmark file is shown instead.")

# ---------------- headline numbers ---------------------------------------- #
st.markdown("<div class='sec'>Headline numbers</div><div class='sub'>All cases of the latest run together.</div>",
            unsafe_allow_html=True)
k1, k2, k3, k4 = st.columns(4, gap="medium")
broken, clean = num(overall["broken_cases"]), num(overall["clean_cases"])
k1.markdown(kpi("Detection rate", pct(overall["detection_rate"]),
                f"{count(overall['detected'])} of {count(broken)} broken cases", tone_for_rate(overall["detection_rate"])),
            unsafe_allow_html=True)
k2.markdown(kpi("Right step", pct(overall["right_step_rate"]),
                "of detected bugs pointed at the correct step", tone_for_rate(overall["right_step_rate"])),
            unsafe_allow_html=True)
fa, far = num(overall["false_alarms"]), overall["false_alarm_rate"]
k3.markdown(kpi("False alarms", count(fa),
                f"on {count(clean)} clean cases ({pct(far)})" if clean is not None else "clean cases not reported",
                "idle" if fa is None else "ok" if fa == 0 else "warn"),
            unsafe_allow_html=True)
k4.markdown(kpi("Fix pass rate", pct(overall["fix_pass_rate"]),
                f"{count(overall['fixes_passed'])} of {count(overall['fixes_proposed'])} proposed fixes"
                if num(overall["fixes_proposed"]) is not None else "not in this source",
                tone_for_rate(overall["fix_pass_rate"])),
            unsafe_allow_html=True)
st.caption(f"{count(overall['total_cases'])} cases in this run: {count(broken)} with a known bug, {count(clean)} clean."
           + (f" {count(overall['error_cases'])} case(s) failed to run and count as missed." if (num(overall["error_cases"]) or 0) > 0 else ""))

# ---------------- per bug type -------------------------------------------- #
st.markdown("<div class='sec'>By bug type</div><div class='sub'>How many known bugs of each kind ECHO found.</div>",
            unsafe_allow_html=True)
by_type = {r["bug_type"]: r for _, r in latest.iterrows() if r["bug_type"] != OVERALL}
ordered = [n for n in BUG_ORDER if n in by_type] + sorted(n for n in by_type if n not in BUG_ORDER)
rows_html = []
for name in ordered:
    r = by_type[name]
    rate = num(r["detection_rate"])
    width = 0 if rate is None else max(0, min(100, rate))
    right = f" · right step <b>{pct(r['right_step_rate'])}</b>" if num(r["right_step_rate"]) is not None else ""
    rows_html.append(
        f"<div class='srow t-{tone_for_rate(rate)}'><div class='sname'>{esc(name)}</div>"
        f"<div class='sbar'><i style='width:{width}%'></i></div>"
        f"<div class='sval'><b>{count(r['detected'])}/{count(r['broken_cases'])}</b> · {pct(rate)}{right}</div></div>"
    )
st.markdown(
    "<div class='panel'><div class='shead'><span>Bug type</span><span>Detection</span><span>Found · accuracy</span></div>"
    + ("".join(rows_html) or "<div class='dim' style='padding:12px 0'>No per-type rows in this run.</div>")
    + "</div>",
    unsafe_allow_html=True,
)

# ---------------- trend ---------------------------------------------------- #
st.markdown("<div class='sec'>Trend</div><div class='sub'>Overall detection rate of each benchmark run.</div>",
            unsafe_allow_html=True)
history = frame[frame["bug_type"] == OVERALL].dropna(subset=["detection_rate"]).copy()
history["detection_rate"] = history["detection_rate"].astype(float)
history = history.sort_values("run_date")
if len(history) < 2:
    st.caption("The trend appears once there are at least two runs of this benchmark set.")
else:
    history["label"] = history["run_date"].dt.strftime("%Y-%m-%d %H:%M")
    chart = (
        alt.Chart(history[["label", "run_date", "detection_rate", "false_alarms"]].assign(
            false_alarms=lambda d: d["false_alarms"].map(num)))
        .mark_line(point=alt.OverlayMarkDef(size=70), color="#8b9bff", strokeWidth=2.5)
        .encode(
            x=alt.X("run_date:T", title=None, axis=alt.Axis(labelColor="#97a3bd")),
            y=alt.Y("detection_rate:Q", title="Detection rate (%)", scale=alt.Scale(domain=[0, 100]),
                    axis=alt.Axis(labelColor="#97a3bd", titleColor="#97a3bd")),
            tooltip=[alt.Tooltip("label:N", title="Run"), alt.Tooltip("detection_rate:Q", title="Detection %", format=".1f"),
                     alt.Tooltip("false_alarms:Q", title="False alarms")],
        )
        .properties(height=280)
        .configure(background="transparent", view=alt.ViewConfig(stroke=None))
        .configure_axis(gridColor="#1b2438", domainColor="#2b3856", tickColor="#2b3856")
    )
    st.altair_chart(chart, use_container_width=True)

st.caption("Detection rate = broken cases found / broken cases. Right step = detected cases pointing at the correct step / "
           "detected cases. False alarms = clean cases where ECHO reported a bug.")
