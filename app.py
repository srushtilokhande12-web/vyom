"""
NOC Copilot — main Streamlit entry point.

Run with:  streamlit run app.py
"""

import sys
import os

import streamlit as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

st.set_page_config(
    page_title="NOC Copilot",
    page_icon="🛡️",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.sidebar.title("🛡️ NOC Copilot")
st.sidebar.caption("Air-Gapped Predictive Network Operations")
st.sidebar.divider()

st.sidebar.markdown("""
**Navigation**
- 📊 Dashboard — live network health
- 🔧 Fixes — approval queue
- 📋 History — incident audit trail
""")

st.sidebar.divider()
st.sidebar.markdown(
    "<small>All inference runs locally.<br>No data leaves this machine.</small>",
    unsafe_allow_html=True,
)

# landing page content — the sidebar pages handle their own full-page content
st.title("Welcome to NOC Copilot")
st.markdown("""
This system monitors your MPLS/SD-WAN network in real time, predicts failures 
before they cause user-visible impact, diagnoses root causes, and recommends 
step-by-step remediation — all running entirely offline on this machine.

**Use the sidebar to navigate between pages.**

---

| Page | Purpose |
|------|---------|
| 📊 Dashboard | Live metrics, link health status, active predictions |
| 🔧 Fixes | Human approval queue — review and act on recommended fixes |
| 📋 History | Full incident history with audit trail |
""")

st.info(
    "All autonomous actions require human approval before execution. "
    "Every decision is recorded in the tamper-evident audit log.",
    icon="🔒"
)
