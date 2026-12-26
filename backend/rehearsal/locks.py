"""Samples who waits for whom, and attributes each wait to the migration where that is true."""
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field

from .sandbox import admin

WAITERS = """
SELECT a.pid, a.application_name, coalesce(a.query_id, 0), left(a.query, 300),
       extract(epoch FROM a.query_start) * 1000, pg_blocking_pids(a.pid)
FROM pg_stat_activity a
WHERE a.datname = current_database() AND a.wait_event_type = 'Lock' AND a.pid <> pg_backend_pid()
"""
HELD = """
SELECT c.relname, l.mode, l.granted FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE l.pid = %s AND l.locktype = 'relation' AND c.relkind IN ('r', 'p')
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
"""


def blocked_by(start: int, target: int, edges: dict[int, list[int]]) -> bool:
    """True if target is reachable from start in the wait-for graph. Cycles are possible (deadlocks)."""
    seen, stack = set(), list(edges.get(start, ()))
    while stack:
        pid = stack.pop()
        if pid == target:
            return True
        if pid not in seen:
            seen.add(pid)
            stack.extend(edges.get(pid, ()))
    return False


@dataclass
class Episode:
    pid: int
    query: str
    first: float
    last: float


@dataclass
class LockReport:
    max_block_ms: float = 0
    total_block_ms: float = 0
    peak_blocked: int = 0
    blocked_queries: int = 0
    worst: list[dict] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)
    series: list[dict] = field(default_factory=list)
    samples: int = 0
    mean_interval_ms: float = 0


class LockSampler(threading.Thread):
    def __init__(self, dbname: str, migration_pid: int, interval: float = 0.02):
        super().__init__(daemon=True)
        self.dbname, self.target, self.interval = dbname, migration_pid, interval
        self.stopping, self.sampled = threading.Event(), threading.Event()
        self.error: Exception | None = None
        self.episodes: dict[tuple, Episode] = {}
        self.held: dict[tuple, list[float]] = {}
        self.series: list[dict] = []
        self.times: list[float] = []

    def run(self) -> None:
        try:
            with admin(self.dbname) as conn:
                while not self.stopping.is_set():
                    begun = time.time()
                    self.observe(begun * 1000, conn.execute(WAITERS).fetchall(),
                                 conn.execute(HELD, (self.target,)).fetchall())
                    self.sampled.set()
                    self.stopping.wait(max(0.001, self.interval - (time.time() - begun)))
        except Exception as e:  # reported by stop(); a silent sampler would produce a false "safe"
            self.error = e
            self.sampled.set()

    def wait_until_sampling(self) -> None:
        """Without this, a fast migration could finish unobserved and look safe."""
        if not self.sampled.wait(15) or self.error:
            raise RuntimeError("lock sampler did not start") from self.error

    def observe(self, now: float, waiters: list[tuple], held: list[tuple]) -> None:
        self.times.append(now)
        edges = {row[0]: list(row[5]) for row in waiters}
        blocked = 0
        for pid, app, _, query, started, _ in waiters:
            if pid == self.target or app != "rehearsal-replay" or not blocked_by(pid, self.target, edges):
                continue
            blocked += 1
            episode = self.episodes.setdefault((pid, started), Episode(pid, query, now, now))
            episode.last = now
        self.series.append({"t": now, "blocked": blocked, "edges": len(edges)})
        for relation, mode, granted in held:
            span = self.held.setdefault((relation, mode, granted), [now, now])
            span[1] = now

    def stop(self) -> LockReport:
        self.stopping.set()
        self.join(10)
        if self.error:
            raise RuntimeError("lock sampler failed") from self.error
        return self.report()

    def report(self) -> LockReport:
        gaps = [b - a for a, b in zip(self.times, self.times[1:], strict=False)]
        step = sum(gaps) / len(gaps) if gaps else self.interval * 1000
        out = LockReport(samples=len(self.times), mean_interval_ms=round(step, 2))
        by_query: dict[str, list[float]] = defaultdict(list)
        for e in self.episodes.values():
            # A wait seen in n samples lasted between n-1 and n+1 intervals; use the midpoint.
            by_query[e.query].append(e.last - e.first + step)
        waits = [w for group in by_query.values() for w in group]
        if waits:
            out.max_block_ms, out.total_block_ms = round(max(waits), 1), round(sum(waits), 1)
            out.blocked_queries = len(waits)
            out.peak_blocked = max(s["blocked"] for s in self.series)
        out.worst = sorted(({"sql": q, "count": len(w), "max_ms": round(max(w), 1)} for q, w in by_query.items()),
                           key=lambda r: -r["max_ms"])[:8]
        out.held = sorted(({"table": t, "mode": m, "granted": g, "ms": round(b - a + step, 1)}
                           for (t, m, g), (a, b) in self.held.items()), key=lambda r: -r["ms"])[:20]
        out.series = self.series
        return out
