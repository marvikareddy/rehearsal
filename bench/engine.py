"""How fast can the engine replay, and how late do queries start? Uses read-only point lookups."""
import json
import tempfile
import time
from pathlib import Path

import numpy as np
from run_suite import RESULTS, environment

from rehearsal import sandbox
from rehearsal.metrics import load
from rehearsal.replay import Replay

SESSIONS, SECONDS = 32, 6


def main() -> None:
    environment(300_000)
    out = []
    for target in (500, 1000, 2000, 4000, 8000, 16000):
        gap = SESSIONS / target * 1000
        events = [{"s": f"s{s}", "t": s * gap / SESSIONS + i * gap, "f": 0,
                   "q": f"SELECT id, status FROM orders WHERE id = {1 + (s * 7919 + i * 104729) % 300_000}"}  # noqa: S608 - integers
                  for s in range(SESSIONS) for i in range(int(1000 / gap))]
        with tempfile.TemporaryDirectory() as folder, sandbox.clone("rh_env_bench_300000") as clone:
            work, result = Path(folder) / "w.jsonl", Path(folder) / "r.csv"
            work.write_text("\n".join(map(json.dumps, events)))
            replay = Replay(clone, work, result, 1, lambda _: None)
            try:
                replay.wait_ready()
                replay.go()
                time.sleep(SECONDS)
                replay.stop()
            finally:
                replay.kill()
            r = load(result)
        steady = (r["due"] > 1500) & (r["due"] < SECONDS * 1000 - 500)
        late = (r["start"] - r["due"])[steady]
        finished = (r["end"] > 1500) & (r["end"] < SECONDS * 1000 - 500)
        out.append({"target_per_second": target,
                    "achieved_per_second": round(float(finished.sum()) / (SECONDS - 2)),
                    "start_lateness_ms": {f"p{p}": round(float(np.percentile(late, p)), 2) for p in (50, 95, 99)}})
        print(out[-1], flush=True)
    (RESULTS / "engine.json").write_text(json.dumps({"sessions": SESSIONS, "runs": out}, indent=1) + "\n")


if __name__ == "__main__":
    main()
