"""
Database setup for the NOC Copilot project.
Uses SQLite for simplicity since the whole system runs offline on one machine.
"""

import sqlite3
import os

DB_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
DB_PATH = os.path.join(DB_DIR, "noc.db")


def get_connection():
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def initialize_database():
    conn = get_connection()
    cursor = conn.cursor()

    # Raw time-series telemetry coming from simulated devices/links
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            link_id TEXT NOT NULL,
            latency_ms REAL NOT NULL,
            jitter_ms REAL NOT NULL,
            packet_loss_pct REAL NOT NULL,
            throughput_mbps REAL NOT NULL,
            cpu_util_pct REAL NOT NULL,
            memory_util_pct REAL NOT NULL,
            fault_injected TEXT
        )
    """)

    # Predictions made by the predictive engine (built in Step 2)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            link_id TEXT NOT NULL,
            failure_probability REAL NOT NULL,
            contributing_factors TEXT,
            status TEXT DEFAULT 'open'
        )
    """)

    # Incidents derived from predictions/anomalies
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            link_id TEXT NOT NULL,
            prediction_id INTEGER,
            root_cause TEXT,
            severity TEXT,
            status TEXT DEFAULT 'open',
            FOREIGN KEY (prediction_id) REFERENCES predictions(id)
        )
    """)

    # Recommended fixes tied to incidents
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS fixes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            explanation TEXT,
            steps TEXT,
            risk_level TEXT,
            rollback_plan TEXT,
            status TEXT DEFAULT 'pending_approval',
            FOREIGN KEY (incident_id) REFERENCES incidents(id)
        )
    """)

    # Human approval decisions
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fix_id INTEGER NOT NULL,
            decided_at TEXT NOT NULL,
            decision TEXT NOT NULL,
            decided_by TEXT,
            comment TEXT,
            FOREIGN KEY (fix_id) REFERENCES fixes(id)
        )
    """)

    # Immutable audit trail for compliance
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            event_type TEXT NOT NULL,
            reference_id INTEGER,
            details TEXT
        )
    """)

    conn.commit()
    conn.close()
    print(f"Database initialized at {DB_PATH}")


if __name__ == "__main__":
    initialize_database()
