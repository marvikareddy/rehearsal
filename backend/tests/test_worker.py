import os
import subprocess
import sys
import time

import pytest
from conftest import fetch

from rehearsal import cli, db, jobs, llm, pipeline, sandbox, worker

pytestmark = pytest.mark.integration


def queue(kind, rid):
    with db.connect() as conn:
        jobs.enqueue(conn, kind, rid)


def test_worker_runs_both_job_kinds(clean, make):
    rid = make("CREATE INDEX i ON orders (status)", max_block_ms=10)
    queue("rehearse", rid)
    assert worker.run_one()
    queue("improve", rid)
    assert worker.run_one() and not worker.run_one()
    assert [fetch("SELECT count(*) AS n FROM jobs WHERE state = 'done'")["n"],
            fetch("SELECT state FROM proposals")["state"]] == [2, "verified"]


def test_permanent_errors_are_not_retried(clean, make, monkeypatch):
    def fail(*_):
        raise llm.ModelUnavailable("no key")
    monkeypatch.setattr(pipeline, "rehearse", fail)
    queue("rehearse", make("SELECT 1"))
    assert worker.run_one() and not worker.run_one()
    assert fetch("SELECT state FROM jobs")["state"] == "dead"
    assert "no key" in fetch("SELECT error FROM rehearsals")["error"]


def test_transient_errors_are_retried(clean, make, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "rehearse", lambda *_: calls.append(1) or (_ for _ in ()).throw(OSError("disk")))
    queue("rehearse", make("SELECT 1"))
    while worker.run_one():
        pass
    assert len(calls) == 3 and fetch("SELECT state FROM jobs")["state"] == "dead"


def test_killed_worker_is_replaced(clean, make):
    """Kill a real worker mid-rehearsal. Another one must finish the job and nothing may be left behind."""
    env = os.environ | {"REHEARSAL_LEASE_SECONDS": "3"}
    rid = make("ALTER TABLE orders ADD c int")
    queue("rehearse", rid)
    code = "from rehearsal import worker; worker.run_one()"
    victim = subprocess.Popen([sys.executable, "-c", code], env=env)
    until = time.monotonic() + 40
    while time.monotonic() < until and fetch("SELECT phase FROM rehearsals")["phase"] != "baseline":
        time.sleep(0.1)
    assert fetch("SELECT phase FROM rehearsals")["phase"] == "baseline"
    victim.kill()
    victim.wait()
    time.sleep(3.5)
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=90)
    row = fetch("SELECT status, verdict FROM rehearsals")
    assert (row["status"], row["verdict"]) == ("done", "safe")
    assert fetch("SELECT attempts FROM jobs")["attempts"] == 2
    time.sleep(1)  # the orphaned engine sees end-of-input and exits
    assert sandbox.sweep(0) == 1
    with sandbox.admin() as conn:
        assert conn.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'rehearsal-replay'"
                            ).fetchone()[0] == 0


def test_cli_registers_the_environment_name_safely(capsys):
    with pytest.raises(SystemExit):
        cli._database('x"; DROP DATABASE postgres; --')
    assert cli._database("demo-shop") == "rh_env_demo_shop"
