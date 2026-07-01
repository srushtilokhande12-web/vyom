"""
Approval manager — human-in-the-loop gate.

Every fix starts in 'pending_approval' status. Nothing moves to execution
without a recorded human decision passing through this module. Operators
can approve, reject, or modify (which creates a revised fix record and
marks the original superseded, preserving the full decision trail).
"""

import json
from datetime import datetime

import pandas as pd

from db import get_connection
import audit_manager


VALID_DECISIONS = ("approve", "reject", "modify")


def list_pending_fixes(conn=None) -> pd.DataFrame:
    close_after = conn is None
    if conn is None:
        conn = get_connection()

    df = pd.read_sql_query("""
        SELECT
            f.id          AS fix_id,
            f.status,
            f.risk_level,
            f.created_at,
            f.explanation,
            f.steps,
            f.rollback_plan,
            i.id          AS incident_id,
            i.link_id,
            i.root_cause,
            i.severity,
            i.created_at  AS incident_created_at
        FROM fixes f
        JOIN incidents i ON i.id = f.incident_id
        WHERE f.status = 'pending_approval'
        ORDER BY f.created_at DESC
    """, conn)

    if close_after:
        conn.close()

    return df


def get_fix_detail(fix_id: int, conn=None) -> dict:
    close_after = conn is None
    if conn is None:
        conn = get_connection()

    row = conn.execute("""
        SELECT f.*, i.link_id, i.root_cause, i.severity
        FROM fixes f
        JOIN incidents i ON i.id = f.incident_id
        WHERE f.id = ?
    """, (fix_id,)).fetchone()

    if close_after:
        conn.close()

    if row is None:
        return {}

    columns = [
        "id", "incident_id", "created_at", "explanation", "steps",
        "risk_level", "rollback_plan", "status",
        "link_id", "root_cause", "severity"
    ]
    result = dict(zip(columns, row))
    if result.get("steps"):
        try:
            result["steps"] = json.loads(result["steps"])
        except json.JSONDecodeError:
            pass
    return result


def record_decision(
    fix_id: int,
    decision: str,
    decided_by: str = "operator",
    comment: str = "",
    modified_steps: list = None,
) -> dict:
    """
    Records a human approval decision and updates the fix status accordingly.

    If decision is 'modify', a new fix record is created with the modified
    steps and the original is marked 'superseded' — this preserves the full
    decision history rather than silently overwriting the original.
    """
    if decision not in VALID_DECISIONS:
        raise ValueError(
            f"Decision must be one of {VALID_DECISIONS}, got '{decision}'")

    conn = get_connection()

    existing = get_fix_detail(fix_id, conn=conn)
    if not existing:
        conn.close()
        raise ValueError(f"Fix #{fix_id} not found")

    if existing["status"] != "pending_approval":
        conn.close()
        raise ValueError(
            f"Fix #{fix_id} is already in status '{existing['status']}' "
            f"and cannot be acted on again"
        )

    now = datetime.utcnow().isoformat()
    new_fix_id = None

    if decision == "approve":
        conn.execute(
            "UPDATE fixes SET status = 'approved' WHERE id = ?", (fix_id,)
        )

    elif decision == "reject":
        conn.execute(
            "UPDATE fixes SET status = 'rejected' WHERE id = ?", (fix_id,)
        )
        conn.execute(
            "UPDATE incidents SET status = 'rejected' WHERE id = ?",
            (existing["incident_id"],)
        )

    elif decision == "modify":
        if not modified_steps:
            conn.close()
            raise ValueError(
                "Decision 'modify' requires modified_steps to be provided")

        conn.execute(
            "UPDATE fixes SET status = 'superseded' WHERE id = ?", (fix_id,)
        )

        cursor = conn.execute("""
            INSERT INTO fixes (
                incident_id, created_at, explanation, steps,
                risk_level, rollback_plan, status
            ) VALUES (?, ?, ?, ?, ?, ?, 'approved')
        """, (
            existing["incident_id"],
            now,
            existing["explanation"] +
            f"\n\n[Modified by {decided_by}: {comment}]",
            json.dumps(modified_steps),
            existing["risk_level"],
            existing["rollback_plan"],
        ))
        new_fix_id = cursor.lastrowid

    conn.execute("""
        INSERT INTO approvals (fix_id, decided_at, decision, decided_by, comment)
        VALUES (?, ?, ?, ?, ?)
    """, (fix_id, now, decision, decided_by, comment))

    audit_manager.write(
        event_type=f"FIX_{decision.upper()}ED",
        reference_id=fix_id,
        details={
            "decided_by": decided_by,
            "comment": comment,
            "link_id": existing["link_id"],
            "risk_level": existing["risk_level"],
            "new_fix_id_if_modified": new_fix_id,
        },
        conn=conn
    )

    conn.commit()
    conn.close()

    return {
        "original_fix_id": fix_id,
        "decision": decision,
        "new_fix_id": new_fix_id,
        "decided_by": decided_by,
    }


if __name__ == "__main__":
    conn = get_connection()
    pending = list_pending_fixes(conn)
    conn.close()

    if pending.empty:
        print("No pending fixes. Run recommendation_engine.py first.")
    else:
        print(f"Found {len(pending)} pending fix(es):\n")
        for _, row in pending.iterrows():
            print(f"  Fix #{row['fix_id']} | {row['link_id']} | "
                  f"risk={row['risk_level']} | cause={row['root_cause']}")
