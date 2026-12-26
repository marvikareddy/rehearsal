"""Replay a known workload, capture PostgreSQL's own log of it, parse the log, and compare the two.

Needs a sandbox server started with logging_collector = on and log_destination = 'jsonlog', and read access
to its log directory (passed as the only argument).
"""
import gzip
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import numpy as np
from psycopg import sql
from run_suite import RESULTS, environment

from rehearsal import capture, sandbox
from rehearsal.replay import Replay

ORDERS = 300_000


def main() -> None:
    environment(ORDERS)
    from rehearsal.sample import workload
    sent = workload(ORDERS, seconds=10)
    with tempfile.TemporaryDirectory() as folder, sandbox.clone(f"rh_env_bench_{ORDERS}") as clone:
        with sandbox.admin() as conn:
            conn.execute(sql.SQL("ALTER DATABASE {} SET log_min_duration_statement = 0")
                         .format(sql.Identifier(clone.dbname)))
        work = Path(folder) / "w.jsonl"
        work.write_bytes(gzip.decompress(sent.packed()))
        replay = Replay(clone, work, Path(folder) / "r.csv", 1, lambda _: None)
        try:
            replay.wait_ready()
            replay.go()
            time.sleep(sent.events[-1]["t"] / 1000 + 0.004)  # one loop
            replay.stop()
        finally:
            replay.kill()
        time.sleep(1)
        lines = [line for f in Path(sys.argv[1]).glob("*.json")
                 for line in f.read_text("utf-8", "replace").splitlines() if clone.dbname in line]
    got = capture.parse_jsonlog(lines, clone.dbname)
    names = {f["id"]: f["sql"] for f in got.fingerprints}
    ignore = ("SET ", "ROLLBACK", "select version")
    received = [(e["t"], capture.normalise(e["q"])) for e in got.events if not names[e["f"]].startswith(ignore)]
    expected = [(e["t"], capture.normalise(e["q"])) for e in sent.events]
    a, b = Counter(q for _, q in expected), Counter(q for _, q in received)
    # Compare spacing within each query type, which does not depend on where the capture starts.
    errors = []
    for query in a:
        x = sorted(t for t, q in expected if q == query)
        y = sorted(t for t, q in received if q == query)
        if len(x) == len(y) > 1:
            errors += list(np.abs(np.diff(x) - np.diff(y)))
    out = {"statements_sent": len(expected), "statements_captured": len(received),
           "multiset_overlap": round(sum((a & b).values()) / len(expected), 4), "skipped": got.stats["skipped"],
           "spacing_error_ms": {f"p{p}": round(float(np.percentile(errors, p)), 2) for p in (50, 99)}}
    (RESULTS / "capture.json").write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
