"""Measure operations on tables of several sizes, then fit and test the lock-duration model.

The largest size is never used for fitting or calibration, so its error shows extrapolation quality.
"""
import json
import math
import random
import statistics
import time
from pathlib import Path

import psycopg

from rehearsal import predictor
from rehearsal.sandbox import admin

SIZES = [20_000, 50_000, 100_000, 200_000, 400_000, 800_000]
WIDTHS = [20, 120, 300]
REPEATS = 3
OPERATIONS = {
    "create_index": "CREATE INDEX ON t (a)",
    "rewrite": "ALTER TABLE t ADD COLUMN u uuid DEFAULT gen_random_uuid()",
    "scan": "ALTER TABLE t ALTER COLUMN a SET NOT NULL",
    "validate_fk": "ALTER TABLE t ADD FOREIGN KEY (p) REFERENCES parent (id)",
    "update_all": "UPDATE t SET a = a + 1",
}
DB = "rh_bench"


def measure() -> list[dict]:
    runs = []
    with admin() as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB}")
    with admin(DB) as conn:
        conn.execute("CREATE TABLE parent (id int PRIMARY KEY)")
        conn.execute("INSERT INTO parent SELECT generate_series(1, 5000)")
        for rows in SIZES:
            for width in WIDTHS:
                conn.execute("DROP TABLE IF EXISTS t")
                conn.execute("CREATE TABLE t (id bigint PRIMARY KEY, a int, p int, filler text)")
                conn.execute("INSERT INTO t SELECT i, (random() * 1e6)::int, 1 + i %% 5000, repeat('x', %s) "
                             "FROM generate_series(1, %s) i", (width, rows))
                conn.execute("VACUUM ANALYZE t")
                size = conn.execute("SELECT pg_table_size('t')").fetchone()[0]
                for name, statement in OPERATIONS.items():
                    for _ in range(REPEATS):
                        begun = time.perf_counter()
                        try:
                            with conn.transaction():
                                conn.execute(statement)
                                ms = (time.perf_counter() - begun) * 1000
                                raise psycopg.Rollback
                        except psycopg.Rollback:
                            pass
                        runs.append({"op": name, "rows": rows, "bytes": size, "ms": round(ms, 2)})
                    if name == "update_all":
                        conn.execute("VACUUM t")
    with admin() as conn:
        conn.execute(f"DROP DATABASE {DB} WITH (FORCE)")
    return runs


def main() -> None:
    runs = measure()
    model, report = {"operations": {}}, {}
    rng = random.Random(1)
    for name in OPERATIONS:
        mine = [r for r in runs if r["op"] == name]
        test = [r for r in mine if r["rows"] == SIZES[-1]]
        known = [r for r in mine if r["rows"] != SIZES[-1]]
        rng.shuffle(known)
        cut = int(len(known) * 0.6)
        weights = predictor.fit(known[:cut])
        width = predictor.conformal(weights, known[cut:])
        entry = {"weights": weights.tolist(), "width": width, "min_rows": SIZES[0], "max_rows": SIZES[-2]}
        guesses = [predictor.predict(name, r["rows"], r["bytes"], {"operations": {name: entry}}) for r in test]
        typical = statistics.median(r["ms"] for r in known)
        report[name] = {
            "median_error_factor": round(statistics.median(math.exp(abs(math.log(g["ms"] / r["ms"])))
                                                           for g, r in zip(guesses, test, strict=True)), 2),
            "baseline_error_factor": round(statistics.median(math.exp(abs(math.log(typical / r["ms"])))
                                                             for r in test), 2),
            "interval_coverage": round(sum(g["low_ms"] <= r["ms"] <= g["high_ms"]
                                           for g, r in zip(guesses, test, strict=True)) / len(test), 2),
            "test_runs": len(test)}
        model["operations"][name] = entry
    predictor.MODEL.write_text(json.dumps(model, indent=1) + "\n")
    out = Path(__file__).parent / "results"
    out.mkdir(exist_ok=True)
    (out / "predictor.json").write_text(json.dumps({"held_out_rows": SIZES[-1], "report": report, "runs": runs},
                                                   indent=1) + "\n")
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
