"""
Dashboard page — live network health overview.

Shows a summary of link states, trending metrics per link,
and the latest predictions with their contributing factors.
Auto-refreshes every 30 seconds if the toggle is on.
"""

from data_access import (
    get_latest_metrics_per_link,
    get_metric_history,
    get_all_link_ids,
    get_recent_predictions,
    get_prediction_summary,
    get_fix_counts,
)
import sys
import os
import time

import streamlit as st
import plotly.graph_objects as go
import plotly.express as px
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


st.set_page_config(page_title="Dashboard — NOC Copilot",
                   layout="wide", page_icon="📊")
st.title("📊 Network Health Dashboard")


def health_color(prob: float) -> str:
    if prob >= 0.7:
        return "🔴"
    elif prob >= 0.4:
        return "🟡"
    return "🟢"


def risk_badge(risk: str) -> str:
    colors = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🟢"}
    return colors.get(risk, "⚪")


# ── auto-refresh ──────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("⚙️ Controls")
    auto_refresh = st.toggle("Auto-refresh (30s)", value=False)
    refresh_now = st.button("🔄 Refresh now")

if auto_refresh:
    time.sleep(30)
    st.rerun()

if refresh_now:
    st.rerun()


# ── top summary cards ─────────────────────────────────────────────────────────
pred_summary = get_prediction_summary()
fix_counts = get_fix_counts()

col1, col2, col3, col4, col5 = st.columns(5)
col1.metric("🔴 Critical Links",  pred_summary.get("critical", 0))
col2.metric("🟡 Warning Links",   pred_summary.get("warning", 0))
col3.metric("🟢 Healthy Links",   pred_summary.get("healthy", 0))
col4.metric("⏳ Pending Approval", fix_counts.get("pending", 0))
col5.metric("✅ Fixes Completed",  fix_counts.get("completed", 0))

st.divider()


# ── link health table ─────────────────────────────────────────────────────────
st.subheader("Link Status Overview")

latest = get_latest_metrics_per_link()
predictions = get_recent_predictions(limit=50)

if latest.empty:
    st.warning(
        "No telemetry data found. Make sure telemetry_generator.py is running.")
    st.stop()

# get the most recent prediction per link to join against latest metrics
if not predictions.empty:
    latest_preds = (
        predictions.sort_values("timestamp", ascending=False)
        .drop_duplicates(subset="link_id")
        [["link_id", "failure_probability", "contributing_factors"]]
    )
    display_df = latest.merge(latest_preds, on="link_id", how="left")
else:
    display_df = latest.copy()
    display_df["failure_probability"] = 0.0
    display_df["contributing_factors"] = [[] for _ in range(len(display_df))]

display_df["failure_probability"] = display_df["failure_probability"].fillna(
    0.0)
display_df["Status"] = display_df["failure_probability"].apply(health_color)

table_cols = [
    "Status", "link_id", "latency_ms", "jitter_ms",
    "packet_loss_pct", "throughput_mbps", "cpu_util_pct",
    "memory_util_pct", "failure_probability"
]
table_df = display_df[table_cols].rename(columns={
    "link_id": "Link",
    "latency_ms": "Latency (ms)",
    "jitter_ms": "Jitter (ms)",
    "packet_loss_pct": "Loss (%)",
    "throughput_mbps": "Throughput (Mbps)",
    "cpu_util_pct": "CPU (%)",
    "memory_util_pct": "Memory (%)",
    "failure_probability": "Failure Probability",
})

st.dataframe(
    table_df,
    use_container_width=True,
    hide_index=True,
    column_config={
        "Failure Probability": st.column_config.ProgressColumn(
            "Failure Probability",
            min_value=0,
            max_value=1,
            format="%.2f",
        )
    }
)

st.divider()


# ── per-link metric charts ────────────────────────────────────────────────────
st.subheader("Metric Trends (last 30 minutes)")

with st.sidebar:
    all_links = get_all_link_ids()
    selected_links = st.multiselect(
        "Links to chart",
        options=all_links,
        default=all_links[:2] if len(all_links) >= 2 else all_links,
    )
    chart_metric = st.selectbox(
        "Metric",
        options=["latency_ms", "jitter_ms", "packet_loss_pct",
                 "throughput_mbps", "cpu_util_pct", "memory_util_pct"],
        index=0
    )

if selected_links:
    fig = go.Figure()
    for link in selected_links:
        history = get_metric_history(link, minutes=30)
        if history.empty:
            continue
        fig.add_trace(go.Scatter(
            x=history["timestamp"],
            y=history[chart_metric],
            mode="lines+markers",
            name=link,
            line=dict(width=2),
            marker=dict(size=4),
        ))

    metric_label = chart_metric.replace("_", " ").title()
    fig.update_layout(
        title=f"{metric_label} — Last 30 Minutes",
        xaxis_title="Time (UTC)",
        yaxis_title=metric_label,
        height=400,
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02),
        margin=dict(l=40, r=20, t=60, b=40),
    )
    st.plotly_chart(fig, use_container_width=True)
else:
    st.info("Select at least one link from the sidebar to view charts.")

st.divider()


# ── recent predictions ────────────────────────────────────────────────────────
st.subheader("Recent Predictions")

recent_preds = get_recent_predictions(limit=15)

if recent_preds.empty:
    st.info("No predictions yet. Run predictive_engine.py to generate them.")
else:
    for _, row in recent_preds.iterrows():
        prob = row["failure_probability"]
        icon = health_color(prob)
        factors = row["contributing_factors"]
        factor_text = (
            ", ".join(f["feature"]
                      for f in factors if f.get("severity", 0) > 0.05)
            if factors else "none identified"
        )

        with st.expander(
            f"{icon} {row['link_id']}  —  {prob:.0%} failure probability  "
            f"({row['timestamp'][:19] if row['timestamp'] else 'unknown time'})"
        ):
            col_a, col_b = st.columns(2)
            col_a.metric("Failure Probability", f"{prob:.1%}")
            col_b.write(f"**Contributing factors:** {factor_text}")

            if factors:
                factor_df = pd.DataFrame(factors)
                if "feature" in factor_df.columns and "severity" in factor_df.columns:
                    bar_fig = px.bar(
                        factor_df.sort_values("severity", ascending=True),
                        x="severity",
                        y="feature",
                        orientation="h",
                        color="severity",
                        color_continuous_scale=[
                            "#2ecc71", "#f39c12", "#e74c3c"],
                        title="Feature Contribution to Prediction",
                        labels={"severity": "Severity Score",
                                "feature": "Metric"},
                        height=250,
                    )
                    bar_fig.update_layout(
                        margin=dict(l=10, r=10, t=40, b=20),
                        showlegend=False,
                        coloraxis_showscale=False,
                    )
                    st.plotly_chart(bar_fig, use_container_width=True)
