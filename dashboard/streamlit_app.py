"""Streamlit operations dashboard for the HCIT support team.

Run: streamlit run dashboard/streamlit_app.py
Uses the same storage backend as the API (Oracle in production).
"""

import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ticket_manager import build_default  # noqa: E402

st.set_page_config(page_title="HCIT Support Console", layout="wide")


@st.cache_resource
def manager():
    return build_default()


tm = manager()
st.title("Healthcare IT Support Console")
st.info("For live, auto-updating views use the real-time console at /console on the API server.")
st.caption(f"Storage: {tm.s.db_backend} | LLM: {tm.s.llm_model} "
           f"({'online' if tm.triage.available() else 'offline - rule playbooks in use'})")

stats = tm.stats()
c1, c2, c3, c4 = st.columns(4)
c1.metric("Total tickets", stats["total"])
c2.metric("Open, patient-care impact", stats["patient_care_open"])
c3.metric("SLA breaches", stats["sla_breaches"])
c4.metric("P1 / Critical", stats["by_severity"].get("CRITICAL", 0))

with st.expander("Ingest logs"):
    uploaded = st.file_uploader("Log file", type=["log", "txt"])
    if uploaded and st.button("Analyze and create tickets"):
        text = uploaded.read().decode("utf-8", errors="ignore")
        res = tm.ingest_logs(text, actor="dashboard")
        st.success(f"Created {len(res['created'])} tickets, {len(res['recurred'])} repeats of open ones")
        st.rerun()

status = st.selectbox("Status", ["ALL", "OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"])
tickets = tm.repo.list_tickets(status=None if status == "ALL" else status)
if tickets:
    df = pd.DataFrame(tickets)
    st.dataframe(
        df[["id", "priority", "severity", "category", "status", "summary", "sla_due", "assigned_to"]],
        use_container_width=True, hide_index=True,
    )
    tid = st.selectbox("Ticket", df["id"].tolist())
    t = tm.repo.get_ticket(int(tid))
    st.subheader(f"#{t['id']} {t['summary']}")
    st.code(t["log_entry"] or "", language="text")
    triage = t.get("ai_triage") or {}
    st.markdown(f"**Triage source:** {triage.get('source')}  |  "
                f"**Probable cause:** {triage.get('probable_cause', '')}")
    for step in triage.get("recommended_steps", []):
        st.markdown(f"- {step}")
    new_status = st.selectbox("Update status", ["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"],
                              index=["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"].index(t["status"]))
    if st.button("Save"):
        tm.update(int(tid), {"status": new_status}, actor="dashboard")
        st.rerun()
else:
    st.info("No tickets yet. Ingest a log file above.")
