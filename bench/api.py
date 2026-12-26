"""Latency of a running API, one request at a time and with 8 clients. Needs BENCH_EMAIL and BENCH_PASSWORD."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import numpy as np
from run_suite import RESULTS

SQL = "ALTER TABLE orders ADD COLUMN public_id uuid NOT NULL DEFAULT gen_random_uuid()"
REQUESTS, CLIENTS = 400, 8


def main() -> None:
    base = os.environ.get("BENCH_API", "http://127.0.0.1:8000")
    login = {"email": os.environ["BENCH_EMAIL"], "password": os.environ["BENCH_PASSWORD"]}
    with httpx.Client(base_url=base) as http:
        token = http.post("/auth/login", json=login).raise_for_status().json()["token"]
        http.headers["Authorization"] = f"Bearer {token}"
        env = http.get("/environments").json()[0]["id"]
        newest = http.get("/rehearsals").json()[-1]["id"]
        calls = {"GET /rehearsals": lambda c: c.get("/rehearsals"),
                 "GET /rehearsals/{id}": lambda c: c.get(f"/rehearsals/{newest}"),
                 "POST /analyse": lambda c: c.post("/analyse", json={"environment_id": env, "sql": SQL})}
        out = {}

        def timed(call, n: int) -> list[float]:
            with httpx.Client(base_url=base, headers=http.headers) as client:
                client.get("/healthz")
                times = []
                for _ in range(n):
                    begun = time.perf_counter()
                    call(client).raise_for_status()
                    times.append((time.perf_counter() - begun) * 1000)
                return times

        for name, call in calls.items():
            alone = timed(call, REQUESTS)
            begun = time.perf_counter()
            with ThreadPoolExecutor(CLIENTS) as pool:
                parts = list(pool.map(lambda _, call=call: timed(call, REQUESTS // CLIENTS), range(CLIENTS)))
            together, seconds = sum(parts, []), time.perf_counter() - begun
            out[name] = {"one_client_ms": pct(alone), "eight_clients_ms": pct(together),
                         "eight_clients_requests_per_second": round(len(together) / seconds)}
            print(name, out[name], flush=True)
    (RESULTS / "api.json").write_text(json.dumps(out, indent=1) + "\n")


def pct(values: list[float]) -> dict:
    return {f"p{p}": round(float(np.percentile(values, p)), 1) for p in (50, 95, 99)}


if __name__ == "__main__":
    main()
