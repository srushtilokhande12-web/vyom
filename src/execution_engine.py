"""
Execution engine — runs approved fixes step by step.

Since this project runs without real network hardware, execution is
simulated. Each step logs what it would do, runs a simulated pre-check,
a brief pause to represent the action taking time, and then a
post-check against the live metrics table to see if things improved.

To connect to real devices later you would replace the simulated
action functions with actual Netmiko/NAPALM/NETCONF calls — the
surrounding state machine, audit trail, and rollback trigger stay
exactly the same.
"""

import json
import time
import random
from datetime import datetime

import pandas as pd

from db import get_connection
import audit_manager
from rollback_engine import trigger_rollback


def fetch_approved_fixes(conn) -> pd.DataFrame:
    return pd.read_sql_query("""
        SELECT f.*, i.link_id, i.root_cause, i.severity
        FROM fixes f
        JOIN incidents i ON i.id = f.incident_id
        WHERE f.status = 'approved'
        ORDER BY f.created_at ASC
    """, conn)


def get_current_metric_snapshot(conn, link_id: str) -> dict:
    row = conn.execute("""
        SELECT latency_ms, jitter_ms, packet_loss_pct,
               throughput_mbps, cpu_util_pct, memory_util_pct
        FROM metrics
        WHERE link_id = ?
        ORDER BY id DESC
        LIMIT 1
    """, (link_id,)).fetchone()

    if row is None:
        return {}

    return {
        "latency_ms": row[0],
        "jitter_ms": row[1],
        "packet_loss_pct": row[2],
        "throughput_mbps": row[3],
        "cpu_util_pct": row[4],
        "memory_util_pct": row[5],
    }


def run_precheck(link_id: str, step: dict, conn) -> dict:
    """
    Simulates a pre-check before executing a step.
    On real hardware this would verify the device is reachable,
    confirm current config state, and check for active maintenance windows.
    """
    snapshot = get_current_metric_snapshot(conn, link_id)
    reachable = random.random() > 0.05  # 5% chance of simulated unreachability

    return {
        "reachable": reachable,
        "metric_snapshot_before": snapshot,
        "checked_at": datetime.utcnow().isoformat(),
    }


def simulate_step_execution(step: dict, link_id: str) -> dict:
    """
    Simulates running a remediation step against a device.
    Returns a result dict indicating success/failure and what happened.
    """
    action = step.get("action", "unknown action")
    commands = step.get("command_examples", [])

    # simulate realistic execution time per step
    time.sleep(random.uniform(0.5, 1.5))

    # 85% success rate for simulation — leaves room to test rollback paths
    success = random.random() > 0.15

    return {
        "step_number": step.get("step_number", 0),
        "title": step.get("title", ""),
        "action_taken": action,
        "commands_issued": commands,
        "succeeded": success,
        "simulated": True,
        "executed_at": datetime.utcnow().isoformat(),
        "failure_reason": None if success else "Simulated device timeout during step execution",
    }


def run_post_verification(link_id: str, snapshot_before: dict, conn) -> dict:
    """
    Checks whether key metrics improved after the fix was applied.
    On real hardware this would re-poll the device and compare.
    """
    snapshot_after = get_current_metric_snapshot(conn, link_id)

    if not snapshot_before or not snapshot_after:
        return {"verified": False, "reason": "Missing metric snapshots for comparison"}

    latency_improved = snapshot_after.get(
        "latency_ms", 999) < snapshot_before.get("latency_ms", 0) + 10
    loss_improved = snapshot_after.get(
        "packet_loss_pct", 99) < snapshot_before.get("packet_loss_pct", 0) + 2

    # we call it verified if at least the two most critical metrics didn't worsen
    verified = latency_improved and loss_improved

    return {
        "verified": verified,
        "snapshot_before": snapshot_before,
        "snapshot_after": snapshot_after,
        "latency_delta": round(
            snapshot_after.get("latency_ms", 0) -
            snapshot_before.get("latency_ms", 0), 2
        ),
        "loss_delta": round(
            snapshot_after.get("packet_loss_pct", 0) -
            snapshot_before.get("packet_loss_pct", 0), 2
        ),
    }


def execute_fix(fix_row: pd.Series, conn) -> dict:
    fix_id = int(fix_row["id"])
    link_id = fix_row["link_id"]

    try:
        steps = json.loads(fix_row["steps"]) if isinstance(
            fix_row["steps"], str) else fix_row["steps"]
    except (json.JSONDecodeError, TypeError):
        steps = []

    if not steps:
        print(f"  Fix #{fix_id}: no executable steps found, marking failed.")
        conn.execute(
            "UPDATE fixes SET status = 'failed' WHERE id = ?", (fix_id,))
        audit_manager.write("FIX_FAILED", fix_id, {
            "link_id": link_id, "reason": "No steps found in fix record"
        }, conn=conn)
        return {"fix_id": fix_id, "outcome": "failed"}

    print(
        f"  Starting execution of Fix #{fix_id} on {link_id} ({len(steps)} steps)")
    conn.execute(
        "UPDATE fixes SET status = 'executing' WHERE id = ?", (fix_id,))
    audit_manager.write("FIX_EXECUTION_STARTED", fix_id, {
        "link_id": link_id, "steps_count": len(steps)
    }, conn=conn)
    conn.commit()

    step_results = []
    execution_halted = False

    for step in steps:
        print(
            f"    Step {step.get('step_number', '?')}: {step.get('title', 'untitled')}...")

        precheck = run_precheck(link_id, step, conn)

        if not precheck["reachable"]:
            print(f"    Pre-check failed — device unreachable. Halting execution.")
            execution_halted = True
            step_results.append({
                "step": step.get("step_number"),
                "result": "halted_precheck_failed",
                "precheck": precheck,
            })
            break

        result = simulate_step_execution(step, link_id)
        step_results.append(
            {"step": step.get("step_number"), "result": result, "precheck": precheck})

        if not result["succeeded"]:
            print(
                f"    Step {step.get('step_number')} failed: {result['failure_reason']}")
            execution_halted = True
            break

        print(f"    Step {step.get('step_number')} completed successfully.")

    snapshot_before = (
        step_results[0]["precheck"]["metric_snapshot_before"]
        if step_results else {}
    )

    if execution_halted:
        print(
            f"  Execution halted at step. Triggering rollback for Fix #{fix_id}...")
        rollback_outcome = trigger_rollback(
            fix_id, conn, reason="step_execution_failure")

        conn.execute(
            "UPDATE fixes SET status = 'rolled_back' WHERE id = ?", (fix_id,))
        conn.execute("UPDATE incidents SET status = 'rollback_triggered' WHERE id = ?",
                     (int(fix_row["incident_id"]),))

        audit_manager.write("FIX_ROLLED_BACK", fix_id, {
            "link_id": link_id,
            "reason": "Automatic rollback after step failure",
            "rollback_outcome": rollback_outcome,
            "step_results": step_results,
        }, conn=conn)
        conn.commit()

        return {"fix_id": fix_id, "outcome": "rolled_back", "step_results": step_results}

    verification = run_post_verification(link_id, snapshot_before, conn)
    print(f"  Post-verification: verified={verification['verified']} "
          f"latency_delta={verification.get('latency_delta')}ms")

    if verification["verified"]:
        conn.execute(
            "UPDATE fixes SET status = 'completed' WHERE id = ?", (fix_id,))
        conn.execute("UPDATE incidents SET status = 'resolved' WHERE id = ?",
                     (int(fix_row["incident_id"]),))

        audit_manager.write("FIX_COMPLETED", fix_id, {
            "link_id": link_id,
            "verification": verification,
            "step_results": step_results,
        }, conn=conn)
        print(f"  Fix #{fix_id} completed and verified successfully.\n")

    else:
        print(f"  Verification failed — metrics did not improve. Triggering rollback...")
        rollback_outcome = trigger_rollback(
            fix_id, conn, reason="post_verification_failure")

        conn.execute(
            "UPDATE fixes SET status = 'rolled_back' WHERE id = ?", (fix_id,))
        conn.execute("UPDATE incidents SET status = 'rollback_triggered' WHERE id = ?",
                     (int(fix_row["incident_id"]),))

        audit_manager.write("FIX_ROLLED_BACK", fix_id, {
            "link_id": link_id,
            "reason": "Automatic rollback after post-verification failure",
            "verification": verification,
            "rollback_outcome": rollback_outcome,
        }, conn=conn)

    conn.commit()
    return {
        "fix_id": fix_id,
        "outcome": "completed" if verification["verified"] else "rolled_back",
        "verification": verification,
        "step_results": step_results,
    }


def run_execution_cycle():
    conn = get_connection()
    approved = fetch_approved_fixes(conn)

    if approved.empty:
        print("No approved fixes ready for execution.")
        conn.close()
        return

    print(f"Found {len(approved)} approved fix(es) to execute.\n")

    for _, row in approved.iterrows():
        result = execute_fix(row, conn)
        print(f"  Outcome: {result['outcome']}\n")

    conn.close()


if __name__ == "__main__":
    run_execution_cycle()
