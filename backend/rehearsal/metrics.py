"""Turns raw replay results and lock samples into a verdict."""
import csv
from pathlib import Path

import numpy as np
from pydantic import BaseModel, Field

from .locks import LockReport


class RunConfig(BaseModel):
    warmup_s: float = Field(2, ge=0, le=30)
    baseline_s: float = Field(5, ge=2, le=60)
    after_s: float = Field(4, ge=2, le=60)
    speed: float = Field(1, gt=0, le=20)
    max_block_ms: float = Field(500, ge=10, le=60_000)
    p99_ratio: float = Field(5, ge=1.5, le=100)
    p99_floor_ms: float = Field(100, ge=1, le=10_000)


# A new error in one of these classes means the running application no longer fits the schema.
# Unique violations are excluded: replaying an INSERT in a loop can cause them by itself.
BREAKING = ("42", "22", "23502", "23503", "23514", "0A")
# Likewise for a captured CREATE: database, schema, column, table, object or function already exists.
REPLAY_ARTEFACTS = ("42P04", "42P06", "42701", "42P07", "42710", "42723")


def load(path: Path) -> dict[str, np.ndarray]:
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))[1:]
    numbers = np.array([[int(v) for v in r[:4]] for r in rows], dtype=np.int64).reshape(-1, 4)
    return {"due": numbers[:, 0] / 1000, "start": numbers[:, 1] / 1000, "end": numbers[:, 2] / 1000,
            "fp": numbers[:, 3], "state": np.array([r[4] for r in rows], dtype="U5")}


def window(r: dict, low: float, high: float) -> dict:
    pick = (r["due"] >= low) & (r["due"] < high)
    latency = r["end"][pick] - r["due"][pick]
    count, errors = int(pick.sum()), int((r["state"][pick] != "").sum())
    if not count:
        return {"count": 0, "errors": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None, "qps": 0}
    p50, p95, p99 = np.percentile(latency, [50, 95, 99])
    return {"count": count, "errors": errors, "p50_ms": round(float(p50), 2), "p95_ms": round(float(p95), 2),
            "p99_ms": round(float(p99), 2), "max_ms": round(float(latency.max()), 2),
            "qps": round(count / max((high - low) / 1000, 1e-3), 1)}


def latency_series(r: dict, step: int = 200) -> list[list[float]]:
    """Slowest query per interval, placed at the time each query should have run."""
    slots, latency = (r["due"] // step).astype(int), r["end"] - r["due"]
    peak: dict[int, float] = {}
    for slot, value in zip(slots.tolist(), latency.tolist(), strict=True):
        peak[slot] = max(peak.get(slot, 0), value)
    return [[slot * step, round(value, 1)] for slot, value in sorted(peak.items())]


def broken(r: dict, begin: float, end: float, fingerprints: list[dict]) -> list[dict]:
    """Query classes that mostly worked in the baseline and mostly fail after the migration."""
    out = []
    failing = np.zeros(len(r["state"]), dtype=bool)
    for prefix in BREAKING:
        failing |= np.char.startswith(r["state"], prefix)
    failing &= ~np.isin(r["state"], REPLAY_ARTEFACTS)
    names = {f["id"]: f["sql"] for f in fingerprints}
    for fp in np.unique(r["fp"]):
        mine = r["fp"] == fp
        before, after = mine & (r["due"] < begin), mine & (r["due"] >= end)
        failed, worked = after & failing, before & (r["state"] == "")
        if worked.sum() > before.sum() / 2 and failed.sum() >= 2 and failed.sum() >= after.sum() / 2:
            states, counts = np.unique(r["state"][failed], return_counts=True)
            out.append({"sql": names.get(int(fp), "?"), "sqlstate": str(states[counts.argmax()]),
                        "failed": int(failed.sum()), "attempted": int(after.sum())})
    return out


def judge(r: dict, begin: float, end: float, locks: LockReport, config: RunConfig, fingerprints: list[dict],
          error: str | None) -> tuple[str, dict]:
    """begin and end are the migration's start and finish, in ms since replay started."""
    last = float(r["due"].max()) if len(r["due"]) else 0
    before = window(r, config.warmup_s * 1000, begin)
    # A very short migration still needs enough queries around it for a percentile.
    during = window(r, begin, max(end, begin + 1000))
    after = window(r, end, last + 1)
    breaks = broken(r, begin, end, fingerprints)
    reasons = []
    if locks.max_block_ms > config.max_block_ms:
        reasons.append(f"Queries were blocked for up to {locks.max_block_ms:.0f} ms "
                       f"(limit {config.max_block_ms:.0f} ms).")
    if breaks:
        reasons.append(f"{len(breaks)} query type(s) that worked before now fail.")
    verdict = "unsafe" if reasons else "safe"
    base, peak = before["p99_ms"], during["p99_ms"]
    if verdict == "safe" and base and peak and peak > max(base * config.p99_ratio, config.p99_floor_ms):
        verdict = "risky"
        reasons.append(f"p99 latency rose from {base:.0f} ms to {peak:.0f} ms.")
    if before["count"] < 20:
        verdict = "risky" if verdict == "safe" else verdict
        reasons.append("Too few baseline queries for a confident result.")
    if error:
        verdict, reasons = "failed", [error]
    lag = r["start"] - r["due"]
    quiet = (r["due"] >= config.warmup_s * 1000) & (r["due"] < begin)
    return verdict, {
        "reasons": reasons, "migration_ms": round(end - begin, 1), "before": before, "during": during,
        "after": after, "broken": breaks, "max_block_ms": locks.max_block_ms,
        "total_block_ms": locks.total_block_ms, "blocked_queries": locks.blocked_queries,
        "peak_blocked": locks.peak_blocked, "worst_queries": locks.worst, "locks_held": locks.held,
        "sampler": {"samples": locks.samples, "mean_interval_ms": locks.mean_interval_ms},
        "latency_series": latency_series(r),
        "replay_start_error_p99_ms": round(float(np.percentile(lag[quiet], 99)), 2) if quiet.any() else None,
    }
