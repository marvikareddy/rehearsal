"""The two jobs: rehearse a plan under traffic, and search for a verified safer plan."""
import contextlib
import gzip
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from . import agent, equivalence, llm, rules
from .config import settings
from .db import connect
from .locks import LockReport, LockSampler
from .metrics import RunConfig, judge, load
from .plan import Plan, PolicyError, check, execute
from .replay import Replay
from .sandbox import admin, clone
from .telemetry import MODEL_CALLS, PROPOSALS, VERDICTS, tracer


class Cancelled(RuntimeError):
    """The worker lost its lease; another worker owns the job now."""


class Timeline:
    """Appends live events that the dashboard streams. Written on its own autocommit connection."""

    def __init__(self, rehearsal_id: int):
        self.id, self.seq, self.lock = rehearsal_id, 0, threading.Lock()
        self.conn = connect(autocommit=True)
        self.conn.execute("DELETE FROM timeline WHERE rehearsal_id = %s", (rehearsal_id,))

    def add(self, kind: str, **data) -> None:
        with self.lock:
            self.seq += 1
            self.conn.execute("INSERT INTO timeline VALUES (%s, %s, %s, %s)", (self.id, self.seq, kind, Jsonb(data)))

    def phase(self, name: str) -> None:
        self.conn.execute("UPDATE rehearsals SET phase = %s WHERE id = %s", (name, self.id))
        self.add("phase", name=name)

    def close(self) -> None:
        self.conn.close()


def message(e: psycopg.Error) -> str:
    return f"{e.diag.message_primary or str(e).strip()} (SQLSTATE {e.sqlstate or 'unknown'})"


def run_plan(plan: Plan, dsn: str, dbname: str, on_step, seconds: float, on_connect=None) -> str | None:
    """Run a plan with a hard deadline. Returns the database error, if any."""
    with psycopg.connect(dsn, autocommit=True, application_name="rehearsal-migration") as conn:
        pid, expired = conn.info.backend_pid, threading.Event()
        if on_connect:
            on_connect(pid)

        def kill():
            expired.set()
            with admin() as boss:
                boss.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid = %s AND datname = %s",
                             (pid, dbname))

        timer = threading.Timer(seconds, kill)
        timer.daemon = True
        timer.start()
        try:
            execute(plan, conn, on_step)
            return None
        except psycopg.Error as e:
            return f"Stopped after the {seconds:.0f} s limit." if expired.is_set() else message(e)
        finally:
            timer.cancel()


def rehearse(rehearsal_id: int, alive=lambda: True) -> tuple[str, dict]:
    """Rehearse one stored plan. Returns the verdict and the clone's final schema."""
    with connect() as conn:
        row = conn.execute("""SELECT r.*, e.template_db, w.events_gz, w.fingerprints FROM rehearsals r
            JOIN environments e ON e.id = r.environment_id JOIN workloads w ON w.id = r.workload_id
            WHERE r.id = %s""", (rehearsal_id,)).fetchone()
        conn.execute("UPDATE rehearsals SET status = 'running', error = NULL WHERE id = %s", (rehearsal_id,))
    plan, config = Plan.model_validate(row["plan"]), RunConfig(**row["config"])
    check(plan)
    timeline = Timeline(rehearsal_id)

    def pause(seconds: float) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if not alive():
                raise Cancelled
            replay.check()
            time.sleep(0.1)

    replay = sampler = None
    try:
        with tracer.start_as_current_span("rehearse", attributes={"rehearsal.id": rehearsal_id}), \
                tempfile.TemporaryDirectory(prefix="rehearsal-") as folder:
            timeline.phase("cloning")
            with clone(row["template_db"]) as target:
                workload, results = Path(folder) / "workload.jsonl", Path(folder) / "results.csv"
                workload.write_bytes(gzip.decompress(row["events_gz"]))
                timeline.phase("starting traffic")
                replay = Replay(target, workload, results, config.speed,
                                lambda w: timeline.add("window", **{k: v for k, v in w.items() if k != "type"}))
                replay.wait_ready()
                origin = replay.go()
                timeline.phase("baseline")
                pause(config.warmup_s + config.baseline_s)

                timeline.phase("migrating")

                def begin_sampling(pid: int) -> None:
                    nonlocal sampler
                    sampler = LockSampler(target.dbname, pid)
                    sampler.start()
                    sampler.wait_until_sampling()

                def on_step(index: int, event: str, data: dict) -> None:
                    now = time.time() * 1000 - origin
                    if event == "start" and index == 0:
                        marks["begin"] = now
                    timeline.add("step", index=index, event=event, t_ms=round(now), **data)

                marks: dict[str, float] = {}
                error = run_plan(plan, target.dsn, target.dbname, on_step, settings().max_rehearsal_seconds,
                                 begin_sampling)
                end = time.time() * 1000 - origin
                locks: LockReport = sampler.stop()
                if not alive():
                    raise Cancelled
                timeline.phase("observing")
                pause(config.after_s)
                replay.stop()
                with admin(target.dbname) as conn:
                    final_schema = equivalence.schema(conn)
                verdict, metrics = judge(load(results), marks["begin"], end, locks, config, row["fingerprints"], error)
        # Keep the chart small: peak per 100 ms bucket.
        buckets: dict[int, int] = {}
        for s in locks.series:
            slot = int((s["t"] - origin) // 100 * 100)
            buckets[slot] = max(buckets.get(slot, 0), s["blocked"])
        # Nothing can be blocked by the migration outside its run, so the line rests at zero there.
        first, last = min(buckets), max(buckets) + 100
        metrics["blocked_series"] = [[0, 0], [first, 0], *([t, n] for t, n in sorted(buckets.items())), [last, 0],
                                     [max(last, metrics["latency_series"][-1][0]), 0]]
        metrics["migration_window_ms"] = [round(marks["begin"]), round(end)]
        with connect() as conn:
            conn.execute("""UPDATE rehearsals SET status = 'done', phase = 'done', verdict = %s, metrics = %s,
                            finished_at = now() WHERE id = %s""", (verdict, Jsonb(metrics), rehearsal_id))
        timeline.add("done", verdict=verdict)
        VERDICTS.labels(verdict).inc()
        return verdict, final_schema
    finally:
        if sampler:
            sampler.stopping.set()
        if replay:
            replay.kill()
        timeline.close()


def final_state(plan: Plan, template: str, reference: dict | None = None) -> tuple[dict | None, str | None]:
    """Apply a plan to an idle clone and describe the result."""
    with clone(template) as target:
        error = run_plan(plan, target.dsn, target.dbname, lambda *_: None, settings().max_rehearsal_seconds)
        if error:
            return None, error
        with admin(target.dbname) as conn:
            return equivalence.snapshot(conn, reference), None


def improve(rehearsal_id: int, alive=lambda: True, models=None) -> str:
    """Try the rules, then the model, until one plan is proven equivalent and safe."""
    models = llm.configured() if models is None else models
    with connect() as conn:
        base = conn.execute("""SELECT r.*, e.template_db, e.stats FROM rehearsals r
            JOIN environments e ON e.id = r.environment_id WHERE r.id = %s""", (rehearsal_id,)).fetchone()
        # Left by a worker that crashed mid-check.
        conn.execute("DELETE FROM proposals WHERE rehearsal_id = %s AND state = 'checking'", (rehearsal_id,))
        attempt = conn.execute("SELECT coalesce(max(attempt), 0) AS n FROM proposals WHERE rehearsal_id = %s",
                               (rehearsal_id,)).fetchone()["n"]
        examples = [{"migration": r["original"], "plan": r["plan"]} for r in conn.execute("""
            SELECT b.plan AS original, p.plan FROM proposals p JOIN rehearsals b ON b.id = p.rehearsal_id
            WHERE p.state IN ('verified', 'approved') AND b.id <> %s
              AND EXISTS (SELECT 1 FROM jsonb_array_elements(b.hazards) h WHERE h->>'rule' = ANY(%s))
            ORDER BY (p.state = 'approved') DESC, p.id DESC LIMIT 2""",
            (rehearsal_id, [h["rule"] for h in base["hazards"]]))]
    original, template = Plan.model_validate(base["plan"]), base["template_db"]
    expected, error = final_state(original, template)
    if error:
        raise ValueError(f"the original migration does not complete: {error}")
    # A second run reveals which columns are not reproducible and records their shape.
    again, error = final_state(original, template, expected)
    if error:
        raise ValueError(f"the original migration does not complete reliably: {error}")
    expected["volatile"] = again["volatile"]

    def record(call: llm.Call) -> None:
        MODEL_CALLS.labels(call.provider, str(call.ok).lower()).inc()
        with connect() as conn:
            conn.execute("""INSERT INTO model_calls (rehearsal_id, provider, model, ok, latency_ms, input_tokens,
                output_tokens, cost_usd, error) VALUES (%(rehearsal_id)s, %(provider)s, %(model)s, %(ok)s,
                %(latency_ms)s, %(input_tokens)s, %(output_tokens)s, %(cost_usd)s, %(error)s)""",
                asdict(call) | {"rehearsal_id": rehearsal_id})

    history: list[dict] = []
    ruled, why = rules.rewrite(original, base["stats"])
    tries = ([("rules", ruled, why)] if ruled else []) + [("model", None, "")] * (
        settings().max_model_attempts if models else 0)
    for origin, plan, rationale in tries:
        if not alive():
            raise Cancelled
        if origin == "model":
            try:
                reply = llm.complete_json(agent.messages(original, base["hazards"], base["stats"],
                                                         base["metrics"] or {}, examples, history), models, record)
                plan, rationale = agent.parse(reply)
            except ValueError as e:
                history.append({"result": "invalid reply", "detail": str(e)})
                continue
        attempt += 1
        state, detail = _verify(base, attempt, origin, plan, rationale, expected, alive)
        PROPOSALS.labels(origin, state).inc()
        if state == "verified":
            return state
        history.append({"plan": plan.model_dump(), "result": state, "detail": detail})
    return history[-1]["result"] if history else "no_proposal"


def _verify(base, attempt, origin, plan, rationale, expected, alive) -> tuple[str, str]:
    with connect() as conn:
        proposal = conn.execute("""INSERT INTO proposals (rehearsal_id, attempt, origin, plan, rationale, state)
            VALUES (%s, %s, %s, %s, %s, 'checking') RETURNING id""",
            (base["id"], attempt, origin, Jsonb(plan.model_dump()), rationale)).fetchone()["id"]

    def finish(state: str, detail: str = "", **extra) -> tuple[str, str]:
        with connect() as conn:
            conn.execute("""UPDATE proposals SET state = %s, detail = %s, equivalence = coalesce(%s, equivalence)
                            WHERE id = %s""",
                         (state, detail, Jsonb(extra["report"]) if "report" in extra else None, proposal))
        return state, detail

    try:
        check(plan)
    except PolicyError as e:
        return finish("rejected_policy", str(e))
    actual, error = final_state(plan, base["template_db"], expected)
    if error:
        return finish("not_equivalent", f"The plan failed: {error}")
    report = equivalence.compare(expected, actual)
    if not report["equivalent"]:
        shown = "; ".join(f"{d['kind']} {d['name']}: expected {d['expected']}, got {d['actual']}"
                          for d in report["differences"][:6])
        return finish("not_equivalent", shown, report=report)
    with connect() as conn:
        child = conn.execute("""INSERT INTO rehearsals (environment_id, workload_id, parent_id, title, plan, config,
            created_by) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (base["environment_id"], base["workload_id"], base["id"], f"{base['title']} (attempt {attempt})",
             Jsonb(plan.model_dump()), Jsonb(base["config"]), base["created_by"])).fetchone()["id"]
        conn.execute("UPDATE proposals SET candidate_id = %s, equivalence = %s WHERE id = %s",
                     (child, Jsonb(report), proposal))
    try:
        verdict, under_load = rehearse(child, alive)
    except Exception as e:
        with contextlib.suppress(psycopg.Error), connect() as conn:
            conn.execute("UPDATE rehearsals SET status = 'error', error = %s WHERE id = %s", (str(e)[:500], child))
        raise
    # Sequences advance with traffic; everything else must match under load too.
    drift = [k for k in under_load if k != "sequences" and under_load[k] != expected["schema"][k]]
    if verdict == "safe" and not drift:
        return finish("verified")
    with connect() as conn:
        reasons = conn.execute("SELECT metrics->'reasons' AS r FROM rehearsals WHERE id = %s", (child,)).fetchone()["r"]
    return finish("unsafe", " ".join(reasons) or f"Schema differed under traffic: {', '.join(drift)}")
