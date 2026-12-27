import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg
import pytest
from conftest import fetch

from rehearsal import db, equivalence, jobs, llm, pipeline, sandbox
from rehearsal.locks import LockSampler
from rehearsal.plan import BackfillStep, Plan, SqlStep, execute, original, to_script

pytestmark = pytest.mark.integration


def state(plan, template, reference=None):
    out, error = pipeline.final_state(plan, template, reference)
    assert error is None, error
    return out


# --- sandbox ---

def test_clone_role_is_confined(shop):
    with sandbox.clone(shop["template"]) as a, sandbox.clone(shop["template"]) as b:
        with psycopg.connect(a.dsn, autocommit=True) as conn:
            for attack in ("COPY orders TO PROGRAM 'whoami'", "CREATE ROLE evil", "CREATE DATABASE evil",
                           "SELECT pg_read_file('postgresql.conf')", "ALTER SYSTEM SET fsync = off",
                           "SET ROLE postgres", "SET temp_file_limit = -1", "CREATE EXTENSION dblink"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(attack)
        for other in (b.dbname, shop["template"]):
            with pytest.raises(psycopg.OperationalError, match="permission denied"):
                psycopg.connect(psycopg.conninfo.make_conninfo(a.dsn, dbname=other))


def test_clone_is_removed_after_an_error(shop):
    with pytest.raises(RuntimeError), sandbox.clone(shop["template"]) as c:
        raise RuntimeError
    with sandbox.admin() as conn:
        assert not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s UNION SELECT 1 FROM pg_roles "
                                "WHERE rolname = %s", (c.dbname, c.role)).fetchone()


def test_deadline_stops_a_long_migration(shop):
    slow = Plan(steps=[SqlStep(statements=["SELECT count(*) FROM order_items a, order_items b"])])
    with sandbox.clone(shop["template"]) as c:
        begun = time.monotonic()
        assert "limit" in pipeline.run_plan(slow, c.dsn, c.dbname, lambda *_: None, 1)
        assert time.monotonic() - begun < 10


def test_sampler_failure_is_never_reported_as_no_blocking(shop):
    sampler = LockSampler("no_such_database", 1)
    sampler.start()
    with pytest.raises(RuntimeError):
        sampler.wait_until_sampling()
    with pytest.raises(RuntimeError):
        sampler.stop()


# --- equivalence ---

def test_equivalence_catches_wrong_values_schema_and_constant_uuid(shop):
    first = original("ALTER TABLE orders ADD u uuid NOT NULL DEFAULT gen_random_uuid()")
    expected = state(first, shop["template"])
    expected["volatile"] = state(first, shop["template"], expected)["volatile"]
    assert set(expected["volatile"]) == {"public.orders.u"}

    def differences(*statements):
        got = state(original(";".join(statements)), shop["template"], expected)
        return {(d["kind"], d["name"]) for d in equivalence.compare(expected, got)["differences"]}

    add = "ALTER TABLE orders ADD u uuid NOT NULL DEFAULT gen_random_uuid()"
    assert differences(add) == set()
    constant = "ALTER TABLE orders ADD u uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'"
    fix = "ALTER TABLE orders ALTER u SET DEFAULT gen_random_uuid()"
    assert differences(constant, fix) == {("data", "public.orders.u")}
    assert differences(add, "UPDATE orders SET note = 'x' WHERE id = 5") == {("data", "public.orders.note")}
    assert differences(add, "CREATE INDEX extra ON orders (note)") == {("indexes", "public.extra")}


def test_swapped_values_are_detected(shop):
    nothing = Plan(steps=[SqlStep(statements=["SELECT 1"])])
    swap = original("UPDATE products SET stock = CASE id WHEN 1 THEN 2 ELSE 1 END WHERE id IN (1, 2)")
    unswap = original("UPDATE products SET stock = CASE id WHEN 1 THEN 1 ELSE 2 END WHERE id IN (1, 2)")
    a, b = state(swap, shop["template"]), state(unswap, shop["template"])
    assert not equivalence.compare(a, b)["equivalent"]  # same set of values, different rows
    assert equivalence.compare(state(nothing, shop["template"]), state(nothing, shop["template"]))["equivalent"]


def test_exported_script_matches_the_executed_plan(shop, tmp_path):
    """Run the exported statements the way psql would and compare the outcome."""
    plan = Plan(steps=[
        SqlStep(statements=["ALTER TABLE orders ADD c int"], lock_timeout_ms=200, retries=3),
        BackfillStep(table="orders", key="id", assignments="c = total_cents % 7", batch_size=20_000, pause_ms=0)])
    expected = state(plan, shop["template"])
    with sandbox.clone(shop["template"]) as c:
        with psycopg.connect(c.dsn, autocommit=True) as conn:
            import pglast
            body = "\n".join(line for line in to_script(plan).splitlines() if not line.startswith("\\"))
            for statement in pglast.split(body):
                conn.execute(statement)
        with sandbox.admin(c.dbname) as conn:
            assert equivalence.compare(expected, equivalence.snapshot(conn))["equivalent"]


def test_lock_timeout_retry_succeeds_after_blocker_leaves(shop):
    with sandbox.clone(shop["template"]) as c, psycopg.connect(c.dsn) as blocker:
        blocker.execute("SELECT 1 FROM orders LIMIT 1")
        threading.Timer(0.6, blocker.commit).start()
        info = {}
        with psycopg.connect(c.dsn, autocommit=True) as conn:
            execute(Plan(steps=[SqlStep(statements=["ALTER TABLE orders ADD z int"], lock_timeout_ms=100, retries=20)]),
                    conn, lambda i, e, d: info.update(d))
        assert info["retries"] >= 1


# --- job queue ---

def test_each_job_is_claimed_once(clean, make):
    with db.connect() as conn:
        for _ in range(12):
            jobs.enqueue(conn, "rehearse", make("SELECT 1"))
    claimed, lock = [], threading.Lock()

    def drain():
        while job := jobs.claim():
            with lock:
                claimed.append(job["id"])

    threads = [threading.Thread(target=drain) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(claimed) == list(range(1, 13))


def test_crashed_worker_job_is_retried_then_dead(clean, make):
    with db.connect() as conn:
        jobs.enqueue(conn, "rehearse", make("SELECT 1"))

    def expire():
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET lease_until = now() - interval '1 second'")

    first = jobs.claim()
    assert jobs.claim() is None
    expire()
    second = jobs.claim()
    assert second["attempts"] == 2
    assert not jobs.extend(first) and jobs.finish(first) is None  # the old worker has no authority
    assert jobs.extend(second)
    expire()
    jobs.claim()
    expire()
    assert jobs.claim() is None
    assert fetch("SELECT state FROM jobs")["state"] == "dead"
    assert fetch("SELECT status FROM rehearsals")["status"] == "error"


# --- whole pipeline ---

def test_blocking_migration_is_unsafe_and_gets_a_verified_plan(clean, make):
    rid = make("ALTER TABLE orders ADD u uuid NOT NULL DEFAULT gen_random_uuid()", max_block_ms=200)
    verdict, _ = pipeline.rehearse(rid)
    before = fetch("SELECT metrics FROM rehearsals WHERE id = %s", rid)["metrics"]
    assert verdict == "unsafe" and before["max_block_ms"] > 200
    assert pipeline.improve(rid, models=[]) == "verified"
    p = fetch("SELECT p.*, c.metrics FROM proposals p JOIN rehearsals c ON c.id = p.candidate_id")
    assert p["origin"] == "rules" and p["equivalence"]["equivalent"]
    assert p["metrics"]["max_block_ms"] < 200 < before["max_block_ms"]


def test_rename_breaks_the_running_application(clean, make):
    rid = make("ALTER TABLE orders RENAME total_cents TO amount")
    assert pipeline.rehearse(rid)[0] == "unsafe"
    assert fetch("SELECT metrics FROM rehearsals")["metrics"]["broken"][0]["sqlstate"] == "42703"


def test_harmless_migration_is_safe(clean, make):
    assert pipeline.rehearse(make("ALTER TABLE orders ADD c int"))[0] == "safe"
    assert fetch("SELECT metrics FROM rehearsals")["metrics"]["sampler"]["samples"] >= 1


TYPE_CHANGE = {"rationale": "expand and contract", "plan": {"steps": [
    {"kind": "sql", "lock_timeout_ms": 50, "retries": 50, "statements": [
        "ALTER TABLE orders ADD COLUMN total_new bigint",
        "CREATE FUNCTION sync_total() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN NEW.total_new := NEW.total_cents; RETURN NEW; END $$",
        "CREATE TRIGGER sync_total BEFORE INSERT OR UPDATE ON orders FOR EACH ROW EXECUTE FUNCTION sync_total()"]},
    {"kind": "backfill", "table": "orders", "key": "id", "assignments": "total_new = total_cents",
     "where": "total_new IS NULL"},
    {"kind": "sql", "lock_timeout_ms": 50, "retries": 50, "statements": [
        "ALTER TABLE orders ADD CONSTRAINT total_nn CHECK (total_new IS NOT NULL) NOT VALID"]},
    {"kind": "sql", "transaction": False, "statements": ["ALTER TABLE orders VALIDATE CONSTRAINT total_nn"]},
    {"kind": "sql", "lock_timeout_ms": 50, "retries": 50, "statements": [
        "ALTER TABLE orders ALTER COLUMN total_new SET NOT NULL", "ALTER TABLE orders DROP CONSTRAINT total_nn",
        "DROP TRIGGER sync_total ON orders", "DROP FUNCTION sync_total()", "ALTER TABLE orders DROP COLUMN total_cents",
        "ALTER TABLE orders RENAME COLUMN total_new TO total_cents"]}]}}


def test_type_change_rule_is_verified_but_rejected_when_it_would_lose_an_index(clean, make):
    rid = make("ALTER TABLE orders ALTER COLUMN total_cents TYPE bigint", max_block_ms=200)
    pipeline.rehearse(rid)      # the verdict depends on disk speed and is tested with the UUID migration
    assert pipeline.improve(rid, models=[]) == "verified"
    rid = make("ALTER TABLE orders ALTER COLUMN customer_id TYPE numeric", max_block_ms=200)
    pipeline.rehearse(rid)
    assert pipeline.improve(rid, models=[]) == "not_equivalent"
    assert "orders_customer_idx" in fetch("SELECT detail FROM proposals ORDER BY id DESC")["detail"]


def test_model_loop_rejects_bad_plans_and_learns_from_feedback(clean, make, monkeypatch):
    """A scripted server stands in for the model: this tests our loop, not a model's skill."""
    without_sync = json.loads(json.dumps(TYPE_CHANGE))
    without_sync["plan"]["steps"][0]["statements"] = ["ALTER TABLE orders ADD COLUMN total_new bigint"]
    del without_sync["plan"]["steps"][-1]["statements"][2:4]
    without_sync["plan"]["steps"][-1]["statements"].insert(0, "UPDATE orders SET note = 'changed' WHERE id = 1")
    evil = {"rationale": "", "plan": {"steps": [{"kind": "sql", "statements": ["COPY orders TO PROGRAM 'sh'"]}]}}
    replies, seen = [evil, without_sync, TYPE_CHANGE], []
    monkeypatch.setattr(pipeline.rules, "rewrite", lambda *_: (None, ""))  # leave it to the model

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append(json.loads(body["messages"][1]["content"]))
            out = json.dumps({"choices": [{"message": {"content": json.dumps(replies[len(seen) - 1])}}],
                              "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        rid = make("ALTER TABLE orders ALTER COLUMN total_cents TYPE bigint", max_block_ms=200)
        pipeline.rehearse(rid)      # the verdict depends on disk speed and is tested with the UUID migration
        config = llm.ModelConfig(name="fake", base_url=f"http://127.0.0.1:{server.server_port}", model="m")
        assert pipeline.improve(rid, models=[config]) == "verified"
    finally:
        server.shutdown()
    with db.connect() as conn:
        states = [r["state"] for r in conn.execute("SELECT state FROM proposals ORDER BY attempt")]
    assert states == ["rejected_policy", "not_equivalent", "verified"]
    assert "note" in seen[2]["previous_attempts"][1]["detail"]
    assert fetch("SELECT count(*) AS n FROM model_calls WHERE ok")["n"] == 3
