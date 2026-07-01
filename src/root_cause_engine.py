"""
Rule-based root cause engine.

Takes the contributing factors from a prediction and maps them to a
probable root cause using a structured decision tree written in plain Python.

Keeping this deterministic and readable is intentional — in regulated
environments, auditors need to be able to read why the system diagnosed
something, not just trust a black-box model's output.
"""

from typing import Optional


# Each rule is a dict with:
#   features_present  : set of contributing_factors feature names that must appear
#   features_absent   : set that must NOT appear (optional)
#   min_probability   : the minimum failure_probability to trigger this rule
#   cause             : short machine-readable cause label
#   description       : human-readable diagnosis sentence
#   severity          : low / medium / high / critical
#   recommended_action: one-line hint for the recommendation engine

RULES = [
    {
        "features_present": {"latency_ms", "jitter_ms"},
        "features_absent": {"packet_loss_pct"},
        "min_probability": 0.35,
        "cause": "MPLS_QOS_DEGRADATION",
        "description": (
            "Latency and jitter are trending upward together without packet loss, "
            "which typically points to QoS misconfiguration or DSCP remarking "
            "on the MPLS provider edge causing traffic to be placed in lower-priority queues."
        ),
        "severity": "medium",
        "recommended_action": "Audit QoS policies and DSCP markings on CE and PE routers",
    },
    {
        "features_present": {"latency_ms", "jitter_ms", "packet_loss_pct"},
        "features_absent": set(),
        "min_probability": 0.50,
        "cause": "PHYSICAL_LINK_DEGRADATION",
        "description": (
            "Simultaneous rise in latency, jitter, and packet loss strongly suggests "
            "physical layer degradation — likely a failing optical transceiver, "
            "a flapping physical interface, or upstream provider circuit instability."
        ),
        "severity": "high",
        "recommended_action": "Check physical interface error counters, optical Tx/Rx power, and carrier alarms",
    },
    {
        "features_present": {"packet_loss_pct"},
        "features_absent": {"latency_ms", "jitter_ms"},
        "min_probability": 0.40,
        "cause": "UPSTREAM_CONGESTION_OR_POLICING",
        "description": (
            "Packet loss rising in isolation without corresponding latency/jitter increase "
            "often indicates traffic policing at the provider edge or upstream congestion "
            "on the MPLS core causing tail-drop before buffers fill."
        ),
        "severity": "medium",
        "recommended_action": "Verify traffic shaping policies and check with provider for core congestion events",
    },
    {
        "features_present": {"cpu_util_pct"},
        "features_absent": {"packet_loss_pct"},
        "min_probability": 0.35,
        "cause": "CONTROL_PLANE_CPU_STRESS",
        "description": (
            "CPU utilization trending high on the device without accompanying data-plane "
            "loss suggests control-plane stress — possibly a BGP or OSPF reconvergence "
            "event, high-rate SNMP polling, or a routing table instability causing "
            "excessive route processing."
        ),
        "severity": "medium",
        "recommended_action": "Check BGP/OSPF neighbor state history, review CPU process breakdown on device",
    },
    {
        "features_present": {"cpu_util_pct", "latency_ms"},
        "features_absent": set(),
        "min_probability": 0.50,
        "cause": "ROUTER_RESOURCE_EXHAUSTION",
        "description": (
            "High CPU alongside rising latency indicates the router's forwarding plane "
            "may be falling back to process switching, or control-plane overload is "
            "spilling over into data-plane forwarding delays."
        ),
        "severity": "high",
        "recommended_action": "Check for CEF switching anomalies, inspect process CPU breakdown, consider offloading SNMP polling",
    },
    {
        "features_present": {"memory_util_pct", "cpu_util_pct"},
        "features_absent": set(),
        "min_probability": 0.45,
        "cause": "MEMORY_PRESSURE_WITH_CPU_SPIKE",
        "description": (
            "Memory and CPU both trending upward together often points to a memory leak "
            "in a running process, or a route table expansion event consuming both "
            "memory and processing cycles for RIB/FIB rebuilds."
        ),
        "severity": "high",
        "recommended_action": "Inspect memory allocation per process, check routing table size growth",
    },
    {
        "features_present": {"throughput_mbps"},
        "features_absent": {"packet_loss_pct", "latency_ms"},
        "min_probability": 0.30,
        "cause": "THROUGHPUT_DEGRADATION_NO_LOSS",
        "description": (
            "Throughput dropping while latency and loss remain stable suggests "
            "a traffic engineering or bandwidth allocation issue — possibly a committed "
            "information rate being hit on the MPLS service or SD-WAN policy "
            "deprioritizing this link."
        ),
        "severity": "low",
        "recommended_action": "Review MPLS bandwidth commitments and SD-WAN traffic steering policies for this link",
    },
]

FALLBACK_RULE = {
    "cause": "UNDETERMINED_DEGRADATION",
    "description": (
        "Multiple metrics are outside normal trend patterns but do not match "
        "a known symptom combination. Manual investigation is recommended."
    ),
    "severity": "medium",
    "recommended_action": "Collect a full diagnostic snapshot from the device and escalate for manual review",
}


def extract_feature_names(contributing_factors: list) -> set:
    """Pull just the feature names from the contributing_factors list."""
    return {f["feature"] for f in contributing_factors if f.get("severity", 0) > 0.05}


def diagnose(prediction: dict) -> dict:
    """
    Takes a prediction dict (as stored in the predictions table, with
    contributing_factors already parsed from JSON) and returns a root
    cause diagnosis dict.
    """
    prob = prediction.get("failure_probability", 0)
    factors = prediction.get("contributing_factors", [])
    feature_set = extract_feature_names(factors)

    matched_rule = None
    matched_score = -1

    for rule in RULES:
        required = rule["features_present"]
        excluded = rule.get("features_absent", set())
        min_prob = rule["min_probability"]

        if prob < min_prob:
            continue
        if not required.issubset(feature_set):
            continue
        if excluded and excluded.issubset(feature_set):
            continue

        # prefer more specific rules (more features_present means more specific)
        specificity = len(required)
        if specificity > matched_score:
            matched_rule = rule
            matched_score = specificity

    if matched_rule is None:
        result = FALLBACK_RULE.copy()
    else:
        result = {
            "cause": matched_rule["cause"],
            "description": matched_rule["description"],
            "severity": matched_rule["severity"],
            "recommended_action": matched_rule["recommended_action"],
        }

    result["link_id"] = prediction["link_id"]
    result["failure_probability"] = prob
    result["contributing_factors"] = factors

    return result


if __name__ == "__main__":
    # quick smoke test with a made-up prediction
    test_prediction = {
        "link_id": "BRANCH-DEL-01",
        "failure_probability": 0.72,
        "contributing_factors": [
            {"feature": "latency_ms", "slope": 4.5, "severity": 0.85},
            {"feature": "jitter_ms", "slope": 1.2, "severity": 0.62},
            {"feature": "packet_loss_pct", "slope": 0.9, "severity": 0.44},
        ]
    }

    diagnosis = diagnose(test_prediction)
    print("Diagnosed cause :", diagnosis["cause"])
    print("Severity        :", diagnosis["severity"])
    print("Description     :", diagnosis["description"])
    print("Recommended     :", diagnosis["recommended_action"])
