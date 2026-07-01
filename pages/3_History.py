"""
History page — incident history and audit trail.

Searchable and filterable view of everything that has happened:
incidents created, fixes recommended, human decisions made,
executions run, and rollbacks triggered. This is the compliance
and governance view of the system.
"""

from audit_manager import verify_chain_integrity
from data_access import (
    get_incident_history,
    get_audit_log,
    get_all_link_ids,
    get_distinct_audit_event_types,
)
import sys
import os
import json

import streamlit as st
import plotly.express as px
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


st.set_page_config(page_title="History — NOC Copilot",
                   layout="wide", page_icon="📋")
st.title("📋 Incident History & Audit Trail")


def status_icon(status: str) -> str:
    icons = {
        "resolved": "✅",
        "open": "🔓",
        "rejected": "❌",
        "rollback_triggered": "↩️",
        "pending_approval": "⏳",
        "executing": "⚙️",
    }
    return icons.get(status, "⚪")


# ── sidebar filters ────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("🔎 Filters")

    all_links = ["All"] + get_all_link_ids()
    link_filter = st.selectbox("Filter by link", options=all_links)

    status_options = ["All", "open", "resolved",
                      "rejected", "rollback_triggered"]
    status_filter = st.selectbox(
        "Filter by incident status", options=status_options)

    days_back = st.slider("Look back (days)", min_value=1,
                          max_value=30, value=7)

    st.divider()
    st.header("🔒 Audit Chain")
    if st.button("Verify integrity", use_container_width=True):
        result = verify_chain_integrity()
        if result["status"] == "intact":
            st.success(
                f"Chain intact — {result['entries_checked']} entries verified."
            )
        elif result["status"] == "empty":
            st.info("Audit log is empty.")
        else:
            st.error(
                f"Chain compromised at entry #{result['first_broken_at']}. "
                "Investigate immediately."
            )


# ── incident history table ─────────────────────────────────────────────────────
st.subheader("Incident History")

history = get_incident_history(
    link_id_filter=link_filter,
    status_filter=status_filter,
    days_back=days_back,
)

if history.empty:
    st.info("No incidents found for the selected filters.")
else:
    # ── summary chart ──────────────────────────────────────────────────────
    status_counts = history["incident_status"].value_counts().reset_index()
    status_counts.columns = ["Status", "Count"]

    color_map = {
        "resolved": "#2ecc71",
        "open": "#3498db",
        "rejected": "#e74c3c",
        "rollback_triggered": "#e67e22",
    }

    col_chart, col_space = st.columns([1, 2])
    with col_chart:
        pie = px.pie(
            status_counts,
            names="Status",
            values="Count",
            title="Incidents by Status",
            color="Status",
            color_discrete_map=color_map,
            height=280,
        )
        pie.update_layout(margin=dict(l=0, r=0, t=40, b=0),
                          legend_orientation="h")
        st.plotly_chart(pie, use_container_width=True)

    st.divider()

    # ── per-incident expandable rows ───────────────────────────────────────
    for _, row in history.iterrows():
        inc_id = row.get("incident_id", "?")
        link = row.get("link_id", "unknown")
        cause = row.get("root_cause", "unknown")
        inc_status = row.get("incident_status", "unknown")
        severity = row.get("severity", "unknown")
        created = str(row.get("created_at", ""))[:19]
        fix_id = row.get("fix_id")
        fix_status = row.get("fix_status", "none")

        header = (
            f"{status_icon(inc_status)} Incident #{inc_id} — **{link}** — "
            f"`{cause}` — {created}"
        )

        with st.expander(header):
            left, right = st.columns(2)
            left.markdown(f"**Link:** `{link}`")
            left.markdown(f"**Root cause:** `{cause}`")
            left.markdown(f"**Severity:** `{severity.upper()}`")
            right.markdown(f"**Incident status:** `{inc_status}`")
            right.markdown(
                f"**Fix ID:** `{int(fix_id) if not pd.isna(fix_id) else 'none'}`"
            )
            right.markdown(f"**Fix status:** `{fix_status}`")

            if row.get("explanation"):
                st.markdown("**AI Explanation:**")
                st.markdown(row["explanation"])

            steps = row.get("steps", [])
            if steps:
                st.markdown("**Remediation steps that were applied:**")
                for step in steps:
                    with st.container(border=True):
                        st.markdown(
                            f"**Step {step.get('step_number', '?')}: "
                            f"{step.get('title', 'untitled')}**"
                        )
                        st.markdown(step.get("action", ""))
                        cmds = [c for c in step.get(
                            "command_examples", []) if c.strip()]
                        for cmd in cmds:
                            st.code(cmd, language="bash")

            if not pd.isna(row.get("decision")):
                st.markdown("**Human decision:**")
                dcol1, dcol2 = st.columns(2)
                dcol1.markdown(f"Decision: `{row['decision']}`")
                dcol1.markdown(f"By: `{row.get('decided_by', 'unknown')}`")
                dcol2.markdown(f"At: `{str(row.get('decided_at', ''))[:19]}`")
                if row.get("approval_comment"):
                    dcol2.markdown(f"Comment: *{row['approval_comment']}*")

    st.divider()

    # ── export ─────────────────────────────────────────────────────────────
    export_df = history.drop(columns=["steps"], errors="ignore")
    csv = export_df.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="⬇️ Export incident history as CSV",
        data=csv,
        file_name=f"noc_incident_history_{days_back}d.csv",
        mime="text/csv",
    )


st.divider()


# ── raw audit log ─────────────────────────────────────────────────────────────
st.subheader("Raw Audit Log")
st.caption(
    "Every system event in chronological order. Hashed chain for tamper-evidence.")

with st.sidebar:
    st.divider()
    event_types = get_distinct_audit_event_types()
    event_filter = st.selectbox(
        "Filter audit log by event type", options=event_types)
    audit_limit = st.slider("Max entries to show",
                            min_value=20, max_value=500, value=100)

audit_df = get_audit_log(limit=audit_limit, event_type_filter=event_filter)

if audit_df.empty:
    st.info("No audit log entries yet.")
else:
    for _, entry in audit_df.iterrows():
        try:
            details = json.loads(entry["details"]) if entry["details"] else {}
        except (json.JSONDecodeError, TypeError):
            details = {"raw": entry["details"]}

        # strip the chain hashes from display — they clutter the UI
        display_details = {
            k: v for k, v in details.items()
            if k not in ("entry_hash", "previous_hash")
        }

        with st.expander(
            f"`{entry['event_type']}` — ref #{entry['reference_id']} — "
            f"{str(entry['timestamp'])[:19]}"
        ):
            st.json(display_details)
