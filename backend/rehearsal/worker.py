"""Worker process: claims jobs one at a time. Run more processes to scale out."""
import logging
import signal
import threading
import time

import psycopg
from prometheus_client import start_http_server

from . import jobs, pipeline, telemetry
from .config import settings
from .db import connect
from .llm import ModelUnavailable
from .plan import PolicyError
from .sandbox import prepare_cluster, sweep

log = logging.getLogger("worker")
stopping = threading.Event()
PERMANENT = (PolicyError, ModelUnavailable, ValueError)


def run_one() -> bool:
    job = jobs.claim()
    if not job:
        return False
    beat, begun, fields = jobs.Heartbeat(job), time.monotonic(), {"job": job["id"], "kind": job["kind"],
                                                                 "rehearsal": job["rehearsal_id"]}
    beat.start()
    error = None
    try:
        log.info("job started", extra={"fields": fields})
        getattr(pipeline, {"rehearse": "rehearse", "improve": "improve"}[job["kind"]])(
            job["rehearsal_id"], beat.alive)
    except pipeline.Cancelled:
        log.warning("lease lost, leaving the job to its new owner", extra={"fields": fields})
        return True
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:1000]
        log.exception("job failed", extra={"fields": fields})
        if isinstance(e, PERMANENT):  # retrying cannot help
            with connect() as conn:
                conn.execute("UPDATE jobs SET attempts = max_attempts WHERE id = %s", (job["id"],))
    finally:
        beat.stopping.set()
    state = jobs.finish(job, error)
    if state == "dead" and job["kind"] == "rehearse":
        with connect() as conn:
            conn.execute("UPDATE rehearsals SET status = 'error', error = %s WHERE id = %s",
                         (error, job["rehearsal_id"]))
    telemetry.JOBS.labels(job["kind"], state or "lost").inc()
    telemetry.JOB_SECONDS.labels(job["kind"]).observe(time.monotonic() - begun)
    log.info("job finished", extra={"fields": fields | {"state": state, "seconds": round(time.monotonic() - begun, 1)}})
    return True


def main() -> None:
    telemetry.setup("rehearsal-worker")
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stopping.set())
    start_http_server(settings().worker_metrics_port)
    prepare_cluster()
    log.info("worker ready")
    swept = 0.0
    while not stopping.is_set():
        try:
            if time.monotonic() - swept > 300:
                sweep(settings().max_rehearsal_seconds * 2 + 120)
                swept = time.monotonic()
            busy = run_one()
        except psycopg.Error:
            log.exception("database unavailable")
            busy = False
            stopping.wait(5)
        if not busy:
            stopping.wait(0.5)


if __name__ == "__main__":
    main()
