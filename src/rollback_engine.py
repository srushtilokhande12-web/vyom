"""
Rollback engine.

Triggered either automatically by the execution engine when a step fails
or post-verification fails, or manually by an operator through the
Streamlit UI in Step 5.

Every rollback is logged to the audit trail with a reason so there is
always a clear record of why something was undone.
"""

import json
import time
import random
from datetime import datetime

from db import get_connection
import audit_manager


def get_rollback_steps(fix_id: int, conn) -> list:
    """
    Extracts rollback procedures from the stored fix steps.
    Each step in the fix record has its own rollback field.
    """
    row = conn.execute(
        "SELECT steps, rollback_plan FROM fixes WHERE id = ?", (fix_id,)
    ).fetchone()

    if row is None:
        return []

    steps_raw, rollback_plan = row

    try:
        steps = json.loads(steps_raw) if steps_raw else []
    except json.JSONDecodeError:
        steps = []

    rollback_steps = []

    # build rollback steps from each forward step's rollback field, in reverse order
    for step in reversed(steps):
        rollback_text = step.get("rollback", "")
        if rollback_text and rollback_text.strip():
            rollback_steps.append({
                "original_step": step.get("step_number"),
                "rollback_action": rollback_text,
                "commands": step.get("command_examples", []),
            })

    # if individual steps had no rollback text, fall back to the plan-level rollback
    if not rollback_steps and rollback_plan:
        rollback_steps.append({
            "original_step": "all",
            "rollback_action": rollback_plan,
            "commands": [],
        })

    return rollback_steps


def simulate_rollback_step(rollback_step: dict) -> dict:
    """
    Simulates executing a single rollback action.
    On real hardware this would SSH in and run the undo command sequence.
    """
    time.sleep(random.uniform(0.3, 0.8))
    # rollbacks have a high but not guaranteed success rate
    success = random.random() > 0.08

    return {
        "original_step": rollback_step["original_step"],
        "action": rollback_step["rollback_action"],
        "succeeded": success,
        "executed_at": datetime.utcnow().isoformat(),
        "failure_reason": None if success else "Simulated rollback command timeout",
    }


def trigger_rollback(fix_id: int, conn=None, reason: str = "manual") -> dict:
    """
    Executes the rollback for a given fix.
    Can be called with an existing connection (from execution_engine) or
    standalone (from the Streamlit UI for a manual operator rollback).
    """
    close_after = conn is None
    if conn is None:
        conn = get_connection()

    rollback_steps = get_rollback_steps(fix_id, conn)

    if not rollback_steps:
        outcome = {
            "fix_id": fix_id,
            "reason": reason,
            "steps_executed": [],
            "overall_success": False,
            "note": "No rollback steps defined for this fix",
        }
        audit_manager.write("ROLLBACK_NO_STEPS", fix_id, outcome, conn=conn)
        if close_after:
            conn.commit()
            conn.close()
        return outcome

    print(
        f"    Executing rollback for Fix #{fix_id} ({len(rollback_steps)} rollback steps)...")

    step_results = []
    all_succeeded = True

    for rb_step in rollback_steps:
        print(f"      Rolling back step {rb_step['original_step']}: "
              f"{rb_step['rollback_action'][:60]}...")
        result = simulate_rollback_step(rb_step)
        step_results.append(result)

        if not result["succeeded"]:
            all_succeeded = False
            print(f"      Rollback step failed: {result['failure_reason']}")

    outcome = {
        "fix_id": fix_id,
        "reason": reason,
        "steps_executed": step_results,
        "overall_success": all_succeeded,
        "rolled_back_at": datetime.utcnow().isoformat(),
    }

    audit_manager.write(
        "ROLLBACK_EXECUTED" if all_succeeded else "ROLLBACK_PARTIAL",
        fix_id,
        outcome,
        conn=conn
    )

    if close_after:
        conn.commit()
        conn.close()

    status = "fully rolled back" if all_succeeded else "partially rolled back"
    print(f"    Fix #{fix_id} {status}.")

    return outcome


def manual_rollback(fix_id: int, requested_by: str = "operator", comment: str = "") -> dict:
    """
    Entry point for a manual operator-requested rollback from the UI.
    Unlike the automatic rollback path, this also records who requested it.
    """
    conn = get_connection()

    fix = conn.execute(
        "SELECT status, incident_id FROM fixes WHERE id = ?", (fix_id,)
    ).fetchone()

    if fix is None:
        conn.close()
        raise ValueError(f"Fix #{fix_id} does not exist")

    current_status, incident_id = fix

    if current_status not in ("completed", "executing", "approved"):
        conn.close()
        raise ValueError(
            f"Fix #{fix_id} is in status '{current_status}' — "
            f"only completed, executing, or approved fixes can be manually rolled back"
        )

    audit_manager.write("MANUAL_ROLLBACK_REQUESTED", fix_id, {
        "requested_by": requested_by,
        "comment": comment,
        "previous_status": current_status,
    }, conn=conn)

    outcome = trigger_rollback(
        fix_id, conn=conn, reason=f"manual_by_{requested_by}")

    conn.execute(
        "UPDATE fixes SET status = 'rolled_back' WHERE id = ?", (fix_id,))
    if incident_id:
        conn.execute(
            "UPDATE incidents SET status = 'rollback_triggered' WHERE id = ?",
            (incident_id,)
        )

    conn.commit()
    conn.close()

    return outcome


if __name__ == "__main__":
    # smoke test: try to roll back the most recently completed or approved fix
    conn = get_connection()
    row = conn.execute("""
        SELECT id FROM fixes
        WHERE status IN ('completed', 'approved')
        ORDER BY id DESC LIMIT 1
    """).fetchone()
    conn.close()

    if row:
        print(f"Attempting manual rollback of Fix #{row[0]}...")
        result = manual_rollback(
            row[0], requested_by="test_operator", comment="smoke test")
        print(f"Rollback outcome: {result['overall_success']}")
    else:
        print("No completed or approved fixes found. Run the full pipeline first.")
