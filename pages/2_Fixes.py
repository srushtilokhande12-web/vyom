"""
Fixes page — human-in-the-loop remediation centre.

Each pending fix has a single "Fix This" button. Clicking it opens a
live execution panel that shows the root cause in plain English, walks
through every remediation step one by one with real-time status updates,
and shows the final outcome. Nothing runs until the operator clicks the
button and confirms — that confirmation is the human-in-the-loop gate.
"""

import audit_manager
from db import get_connection
from execution_engine import (
    run_precheck,
    simulate_step_execution,
    run_post_verification,
    get_current_metric_snapshot,
)
from rollback_engine import manual_rollback
from approval_manager import record_decision
from data_access import get_pending_fixes, get_fix_counts, get_incident_history
import sys
import os
import json
import time

import streamlit as st
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


st.set_page_config(page_title="Fixes — NOC Copilot",
                   layout="wide", page_icon="🔧")
st.title("🔧 Remediation Centre")
st.caption(
    "Every fix requires your explicit approval before anything runs. "
    "The system will walk you through each step and roll back automatically if something goes wrong."
)


# ── small helpers ──────────────────────────────────────────────────────────────

def risk_icon(risk: str) -> str:
    return {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🟢"}.get(risk, "⚪")


def status_icon(status: str) -> str:
    return {
        "pending": "⏳", "running": "⚙️", "done": "✅",
        "failed": "❌", "skipped": "⏭️", "rolled_back": "↩️",
    }.get(status, "⚪")


def execute_fix_live(fix_id: int, link_id: str, steps: list, output_area):
    """
    Runs a fix step by step inside the Streamlit output_area,
    updating the UI after every step so the operator can watch
    progress in real time instead of waiting for a spinner to finish.

    Returns the final outcome string.
    """
    conn = get_connection()

    conn.execute(
        "UPDATE fixes SET status = 'executing' WHERE id = ?", (fix_id,))
    audit_manager.write("FIX_EXECUTION_STARTED", fix_id,
                        {"link_id": link_id, "steps_count": len(steps)}, conn=conn)
    conn.commit()

    step_results = []
    execution_halted = False
    halt_reason = ""

    snapshot_before = get_current_metric_snapshot(conn, link_id)

    for i, step in enumerate(steps):
        step_num = step.get("step_number", i + 1)
        title = step.get("title", "Untitled step")
        action = step.get("action", "")
        commands = step.get("command_examples", [])
        expected = step.get("expected_outcome", "")

        with output_area.container():
            st.markdown(f"**⚙️ Step {step_num}: {title}**")
            st.markdown(f"*{action}*")

            if commands and any(c.strip() for c in commands):
                for cmd in commands:
                    if cmd.strip():
                        st.code(cmd.strip(), language="bash")

        # run the pre-check
        precheck = run_precheck(link_id, step, conn)

        if not precheck["reachable"]:
            with output_area.container():
                st.error(
                    f"❌ Step {step_num} pre-check failed — "
                    "device is not reachable. Halting execution."
                )
            execution_halted = True
            halt_reason = "device_unreachable"
            break

        # simulate / execute the step
        result = simulate_step_execution(step, link_id)
        step_results.append(
            {"step": step_num, "result": result, "precheck": precheck})

        if result["succeeded"]:
            with output_area.container():
                st.success(
                    f"✅ Step {step_num} completed — {expected or 'step succeeded'}")
        else:
            with output_area.container():
                st.error(
                    f"❌ Step {step_num} failed: {result.get('failure_reason', 'unknown error')}"
                )
            execution_halted = True
            halt_reason = "step_failed"
            break

        # small pause so the operator can follow along visually
        time.sleep(0.4)

    if execution_halted:
        with output_area.container():
            st.warning(
                f"⚠️ Execution halted ({halt_reason}). "
                "Triggering automatic rollback now..."
            )

        from rollback_engine import trigger_rollback
        rollback_outcome = trigger_rollback(fix_id, conn, reason=halt_reason)

        conn.execute(
            "UPDATE fixes SET status = 'rolled_back' WHERE id = ?", (fix_id,))
        conn.execute(
            "UPDATE incidents SET status = 'rollback_triggered' WHERE id = ?",
            (
                conn.execute(
                    "SELECT incident_id FROM fixes WHERE id = ?", (fix_id,)
                ).fetchone()[0],
            ),
        )
        audit_manager.write("FIX_ROLLED_BACK", fix_id, {
            "link_id": link_id,
            "reason": halt_reason,
            "rollback_succeeded": rollback_outcome.get("overall_success"),
            "step_results": step_results,
        }, conn=conn)
        conn.commit()
        conn.close()

        if rollback_outcome.get("overall_success"):
            with output_area.container():
                st.info(
                    "↩️ Rollback completed successfully. Network restored to previous state.")
        else:
            with output_area.container():
                st.error(
                    "↩️ Rollback only partially completed. "
                    "Some steps may need manual attention — check the audit log."
                )

        return "rolled_back"

    # all steps passed — run post-verification
    with output_area.container():
        st.markdown("**🔍 Running post-fix verification...**")
        time.sleep(0.5)

    verification = run_post_verification(link_id, snapshot_before, conn)

    if verification["verified"]:
        conn.execute(
            "UPDATE fixes SET status = 'completed' WHERE id = ?", (fix_id,))
        incident_id = conn.execute(
            "SELECT incident_id FROM fixes WHERE id = ?", (fix_id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE incidents SET status = 'resolved' WHERE id = ?", (incident_id,))
        audit_manager.write("FIX_COMPLETED", fix_id, {
            "link_id": link_id,
            "verification": verification,
            "step_results": step_results,
        }, conn=conn)
        conn.commit()
        conn.close()

        with output_area.container():
            lat_delta = verification.get("latency_delta", 0)
            loss_delta = verification.get("loss_delta", 0)
            st.success(
                f"✅ Fix verified and complete. "
                f"Latency change: {lat_delta:+.1f} ms | "
                f"Packet loss change: {loss_delta:+.2f}%"
            )
        return "completed"

    else:
        with output_area.container():
            st.warning(
                "⚠️ Post-fix metrics did not improve as expected. "
                "Triggering automatic rollback as a precaution..."
            )

        from rollback_engine import trigger_rollback
        rollback_outcome = trigger_rollback(
            fix_id, conn, reason="verification_failed")

        conn.execute(
            "UPDATE fixes SET status = 'rolled_back' WHERE id = ?", (fix_id,))
        incident_id = conn.execute(
            "SELECT incident_id FROM fixes WHERE id = ?", (fix_id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE incidents SET status = 'rollback_triggered' WHERE id = ?", (
                incident_id,)
        )
        audit_manager.write("FIX_ROLLED_BACK", fix_id, {
            "link_id": link_id,
            "reason": "verification_failed",
            "verification": verification,
            "rollback_succeeded": rollback_outcome.get("overall_success"),
        }, conn=conn)
        conn.commit()
        conn.close()

        with output_area.container():
            st.info(
                "↩️ Rollback complete. Incident remains open for further investigation.")

        return "rolled_back"


# ── summary bar ───────────────────────────────────────────────────────────────
counts = get_fix_counts()

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("⏳ Pending",     counts["pending"])
c2.metric("✅ Approved",    counts["approved"])
c3.metric("🎉 Completed",   counts["completed"])
c4.metric("↩️ Rolled Back", counts["rolled_back"])
c5.metric("❌ Rejected",    counts["rejected"])

st.divider()


# ── pending fixes — each one has its own Fix This button ──────────────────────
st.subheader("Pending Fixes")

pending = get_pending_fixes()

if pending.empty:
    st.success("✅ Nothing is waiting for your attention right now.")
    st.info(
        "To generate new fixes, run in your terminal:\n\n"
        "```bash\n"
        "cd src\n"
        "python telemetry_generator.py --interval 1 "
        "--fault-link BRANCH-DEL-01 --fault-type latency_creep --duration 2\n"
        "python predictive_engine.py --min-prob 0.3\n"
        "python recommendation_engine.py --min-prob 0.3\n"
        "```"
    )
else:
    for _, fix in pending.iterrows():
        fix_id = int(fix["fix_id"])
        risk = fix.get("risk_level", "medium")
        link = fix.get("link_id", "unknown")
        cause = fix.get("root_cause", "unknown")
        severity = fix.get("severity", "medium")
        explanation = fix.get("explanation", "No explanation available.")
        steps = fix.get("steps", [])
        rollback_plan = fix.get("rollback_plan", "")

        # auto-expand critical and high risk fixes so operators don't miss them
        auto_open = risk in ("critical", "high")

        with st.expander(
            f"{risk_icon(risk)}  Fix #{fix_id} — **{link}** — "
            f"`{cause}` — Risk: **{risk.upper()}**",
            expanded=auto_open,
        ):

            # ── plain-english root cause ───────────────────────────────────
            st.markdown("### 🧠 What is going on")
            st.info(explanation, icon="💡")

            col_l, col_r = st.columns(2)
            col_l.markdown(f"**Affected link:** `{link}`")
            col_l.markdown(f"**Diagnosed cause:** `{cause}`")
            col_r.markdown(f"**Severity:** `{severity.upper()}`")
            col_r.markdown(
                f"**Risk of fix:** {risk_icon(risk)} `{risk.upper()}`")

            st.divider()

            # ── step-by-step plan preview ──────────────────────────────────
            st.markdown("### 🪜 How this will be fixed — step by step")

            if not steps:
                st.warning(
                    "No detailed steps were generated. Reject this fix and re-run the recommendation engine.")
            else:
                for step in steps:
                    step_num = step.get("step_number", "?")
                    title = step.get("title", "Untitled")
                    action = step.get("action", "")
                    commands = [c for c in step.get(
                        "command_examples", []) if c.strip()]
                    expected = step.get("expected_outcome", "")
                    rollback = step.get("rollback", "")

                    with st.container(border=True):
                        st.markdown(f"**Step {step_num}: {title}**")
                        st.markdown(f"📌 {action}")

                        if commands:
                            st.markdown("💻 **Commands that will run:**")
                            for cmd in commands:
                                st.code(cmd, language="bash")

                        if expected:
                            st.markdown(f"✅ **Expected result:** *{expected}*")

                        if rollback:
                            with st.expander("↩️ Rollback if this step goes wrong"):
                                st.markdown(rollback)

            if rollback_plan:
                with st.expander("📋 Overall rollback plan (runs if any step fails)"):
                    st.markdown(rollback_plan)

            st.divider()

            # ── operator identity + confirmation ───────────────────────────
            st.markdown("### 👤 Your Decision")
            st.caption(
                "Your name and any comments are recorded permanently in the audit log alongside "
                "this decision. Once you click **Fix This**, execution begins immediately."
            )

            name_col, comment_col = st.columns([1, 2])
            with name_col:
                operator_name = st.text_input(
                    "Your name or operator ID",
                    value="operator",
                    key=f"op_name_{fix_id}",
                )
            with comment_col:
                operator_comment = st.text_area(
                    "Comment (required if rejecting)",
                    placeholder="e.g. reviewed logs, confirm this is correct diagnosis",
                    key=f"op_comment_{fix_id}",
                    height=68,
                )

            fix_col, reject_col, spacer = st.columns([1, 1, 3])

            # ── FIX THIS button ────────────────────────────────────────────
            with fix_col:
                fix_clicked = st.button(
                    "🔧 Fix This",
                    key=f"fix_btn_{fix_id}",
                    type="primary",
                    use_container_width=True,
                    help="Approves and immediately executes this fix step by step",
                )

            with reject_col:
                reject_clicked = st.button(
                    "❌ Reject",
                    key=f"reject_btn_{fix_id}",
                    use_container_width=True,
                    help="Reject this fix. A comment is required.",
                )

            # ── rejection path ─────────────────────────────────────────────
            if reject_clicked:
                if not operator_comment.strip():
                    st.warning(
                        "Please enter a reason in the comment box before rejecting.")
                else:
                    try:
                        record_decision(
                            fix_id=fix_id,
                            decision="reject",
                            decided_by=operator_name or "operator",
                            comment=operator_comment,
                        )
                        st.info(
                            f"Fix #{fix_id} rejected by {operator_name} and recorded in audit log.")
                        time.sleep(1)
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not record rejection: {exc}")

            # ── fix execution path ─────────────────────────────────────────
            if fix_clicked:
                if not steps:
                    st.error(
                        "Cannot execute — no steps are defined for this fix.")
                else:
                    # record the approval first so the audit trail is clean
                    try:
                        record_decision(
                            fix_id=fix_id,
                            decision="approve",
                            decided_by=operator_name or "operator",
                            comment=operator_comment or "approved via Fix This button",
                        )
                    except Exception as exc:
                        st.error(f"Could not record approval decision: {exc}")
                        st.stop()

                    st.markdown("---")
                    st.markdown(
                        f"### ⚙️ Live Execution — Fix #{fix_id} on `{link}`")
                    st.caption(
                        "Watch each step run below. If a step fails the system "
                        "rolls back automatically and tells you exactly what happened."
                    )

                    # this container is updated live as each step runs
                    live_output = st.empty()

                    with st.spinner("Executing fix — do not close this tab..."):
                        outcome = execute_fix_live(
                            fix_id=fix_id,
                            link_id=link,
                            steps=steps,
                            output_area=live_output,
                        )

                    st.divider()

                    if outcome == "completed":
                        st.success(
                            f"🎉 Fix #{fix_id} on **{link}** completed and verified successfully. "
                            "The incident has been marked resolved. "
                            "You can review the full execution record on the History page."
                        )
                    elif outcome == "rolled_back":
                        st.warning(
                            f"↩️ Fix #{fix_id} was rolled back. The network has been restored "
                            "to its previous state. The incident remains open — consider "
                            "re-running the recommendation engine for a revised plan."
                        )
                    else:
                        st.error(
                            f"Fix #{fix_id} ended in an unexpected state: `{outcome}`. "
                            "Check the audit log on the History page for details."
                        )

                    time.sleep(1.5)
                    st.rerun()

st.divider()


# ── completed fixes available for manual rollback ─────────────────────────────
st.subheader("↩️ Manual Rollback — Recently Completed Fixes")
st.caption(
    "If a completed fix caused unexpected side effects, you can roll it back manually here. "
    "This is recorded in the audit log with your name and reason."
)

history_df = get_incident_history(days_back=7)
completed_fixes = history_df[
    history_df["fix_status"] == "completed"
].drop_duplicates(subset="fix_id")

if completed_fixes.empty:
    st.info("No recently completed fixes are available for rollback.")
else:
    for _, row in completed_fixes.iterrows():
        fix_id = row.get("fix_id")
        if pd.isna(fix_id):
            continue
        fix_id = int(fix_id)

        with st.expander(
            f"Fix #{fix_id} — {row['link_id']} — `{row['root_cause']}` — "
            f"completed at {str(row.get('decided_at', row.get('created_at', '')))[:19]}"
        ):
            st.markdown(
                f"**What was done:** {row.get('explanation', 'No explanation stored.')}")

            rb_name = st.text_input(
                "Your name / ID",      value="operator", key=f"rb_name_{fix_id}")
            rb_reason = st.text_area(
                "Reason for rollback",  key=f"rb_reason_{fix_id}", height=60)

            if st.button(f"↩️ Roll back Fix #{fix_id}", key=f"rollback_{fix_id}"):
                if not rb_reason.strip():
                    st.warning("Please provide a reason before rolling back.")
                else:
                    with st.spinner(f"Rolling back Fix #{fix_id}..."):
                        try:
                            outcome = manual_rollback(
                                fix_id=fix_id,
                                requested_by=rb_name or "operator",
                                comment=rb_reason,
                            )
                            if outcome["overall_success"]:
                                st.success(
                                    f"↩️ Fix #{fix_id} rolled back successfully.")
                            else:
                                st.warning(
                                    f"↩️ Fix #{fix_id} partially rolled back. "
                                    "Some steps may need manual attention — check the History page."
                                )
                            time.sleep(1)
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Rollback failed: {exc}")
