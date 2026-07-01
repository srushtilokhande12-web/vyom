"""
Simulates telemetry for a small set of MPLS/SD-WAN links.
Runs continuously, inserting one row of metrics per link every few seconds.
Faults can be injected for a given link to test the predictive engine later.
"""

import time
import random
import argparse
from datetime import datetime

from db import get_connection, initialize_database

LINKS = ["BRANCH-DEL-01", "BRANCH-MUM-02",
         "BRANCH-BLR-03", "DC-PRIMARY-MPLS", "DC-BACKUP-MPLS"]

# baseline "healthy" ranges per link, kept in memory so values drift naturally
# instead of being random every tick
baseline_state = {
    link: {
        "latency_ms": random.uniform(15, 40),
        "jitter_ms": random.uniform(1, 5),
        "packet_loss_pct": random.uniform(0, 0.3),
        "throughput_mbps": random.uniform(60, 150),
        "cpu_util_pct": random.uniform(20, 45),
        "memory_util_pct": random.uniform(30, 55),
    }
    for link in LINKS
}

# active fault state per link, set via CLI flag or modified at runtime
active_faults = {link: None for link in LINKS}


def drift(value, lower, upper, step=1.5):
    """Small random walk so metrics look organic instead of jumping randomly."""
    value += random.uniform(-step, step)
    return max(lower, min(upper, value))


def apply_fault(link_id, fault_type, state):
    """Modifies a link's metrics to simulate a developing or active fault."""
    if fault_type == "latency_creep":
        state["latency_ms"] = min(
            state["latency_ms"] + random.uniform(2, 6), 400)
        state["jitter_ms"] = min(
            state["jitter_ms"] + random.uniform(0.5, 1.5), 60)
    elif fault_type == "packet_loss_burst":
        state["packet_loss_pct"] = min(
            state["packet_loss_pct"] + random.uniform(2, 8), 80)
        state["throughput_mbps"] = max(
            state["throughput_mbps"] - random.uniform(5, 15), 1)
    elif fault_type == "link_flap":
        # alternate between near-dead and near-normal to mimic flapping
        if random.random() < 0.5:
            state["packet_loss_pct"] = random.uniform(40, 90)
            state["latency_ms"] = random.uniform(200, 500)
        else:
            state["packet_loss_pct"] = random.uniform(0, 1)
            state["latency_ms"] = random.uniform(15, 40)
    elif fault_type == "cpu_overload":
        state["cpu_util_pct"] = min(
            state["cpu_util_pct"] + random.uniform(3, 8), 99)
        state["latency_ms"] = min(
            state["latency_ms"] + random.uniform(1, 3), 300)
    return state


def generate_tick(link_id):
    state = baseline_state[link_id]
    fault = active_faults[link_id]

    if fault:
        state = apply_fault(link_id, fault, state)
    else:
        state["latency_ms"] = drift(state["latency_ms"], 10, 60)
        state["jitter_ms"] = drift(state["jitter_ms"], 0.5, 8, step=0.3)
        state["packet_loss_pct"] = drift(
            state["packet_loss_pct"], 0, 1, step=0.1)
        state["throughput_mbps"] = drift(
            state["throughput_mbps"], 40, 180, step=3)
        state["cpu_util_pct"] = drift(state["cpu_util_pct"], 15, 60)
        state["memory_util_pct"] = drift(state["memory_util_pct"], 25, 65)

    baseline_state[link_id] = state

    return {
        "timestamp": datetime.utcnow().isoformat(),
        "link_id": link_id,
        "latency_ms": round(state["latency_ms"], 2),
        "jitter_ms": round(state["jitter_ms"], 2),
        "packet_loss_pct": round(state["packet_loss_pct"], 2),
        "throughput_mbps": round(state["throughput_mbps"], 2),
        "cpu_util_pct": round(state["cpu_util_pct"], 2),
        "memory_util_pct": round(state["memory_util_pct"], 2),
        "fault_injected": fault,
    }


def insert_metric(conn, row):
    conn.execute("""
        INSERT INTO metrics (
            timestamp, link_id, latency_ms, jitter_ms, packet_loss_pct,
            throughput_mbps, cpu_util_pct, memory_util_pct, fault_injected
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        row["timestamp"], row["link_id"], row["latency_ms"], row["jitter_ms"],
        row["packet_loss_pct"], row["throughput_mbps"], row["cpu_util_pct"],
        row["memory_util_pct"], row["fault_injected"]
    ))


def run(interval_seconds, fault_link, fault_type, duration_minutes):
    initialize_database()
    conn = get_connection()

    if fault_link and fault_type:
        active_faults[fault_link] = fault_type
        print(f"Injecting '{fault_type}' fault on {fault_link}")

    start_time = time.time()
    ticks = 0

    try:
        while True:
            for link in LINKS:
                row = generate_tick(link)
                insert_metric(conn, row)
            conn.commit()
            ticks += 1

            elapsed_min = (time.time() - start_time) / 60
            if duration_minutes and elapsed_min >= duration_minutes:
                print(
                    f"Reached duration limit of {duration_minutes} min, stopping.")
                break

            print(
                f"Tick {ticks} inserted at {datetime.utcnow().strftime('%H:%M:%S')}")
            time.sleep(interval_seconds)

    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Generate simulated MPLS/SD-WAN telemetry")
    parser.add_argument("--interval", type=int, default=5,
                        help="Seconds between ticks")
    parser.add_argument("--fault-link", type=str, default=None,
                        help="Link ID to inject a fault on")
    parser.add_argument("--fault-type", type=str, default=None,
                        choices=["latency_creep", "packet_loss_burst", "link_flap", "cpu_overload"])
    parser.add_argument("--duration", type=int, default=0,
                        help="Minutes to run, 0 = run forever")
    args = parser.parse_args()

    run(args.interval, args.fault_link, args.fault_type, args.duration)
