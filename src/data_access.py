"""
Data access layer for the Streamlit frontend.

All database queries for the UI live here so the page files stay focused
on presentation logic. Pages import functions from here and never touch
raw SQL directly.
"""

from db import get_connection
import json
import sys
import os
from datetime import datetime, timedelta

import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))


# ─── metrics ──────────────────────────────────────────────────────────────────

def get_latest_metrics_per_link() -> pd.DataFrame:
    """One row per link showing the most recent metric reading."""
    conn = get_connection()
    df = pd.read_sql_query("""
        SELECT m.*
        FROM metrics m
        INNER JOIN (
            SELECT link_id, MAX(id) AS max_id
            FROM metrics
            GROUP BY link_id
        ) latest ON m.id = latest.max_id
        ORDER BY m.link_id
    """, conn)
    conn.close()
    return df


def get_metric_history(link_id: str, minutes: int = 30) -> pd.DataFrame:
    """Time-series rows for a single link over the last N minutes."""
    conn = get_connection()
    since = (datetime.utcnow() - timedelta(minutes=minutes)).isoformat()
    df = pd.read_sql_query("""
        SELECT timestamp, latency_ms, jitter_ms, packet_loss_pct,
               throughput_mbps, cpu_util_pct, memory_util_pct, fault_injected
        FROM metrics
        WHERE link_id = ? AND timestamp >= ?
        ORDER BY timestamp ASC
    """, conn, params=(link_id, since))
    conn.close()
    if not df.empty:
        df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def get_all_link_ids() -> list:
    conn = get_connection()
    rows = conn.execute(
        "SELECT DISTINCT link_id FROM metrics ORDER BY link_id").fetchall()
    conn.close()
    return [r[0] for r in rows]


# ─── predictions ──────────────────────────────────────────────────────────────

def get_recent_predictions(limit: int = 20) -> pd.DataFrame:
    conn = get_connection()
    df = pd.read_sql_query("""
        SELECT id, timestamp, link_id, failure_probability,
               contributing_factors, status
        FROM predictions
        ORDER BY id DESC
        LIMIT ?
    """, conn, params=(limit,))
    conn.close()
    if not df.empty:
        df["contributing_factors"] = df["contributing_factors"].apply(
            lambda x: json.loads(x) if x else []
        )
    return df


def get_prediction_summary() -> dict:
    conn = get_connection()
    row = conn.execute("""
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN failure_probability >= 0.7 THEN 1 ELSE 0 END) AS critical,
            SUM(CASE WHEN failure_probability >= 0.4 AND failure_probability < 0.7 THEN 1 ELSE 0 END) AS warning,
            SUM(CASE WHEN failure_probability < 0.4 THEN 1 ELSE 0 END) AS healthy
        FROM (
            SELECT link_id, failure_probability
            FROM predictions
            WHERE id IN (
                SELECT MAX(id) FROM predictions GROUP BY link_id
            )
        )
    """).fetchone()
    conn.close()
    return {"total": row[0], "critical": row[1], "warning": row[2], "healthy": row[3]}


# ─── incidents & fixes ────────────────────────────────────────────────────────

def get_pending_fixes() -> pd.DataFrame:
    conn = get_connection()
    df = pd.read_sql_query("""
        SELECT
            f.id            AS fix_id,
            f.created_at,
            f.explanation,
            f.steps,
            f.risk_level,
            f.rollback_plan,
            f.status        AS fix_status,
            i.id            AS incident_id,
            i.link_id,
            i.root_cause,
            i.severity,
            i.created_at    AS incident_created_at
        FROM fixes f
        JOIN incidents i ON i.id = f.incident_id
        WHERE f.status = 'pending_approval'
        ORDER BY
            CASE f.risk_level
                WHEN 'critical' THEN 1
                WHEN 'high'     THEN 2
                WHEN 'medium'   THEN 3
                ELSE 4
            END,
            f.created_at DESC
    """, conn)
    conn.close()
    if not df.empty:
        df["steps"] = df["steps"].apply(
            lambda x: json.loads(x) if isinstance(x, str) else (x or [])
        )
    return df


def get_fix_counts() -> dict:
    conn = get_connection()
    row = conn.execute("""
        SELECT
            SUM(CASE WHEN status = 'pending_approval' THEN 1 ELSE 0 END) AS pending,
            SUM(CASE WHEN status = 'approved'         THEN 1 ELSE 0 END) AS approved,
            SUM(CASE WHEN status = 'completed'        THEN 1 ELSE 0 END) AS completed,
            SUM(CASE WHEN status = 'rolled_back'      THEN 1 ELSE 0 END) AS rolled_back,
            SUM(CASE WHEN status = 'rejected'         THEN 1 ELSE 0 END) AS rejected
        FROM fixes
    """).fetchone()
    conn.close()
    return {
        "pending": row[0] or 0,
        "approved": row[1] or 0,
        "completed": row[2] or 0,
        "rolled_back": row[3] or 0,
        "rejected": row[4] or 0,
    }


# ─── history ──────────────────────────────────────────────────────────────────

def get_incident_history(
    link_id_filter: str = None,
    status_filter: str = None,
    days_back: int = 7,
) -> pd.DataFrame:
    conn = get_connection()
    since = (datetime.utcnow() - timedelta(days=days_back)).isoformat()

    query = """
        SELECT
            i.id            AS incident_id,
            i.created_at,
            i.link_id,
            i.root_cause,
            i.severity,
            i.status        AS incident_status,
            f.id            AS fix_id,
            f.risk_level,
            f.status        AS fix_status,
            f.explanation,
            f.steps,
            a.decided_by,
            a.decision,
            a.comment       AS approval_comment,
            a.decided_at
        FROM incidents i
        LEFT JOIN fixes f ON f.incident_id = i.id
        LEFT JOIN approvals a ON a.fix_id = f.id
        WHERE i.created_at >= ?
    """
    params = [since]

    if link_id_filter and link_id_filter != "All":
        query += " AND i.link_id = ?"
        params.append(link_id_filter)

    if status_filter and status_filter != "All":
        query += " AND i.status = ?"
        params.append(status_filter)

    query += " ORDER BY i.created_at DESC"

    df = pd.read_sql_query(query, conn, params=params)
    conn.close()

    if not df.empty:
        df["steps"] = df["steps"].apply(
            lambda x: json.loads(x) if isinstance(x, str) and x else []
        )

    return df


def get_audit_log(limit: int = 100, event_type_filter: str = None) -> pd.DataFrame:
    conn = get_connection()
    query = "SELECT id, timestamp, event_type, reference_id, details FROM audit_log"
    params = []

    if event_type_filter and event_type_filter != "All":
        query += " WHERE event_type = ?"
        params.append(event_type_filter)

    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    df = pd.read_sql_query(query, conn, params=params)
    conn.close()
    return df


def get_distinct_audit_event_types() -> list:
    conn = get_connection()
    rows = conn.execute(
        "SELECT DISTINCT event_type FROM audit_log ORDER BY event_type"
    ).fetchall()
    conn.close()
    return ["All"] + [r[0] for r in rows]
