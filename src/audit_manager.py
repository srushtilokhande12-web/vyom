"""
Centralised audit manager.

Every meaningful state change in the system goes through here so the
audit_log table becomes a single, consistent, queryable chain of custody.
Keeping this as its own module means audit writes never get forgotten
because they live in the same call as the state change itself.
"""

import json
import hashlib
from datetime import datetime

from db import get_connection


def _compute_entry_hash(previous_hash: str, timestamp: str, event_type: str, details: str) -> str:
    """
    Simple chaining: each audit entry hashes its own content plus the
    previous entry's hash. Gives tamper-evidence without a full blockchain —
    if anyone edits a past row the chain breaks at that point.
    """
    raw = f"{previous_hash}|{timestamp}|{event_type}|{details}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _get_last_hash(conn) -> str:
    row = conn.execute(
        "SELECT details FROM audit_log ORDER BY id DESC LIMIT 1"
    ).fetchone()

    if row is None:
        return "GENESIS"

    try:
        parsed = json.loads(row[0])
        return parsed.get("entry_hash", "GENESIS")
    except (json.JSONDecodeError, TypeError):
        return "GENESIS"


def write(event_type: str, reference_id: int, details: dict, conn=None):
    """
    Write a single audit entry. If a connection is passed in it will be
    reused (and the caller is responsible for committing). Otherwise a
    fresh connection is opened, written, committed, and closed here.
    """
    close_after = conn is None
    if conn is None:
        conn = get_connection()

    timestamp = datetime.utcnow().isoformat()
    details_str = json.dumps(details, default=str)
    previous_hash = _get_last_hash(conn)
    entry_hash = _compute_entry_hash(
        previous_hash, timestamp, event_type, details_str)

    # embed the chain hash inside the details blob itself
    details["entry_hash"] = entry_hash
    details["previous_hash"] = previous_hash
    final_details = json.dumps(details, default=str)

    conn.execute("""
        INSERT INTO audit_log (timestamp, event_type, reference_id, details)
        VALUES (?, ?, ?, ?)
    """, (timestamp, event_type, reference_id, final_details))

    if close_after:
        conn.commit()
        conn.close()


def verify_chain_integrity() -> dict:
    """
    Walks the entire audit log and checks that each entry's hash is
    consistent with its predecessor. Returns a summary report.
    """
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, timestamp, event_type, details FROM audit_log ORDER BY id ASC"
    ).fetchall()
    conn.close()

    if not rows:
        return {"status": "empty", "entries_checked": 0, "first_broken_at": None}

    previous_hash = "GENESIS"
    broken_at = None

    for row in rows:
        row_id, timestamp, event_type, details_str = row
        try:
            details = json.loads(details_str)
        except json.JSONDecodeError:
            broken_at = row_id
            break

        stored_hash = details.get("entry_hash", "")
        stored_prev = details.get("previous_hash", "")

        if stored_prev != previous_hash:
            broken_at = row_id
            break

        details_without_hash = {k: v for k, v in details.items()
                                if k not in ("entry_hash", "previous_hash")}
        recomputed = _compute_entry_hash(
            previous_hash, timestamp, event_type,
            json.dumps(details_without_hash, default=str)
        )

        if recomputed != stored_hash:
            broken_at = row_id
            break

        previous_hash = stored_hash

    return {
        "status": "intact" if broken_at is None else "compromised",
        "entries_checked": len(rows),
        "first_broken_at": broken_at,
    }


if __name__ == "__main__":
    write("SYSTEM_TEST", 0, {"message": "audit manager smoke test"})
    result = verify_chain_integrity()
    print(f"Chain integrity: {result}")
