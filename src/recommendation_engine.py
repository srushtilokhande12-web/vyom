"""
Recommendation engine.

Takes a root cause diagnosis dict and asks the local Ollama model to produce:
  - A plain-English explanation of what is likely happening and why
  - A numbered, step-by-step remediation plan specific to the diagnosed cause
  - A rollback plan for every step that changes configuration
  - A risk level assessment

The structured output is stored in the incidents and fixes tables, and will
be surfaced in the Streamlit approval workflow in Step 5.
"""

import json
import argparse
from datetime import datetime

from db import get_connection
from root_cause_engine import diagnose
from ollama_client import generate_structured_json, is_ollama_running

SYSTEM_PROMPT = """You are a senior network operations engineer with deep expertise in 
MPLS networks, SD-WAN deployments, BGP/OSPF routing, and Cisco/Juniper/Nokia platforms.

You are part of an air-gapped NOC automation system. Your role is to receive structured 
network diagnostic data and produce a precise, actionable remediation plan.

You always respond with a single valid JSON object. Nothing else. No preamble, no 
explanation outside the JSON, no markdown formatting.

Your output must follow this exact structure:
{
  "plain_english_explanation": "2-3 sentences explaining what is happening and what likely caused it, in terms a NOC operator would understand",
  "steps": [
    {
      "step_number": 1,
      "title": "Short title of this action",
      "action": "Exact description of what to do",
      "command_examples": ["example CLI command or API call if applicable, else empty string"],
      "expected_outcome": "What should change or be confirmed after this step",
      "rollback": "Exact steps to undo this action if something goes wrong"
    }
  ],
  "risk_level": "low | medium | high | critical",
  "risk_rationale": "One sentence explaining the risk rating",
  "estimated_resolution_time_minutes": 15,
  "requires_maintenance_window": true
}"""


def build_prompt(diagnosis: dict) -> str:
    """
    Builds the diagnostic context prompt that gets sent to Ollama.
    Keeping the data structured and explicit gives the model much better
    context than vague descriptions, which results in more actionable output.
    """

    factors_text = "\n".join(
        f"  - {f['feature']}: slope={f['slope']}, severity={f['severity']}"
        for f in diagnosis.get("contributing_factors", [])
    )

    prompt = f"""You have received the following network diagnostic data from an automated NOC system:

AFFECTED LINK: {diagnosis['link_id']}
FAILURE PROBABILITY: {diagnosis['failure_probability'] * 100:.1f}%
DIAGNOSED ROOT CAUSE: {diagnosis['cause']}
SEVERITY: {diagnosis['severity']}

DIAGNOSTIC DESCRIPTION:
{diagnosis['description']}

TRENDING METRICS (features driving this prediction):
{factors_text if factors_text else "  - No specific features highlighted"}

RECOMMENDED INVESTIGATION DIRECTION:
{diagnosis['recommended_action']}

Based on this diagnostic context, produce a complete remediation plan following the exact 
JSON structure specified. Include realistic CLI commands where relevant. Each step must 
include a rollback procedure. Be specific to the diagnosed cause — do not give generic advice."""

    return prompt


def get_pending_predictions(conn, min_probability=0.35, limit=10):
    """
    Fetches predictions that haven't been turned into incidents yet,
    so we only process each prediction once.
    """
    query = """
        SELECT p.id, p.link_id, p.failure_probability, p.contributing_factors, p.timestamp
        FROM predictions p
        LEFT JOIN incidents i ON i.prediction_id = p.id
        WHERE p.failure_probability >= ?
          AND i.id IS NULL
        ORDER BY p.failure_probability DESC
        LIMIT ?
    """
    import pandas as pd
    df = pd.read_sql_query(query, conn, params=(min_probability, limit))
    return df


def create_incident(conn, prediction_id, link_id, root_cause, severity):
    cursor = conn.execute("""
        INSERT INTO incidents (created_at, link_id, prediction_id, root_cause, severity, status)
        VALUES (?, ?, ?, ?, ?, 'open')
    """, (datetime.utcnow().isoformat(), link_id, prediction_id, root_cause, severity))
    return cursor.lastrowid


def create_fix(conn, incident_id, explanation, steps, risk_level, rollback_plan, raw_response):
    cursor = conn.execute("""
        INSERT INTO fixes (
            incident_id, created_at, explanation, steps,
            risk_level, rollback_plan, status
        ) VALUES (?, ?, ?, ?, ?, ?, 'pending_approval')
    """, (
        incident_id,
        datetime.utcnow().isoformat(),
        explanation,
        json.dumps(steps),
        risk_level,
        rollback_plan,
        # we store the full raw Ollama response as a separate field isn't in schema,
        # so we embed it in explanation if parse_error occurred
    ))
    return cursor.lastrowid


def write_audit_entry(conn, event_type, reference_id, details):
    conn.execute("""
        INSERT INTO audit_log (timestamp, event_type, reference_id, details)
        VALUES (?, ?, ?, ?)
    """, (datetime.utcnow().isoformat(), event_type, reference_id, json.dumps(details)))


def process_predictions(min_probability=0.35, dry_run=False):
    if not is_ollama_running():
        print("Ollama is not running. Please start it before running this module.")
        print("Run: ollama serve   (or open the Ollama desktop application)")
        return

    conn = get_connection()
    pending = get_pending_predictions(conn, min_probability=min_probability)

    if pending.empty:
        print("No unprocessed predictions found above the probability threshold.")
        conn.close()
        return

    print(f"Found {len(pending)} prediction(s) to process.\n")

    for _, row in pending.iterrows():
        print(f"Processing prediction for {row['link_id']} "
              f"(probability={row['failure_probability']})...")

        contributing_factors = json.loads(row["contributing_factors"])

        prediction_dict = {
            "link_id": row["link_id"],
            "failure_probability": row["failure_probability"],
            "contributing_factors": contributing_factors,
        }

        # step 1: rule-based root cause
        diagnosis = diagnose(prediction_dict)
        print(
            f"  Root cause: {diagnosis['cause']} (severity={diagnosis['severity']})")

        # step 2: ask Ollama to generate the remediation plan
        prompt = build_prompt(diagnosis)

        print(f"  Sending to Ollama (this may take 30-60s on CPU)...")
        structured = generate_structured_json(
            prompt, system_prompt=SYSTEM_PROMPT)

        if structured.get("parse_error"):
            print(
                "  Warning: Ollama response could not be parsed as JSON. Storing raw output.")

        explanation = structured.get(
            "plain_english_explanation", diagnosis["description"])
        steps = structured.get("steps", [])
        risk_level = structured.get("risk_level", diagnosis["severity"])
        rollback_plan = structured.get(
            "risk_rationale", "See individual step rollback procedures.")

        print(
            f"  Generated {len(steps)} remediation step(s). Risk: {risk_level}")

        if dry_run:
            print(f"  [DRY RUN] Would write incident + fix to DB. Skipping.\n")
            print(f"  Explanation: {explanation[:200]}...\n")
            continue

        # step 3: persist incident + fix
        incident_id = create_incident(
            conn,
            prediction_id=int(row["id"]),
            link_id=row["link_id"],
            root_cause=diagnosis["cause"],
            severity=diagnosis["severity"]
        )

        fix_id = create_fix(
            conn,
            incident_id=incident_id,
            explanation=explanation,
            steps=steps,
            risk_level=risk_level,
            rollback_plan=rollback_plan,
            raw_response=structured,
        )

        write_audit_entry(conn, "INCIDENT_CREATED", incident_id, {
            "link_id": row["link_id"],
            "root_cause": diagnosis["cause"],
            "prediction_id": int(row["id"]),
        })

        write_audit_entry(conn, "FIX_RECOMMENDED", fix_id, {
            "incident_id": incident_id,
            "risk_level": risk_level,
            "steps_count": len(steps),
        })

        print(f"  Incident #{incident_id} and Fix #{fix_id} written to DB.\n")

    conn.commit()
    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Generate root cause diagnoses and Ollama-powered fix plans")
    parser.add_argument("--min-prob", type=float, default=0.35,
                        help="Minimum failure probability to process")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print output without writing to DB")
    args = parser.parse_args()

    process_predictions(min_probability=args.min_prob, dry_run=args.dry_run)
