"""
Predictive engine for the NOC Copilot.

Two signals are combined per link:
1. Anomaly detection (Isolation Forest) on the latest window of metrics —
   catches multivariate outliers that a single threshold would miss.
2. Trend analysis (linear regression slope) on key metrics —
   catches things that are getting worse even if still within normal range,
   which is the actual "predict before impact" capability.

The two are blended into a single failure_probability and written to the
predictions table along with the features that contributed most, so the
recommendation engine (Step 3) has something concrete to explain.
"""

import json
import argparse
from datetime import datetime

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from scipy.stats import linregress

from db import get_connection

FEATURE_COLUMNS = [
    "latency_ms", "jitter_ms", "packet_loss_pct",
    "throughput_mbps", "cpu_util_pct", "memory_util_pct"
]

# how many recent rows per link to look at
WINDOW_SIZE = 30

# metrics where an upward trend is bad
RISING_IS_BAD = ["latency_ms", "jitter_ms",
                 "packet_loss_pct", "cpu_util_pct", "memory_util_pct"]
# metrics where a downward trend is bad
FALLING_IS_BAD = ["throughput_mbps"]


def fetch_recent_metrics(conn, link_id, window_size=WINDOW_SIZE):
    query = """
        SELECT * FROM metrics
        WHERE link_id = ?
        ORDER BY id DESC
        LIMIT ?
    """
    df = pd.read_sql_query(query, conn, params=(link_id, window_size))
    return df.iloc[::-1].reset_index(drop=True)  # chronological order


def compute_anomaly_score(df):
    """
    Returns an anomaly score between 0 and 1 for the most recent row,
    using Isolation Forest fit on the window itself.
    """
    if len(df) < 10:
        return 0.0, {}

    X = df[FEATURE_COLUMNS].values
    model = IsolationForest(
        n_estimators=100, contamination=0.15, random_state=42)
    model.fit(X)

    # decision_function: higher = more normal, lower/negative = more anomalous
    raw_scores = model.decision_function(X)
    latest_raw = raw_scores[-1]

    # normalize into 0-1 range using the window's own score distribution
    score_min, score_max = raw_scores.min(), raw_scores.max()
    if score_max == score_min:
        anomaly_score = 0.0
    else:
        anomaly_score = 1 - ((latest_raw - score_min) /
                             (score_max - score_min))

    return float(np.clip(anomaly_score, 0, 1)), {}


def compute_trend_scores(df):
    """
    For each feature, fits a linear regression against time index and
    returns a per-feature 'badness' score plus the slope, so we know
    not just that something is trending but which direction and how fast.
    """
    trend_scores = {}
    x = np.arange(len(df))

    for col in FEATURE_COLUMNS:
        if len(df) < 5:
            trend_scores[col] = {"slope": 0.0, "badness": 0.0}
            continue

        y = df[col].values
        slope, _, r_value, _, _ = linregress(x, y)

        # weight slope by how confident the trend is (r_value squared)
        confidence = r_value ** 2
        direction_is_bad = (
            (col in RISING_IS_BAD and slope > 0) or
            (col in FALLING_IS_BAD and slope < 0)
        )

        badness = abs(slope) * confidence if direction_is_bad else 0.0
        trend_scores[col] = {"slope": round(
            float(slope), 4), "badness": round(float(badness), 4)}

    return trend_scores


def normalize_trend_badness(trend_scores):
    """
    Converts raw per-feature badness values (different units/scales) into
    a single 0-1 trend severity score using fixed reference ranges, so
    a tiny throughput slope and a tiny latency slope are comparable.
    """
    # rough scale references for "this slope over this window would be concerning"
    reference_scale = {
        "latency_ms": 5.0,
        "jitter_ms": 1.0,
        "packet_loss_pct": 1.0,
        "throughput_mbps": 5.0,
        "cpu_util_pct": 2.0,
        "memory_util_pct": 2.0,
    }

    normalized = {}
    for col, data in trend_scores.items():
        scale = reference_scale.get(col, 1.0)
        normalized[col] = float(np.clip(data["badness"] / scale, 0, 1))

    overall_trend_score = float(
        np.clip(sum(normalized.values()) / len(normalized), 0, 1))
    return overall_trend_score, normalized


def get_top_contributing_factors(trend_scores, normalized_trend, top_n=3):
    """Ranks features by their normalized trend badness for the explanation layer."""
    ranked = sorted(normalized_trend.items(),
                    key=lambda kv: kv[1], reverse=True)
    factors = []
    for name, score in ranked[:top_n]:
        if score > 0.05:  # ignore noise-level contributors
            factors.append({
                "feature": name,
                "slope": trend_scores[name]["slope"],
                "severity": round(score, 3)
            })
    return factors


def predict_for_link(conn, link_id):
    df = fetch_recent_metrics(conn, link_id)
    if df.empty:
        return None

    anomaly_score, _ = compute_anomaly_score(df)
    trend_scores = compute_trend_scores(df)
    trend_score, normalized_trend = normalize_trend_badness(trend_scores)

    # blend: trend matters slightly more since it's the "predict before impact" signal
    failure_probability = float(
        np.clip(0.45 * anomaly_score + 0.55 * trend_score, 0, 1))

    factors = get_top_contributing_factors(trend_scores, normalized_trend)

    return {
        "link_id": link_id,
        "failure_probability": round(failure_probability, 3),
        "anomaly_score": round(anomaly_score, 3),
        "trend_score": round(trend_score, 3),
        "contributing_factors": factors,
    }


def store_prediction(conn, result):
    conn.execute("""
        INSERT INTO predictions (timestamp, link_id, failure_probability, contributing_factors, status)
        VALUES (?, ?, ?, ?, 'open')
    """, (
        datetime.utcnow().isoformat(),
        result["link_id"],
        result["failure_probability"],
        json.dumps(result["contributing_factors"]),
    ))


def run_once(min_probability_to_store=0.0):
    conn = get_connection()
    links = pd.read_sql_query("SELECT DISTINCT link_id FROM metrics", conn)[
        "link_id"].tolist()

    if not links:
        print("No metrics found yet. Run telemetry_generator.py first.")
        return

    for link_id in links:
        result = predict_for_link(conn, link_id)
        if result is None:
            continue

        print(f"{link_id}: failure_probability={result['failure_probability']} "
              f"(anomaly={result['anomaly_score']}, trend={result['trend_score']}) "
              f"factors={result['contributing_factors']}")

        if result["failure_probability"] >= min_probability_to_store:
            store_prediction(conn, result)

    conn.commit()
    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run the predictive engine once over current metrics")
    parser.add_argument("--min-prob", type=float, default=0.3,
                        help="Only store predictions at or above this probability")
    args = parser.parse_args()

    run_once(min_probability_to_store=args.min_prob)
