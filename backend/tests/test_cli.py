"""The command line, run against a real server."""
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
from conftest import BASE, fetch
from fastapi.testclient import TestClient

from rehearsal import api, cli, db, rules, worker
from rehearsal.plan import original, to_script
from rehearsal.sandbox import admin

pytestmark = pytest.mark.integration


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["rehearsal", *args])
    cli.main()


def test_connection_string_is_expanded_and_inherited_settings_are_dropped(monkeypatch):
    monkeypatch.setenv("PGHOST", "wrong.example")
    env = cli._pg_env("postgresql://ann:s%40cret@db.example/shop?sslmode=require")
    assert env["PGHOST"] == "db.example" and env["PGPASSWORD"] == "s@cret"
    assert env["PGDATABASE"] == "shop" and env["PGSSLMODE"] == "require"
    assert "PGHOST" not in cli._pg_env("dbname=shop")


def test_import_copies_a_database_and_cleans_up_after_failure(clean, shop, monkeypatch):
    monkeypatch.setenv("SOURCE_DATABASE_URL", f"{BASE}/{shop['template']}")
    try:
        run(monkeypatch, "import", "copy-ok")
        copied = fetch("SELECT stats FROM environments WHERE name = 'copy-ok'")["stats"]["tables"]
        assert copied.keys() == shop["stats"]["tables"].keys()
    finally:
        with admin() as conn:
            conn.execute("DROP DATABASE IF EXISTS rh_env_copy_ok WITH (FORCE)")
        with db.connect() as conn:
            conn.execute("DELETE FROM environments WHERE name = 'copy-ok'")
    monkeypatch.setenv("SOURCE_DATABASE_URL", "postgresql://postgres@127.0.0.1:1/none")
    with pytest.raises(SystemExit, match="Import failed"):
        run(monkeypatch, "import", "copy-bad")
    with admin() as conn:
        assert not conn.execute("SELECT 1 FROM pg_database WHERE datname = 'rh_env_copy_bad'").fetchone()


def test_downloaded_script_runs_in_psql(shop):
    plan, _ = rules.rewrite(
        original("ALTER TABLE orders ADD COLUMN public_id uuid NOT NULL DEFAULT gen_random_uuid()"), shop["stats"])
    name = shop["template"] + "_script"
    with admin() as conn:
        conn.execute(f"CREATE DATABASE {name} TEMPLATE {shop['template']}")
    try:
        done = subprocess.run(["psql", "-w", "-q", "-X", "-d", f"{BASE}/{name}"], input=to_script(plan), text=True,
                              capture_output=True, check=False)
        assert done.returncode == 0, done.stderr
        with admin(name) as conn:
            total, distinct = conn.execute("SELECT count(*), count(DISTINCT public_id) FROM orders").fetchone()
            required = conn.execute("""SELECT attnotnull FROM pg_attribute WHERE attname = 'public_id'
                AND attrelid = 'orders'::regclass""").fetchone()[0]
        assert total == distinct > 0 and required
    finally:
        with admin() as conn:
            conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.mark.parametrize("names", [[], ["a", "b"]])
def test_check_never_guesses_the_workload(monkeypatch, tmp_path, names):
    reply = [{"id": 1, "name": "shop", "workloads": [{"id": i, "name": n} for i, n in enumerate(names)]}]
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=reply))
    fake = httpx.Client(transport=transport, base_url="http://x")
    monkeypatch.setenv("REHEARSAL_TOKEN", "t")
    monkeypatch.setattr(httpx, "Client", lambda **_: fake)
    with pytest.raises(SystemExit, match="Choose one with --workload"):
        run(monkeypatch, "check", "x.sql", "--environment", "shop")


@pytest.mark.parametrize(("sql", "code"), [
    ("ALTER TABLE orders ADD COLUMN c int", 0),
    ("ALTER TABLE orders RENAME COLUMN total_cents TO amount", 1),
])
def test_check_exit_code_follows_the_verdict(clean, shop, monkeypatch, tmp_path, capsys, sql, code):
    """The real API and worker code; only the network and the waiting are replaced."""
    api.submit_limit.hits.clear()
    file = tmp_path / "001.sql"
    file.write_text(sql)
    with TestClient(api.app) as client:
        token = client.post("/auth/register",
                            json={"email": "ci@x.io", "password": "correct horse battery"}).json()["token"]
        client.cookies.clear()
        client.headers["Authorization"] = f"Bearer {token}"
        monkeypatch.setenv("REHEARSAL_TOKEN", token)
        monkeypatch.setattr(httpx, "Client", lambda **_: client)
        monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: worker.run_one()))
        with pytest.raises(SystemExit) as stop:
            run(monkeypatch, "check", str(file), "--environment", "shop", "--workload", "traffic")
    output = capsys.readouterr().out
    assert int(stop.value.code) == code, output
    assert ("Verdict: unsafe" if code else "Verdict: safe") in output
