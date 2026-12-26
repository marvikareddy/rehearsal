"""A leased job queue in PostgreSQL. A crashed worker's job becomes claimable when its lease expires."""
import threading
import uuid

import psycopg

from .config import settings
from .db import connect


def enqueue(conn: psycopg.Connection, kind: str, rehearsal_id: int) -> int:
    """Uses the caller's transaction, so the job exists exactly when its rehearsal does."""
    return conn.execute("INSERT INTO jobs (kind, rehearsal_id) VALUES (%s, %s) RETURNING id",
                        (kind, rehearsal_id)).fetchone()["id"]


def claim() -> dict | None:
    with connect() as conn:
        dead = conn.execute("""UPDATE jobs SET state = 'dead', last_error = coalesce(last_error, 'worker stopped')
            WHERE state = 'leased' AND lease_until < now() AND attempts >= max_attempts
            RETURNING rehearsal_id, kind""").fetchall()
        for job in dead:
            if job["kind"] == "rehearse":
                conn.execute("""UPDATE rehearsals SET status = 'error', error = 'The worker stopped repeatedly.'
                                WHERE id = %s""", (job["rehearsal_id"],))
        return conn.execute("""
            UPDATE jobs SET state = 'leased', attempts = attempts + 1, lease_token = %s,
              lease_until = now() + make_interval(secs => %s)
            WHERE id = (SELECT id FROM jobs
              WHERE (state = 'ready' OR (state = 'leased' AND lease_until < now())) AND attempts < max_attempts
              ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
            RETURNING *""", (uuid.uuid4(), settings().lease_seconds)).fetchone()


def extend(job: dict) -> bool:
    with connect() as conn:
        return conn.execute("""UPDATE jobs SET lease_until = now() + make_interval(secs => %s)
            WHERE id = %s AND lease_token = %s AND state = 'leased'""",
            (settings().lease_seconds, job["id"], job["lease_token"])).rowcount == 1


def finish(job: dict, error: str | None = None) -> str | None:
    """Only the current lease holder can finish a job. Returns the new state, or None if the lease was lost."""
    with connect() as conn:
        row = conn.execute("""UPDATE jobs SET last_error = %s, lease_until = NULL, state = CASE
              WHEN %s::text IS NULL THEN 'done' WHEN attempts >= max_attempts THEN 'dead' ELSE 'ready' END
            WHERE id = %s AND lease_token = %s AND state = 'leased' RETURNING state""",
            (error, error, job["id"], job["lease_token"])).fetchone()
        return row and row["state"]


class Heartbeat(threading.Thread):
    """Renews the lease and reports when it has been lost."""

    def __init__(self, job: dict):
        super().__init__(daemon=True)
        self.job, self.stopping, self.lost = job, threading.Event(), threading.Event()

    def run(self) -> None:
        misses = 0
        while not self.stopping.wait(settings().lease_seconds / 3):
            try:
                if not extend(self.job):
                    self.lost.set()
                    return
                misses = 0
            except psycopg.Error:
                misses += 1
                if misses >= 3:  # by now the lease has expired
                    self.lost.set()
                    return

    def alive(self) -> bool:
        return not self.lost.is_set()
