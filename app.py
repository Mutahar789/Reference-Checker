"""Reference Checker: local Streamlit app."""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import tempfile
import threading
from collections import deque
from pathlib import Path

import streamlit as st
from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx

from check_ref import check_pdf, db_path


def load_env(path: Path = Path(__file__).parent / ".env") -> None:
    """KEY=value lines from .env; variables already set in the shell win."""
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, val = line.partition("=")
            if sep and key.strip() and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), val.strip().strip("\"'"))


load_env()
KEYS = dict(s2_key=os.getenv("S2_API_KEY", ""),
            openalex_key=os.getenv("OPENALEX_KEY", ""),
            crossref_mailto=os.getenv("CROSSREF_MAILTO", ""))

st.set_page_config(page_title="Reference Checker", page_icon="📑", layout="wide")


# ---------- sidebar ----------

with st.sidebar:
    st.title("📑 Reference Checker")
    st.caption("Flags hallucinated citations and wrong author lists in a paper PDF.")

    st.markdown("**Offline databases**")
    for label, name in (("DBLP", "dblp.db"), ("ACL Anthology", "acl.db")):
        p = db_path(name)
        if p:
            built = dt.date.fromtimestamp(p.stat().st_mtime)
            st.caption(f"✅ {label}: built {built}, {p.stat().st_size / 1e9:.1f} GB")
        else:
            st.caption(f"➖ {label}: not found, using the online API")

    st.markdown("**API keys** (`.env`)")
    st.caption(f"{'✅' if KEYS['s2_key'] else '➖'} Semantic Scholar")
    st.caption(f"{'✅' if KEYS['openalex_key'] else '➖'} OpenAlex")


# ---------- check ----------

def run_check(data: bytes) -> dict | None:
    with st.status("Checking references…", expanded=True) as status:
        head, log_box = st.empty(), st.empty()
        log: deque[str] = deque(maxlen=80)
        ctx, lock = get_script_run_ctx(), threading.Lock()

        def cb(ev):  # called from hallucinator's worker threads too
            with lock:
                add_script_run_ctx(threading.current_thread(), ctx)
                update(ev)

        def update(ev):
            k = ev["kind"]
            if k == "extracted":
                head.markdown(f"Extracted **{ev['n_refs']}** references.")
            elif k == "checking":
                head.markdown(f"Pass {ev['pass']} · `{ev['index']}/{ev['total']}` "
                              f"· *{ev['title'][:80]}*")
            elif k == "result":
                log.append(f"[pass {ev['pass']}] {ev['index']}/{ev['total']} "
                           f"{ev['status']} {ev['source']}".rstrip())
            elif k == "rate_limit":
                log.append(f"rate-limit wait on {ev['db_name']}")
            elif k == "cross_check":
                log.append(f"cross-check ({', '.join(ev['sources'])}): {ev['title'][:60]}")
            if log:
                log_box.code("\n".join(log), language=None)

        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            tmp.write(data)
            tmp.flush()
            try:
                summary = check_pdf(tmp.name, progress=cb, **KEYS)
            except Exception as e:
                status.update(label=f"Failed: {e}", state="error")
                return None
        status.update(label="Done", state="complete", expanded=False)
        return summary


# ---------- results ----------

SECTIONS = [  # status, heading, expanded, show details
    ("has_issues", "⚠️ Issues", True, True),
    ("not_found", "❌ Not found: possible hallucinations, verify manually", True, True),
    ("url_ref", "🌐 Web references (not academic papers, authors not checked)", False, False),
    ("verified", "✅ Verified", False, False),
    ("parser_artifact", "🔧 Parser artifacts (ignore)", False, False),
]


def render(v, details: bool):
    where = f"[{v.source or 'link'}]({v.paper_url})" if v.paper_url else v.source
    st.markdown(f"**{v.title or '(no title)'}**" + (f" · {where}" if where else ""))
    if details:
        st.caption("Cited: " + (", ".join(v.cited_authors) or "none"))
        if v.found_authors:
            st.caption("Database: " + ", ".join(v.found_authors))
        for i in v.issues:
            st.markdown(f"- `{i['code']}` {i['detail']}")
        if v.status == "not_found" and v.failed_dbs:
            st.caption(f"⚠️ Lookup failed on {', '.join(v.failed_dbs)}: rerun before trusting this.")
        st.divider()


def show(summary: dict):
    by = summary["by_status"]
    cols = st.columns(5)
    cols[0].metric("Total", summary["total"])
    for col, (status, label) in zip(cols[1:], [("verified", "Verified"), ("has_issues", "Issues"),
                                               ("not_found", "Not found"), ("url_ref", "Web")]):
        col.metric(label, len(by.get(status, [])))
    for status, heading, expanded, details in SECTIONS:
        if vs := by.get(status):
            with st.expander(f"{heading} ({len(vs)})", expanded=expanded):
                for v in vs:
                    render(v, details)


# ---------- page ----------

pdf = st.file_uploader("Paper PDF", type=["pdf"])
if pdf is None:
    st.info("Upload a PDF to start.")
    st.stop()

data = pdf.getvalue()
fp = hashlib.sha1(data).hexdigest()
if st.button("Check references", type="primary"):
    st.session_state["result"] = (fp, run_check(data))

result = st.session_state.get("result")
if result and result[0] == fp and result[1]:
    show(result[1])
