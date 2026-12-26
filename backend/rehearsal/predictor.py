"""Predicts how long an operation holds its lock, from table size. Trained on measured runs.

One small ridge regression per operation in log space: log(ms) = a + b*log(rows) + c*log(bytes per row).
The interval is split-conformal: its width comes from errors on held-out runs, not from an assumed
distribution. The rehearsal is always the authority; this is an instant first estimate.
"""
import json
import math
from pathlib import Path

import numpy as np

MODEL = Path(__file__).with_name("lock_model.json")


def features(rows: float, size: float) -> np.ndarray:
    return np.array([1.0, math.log(max(rows, 1)), math.log(max(size / max(rows, 1), 1))])


def fit(runs: list[dict], ridge: float = 0.1) -> np.ndarray:
    x = np.array([features(r["rows"], r["bytes"]) for r in runs])
    y = np.log([max(r["ms"], 0.1) for r in runs])
    penalty = ridge * np.eye(3)
    penalty[0, 0] = 0  # do not shrink the intercept
    return np.linalg.solve(x.T @ x + penalty, x.T @ y)


def conformal(weights: np.ndarray, calibration: list[dict], coverage: float = 0.9) -> float:
    errors = np.sort([abs(math.log(max(r["ms"], 0.1)) - features(r["rows"], r["bytes"]) @ weights)
                      for r in calibration])
    rank = math.ceil((len(errors) + 1) * coverage)
    return float(errors[min(rank, len(errors)) - 1])


def predict(operation: str, rows: float, size: float, model: dict | None = None) -> dict | None:
    if model is None:
        model = json.loads(MODEL.read_text()) if MODEL.exists() else {}
    entry = model.get("operations", {}).get(operation)
    if not entry or rows < 1:
        return None
    centre = float(features(rows, size) @ np.array(entry["weights"]))
    return {"ms": round(math.exp(centre), 1), "low_ms": round(math.exp(centre - entry["width"]), 1),
            "high_ms": round(math.exp(centre + entry["width"]), 1),
            "extrapolated": rows > entry["max_rows"] * 1.5 or rows < entry["min_rows"] / 1.5}


def for_hazards(hazards: list[dict], stats: dict) -> dict | None:
    """The largest single predicted lock, because statements in one plan rarely overlap."""
    best = None
    for h in hazards:
        table = stats.get("tables", {}).get(h["table"])
        guess = table and predict(h["operation"], table["rows"], table["bytes"])
        if guess and (best is None or guess["ms"] > best["ms"]):
            best = guess | {"rule": h["rule"], "table": h["table"]}
    return best
