"""Command line: setup, imports, and a CI check."""
import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb


def _register(name: str, database: str) -> int:
    from . import db, hazards
    from .sandbox import admin

    with admin(database) as conn:
        stats = hazards.catalog(conn)
    with db.connect() as conn:
        return conn.execute("""INSERT INTO environments (name, template_db, stats) VALUES (%s, %s, %s)
            ON CONFLICT (name) DO UPDATE SET stats = excluded.stats RETURNING id""",
            (name, database, Jsonb(stats))).fetchone()["id"]


def _database(name: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", name):
        sys.exit("Names use lowercase letters, digits, - and _.")
    return "rh_env_" + name.replace("-", "_")


def init(args) -> None:
    from . import db
    db.ensure_database(db.settings().database_url)
    print("Applied:", ", ".join(db.migrate()) or "nothing new")


def seed(args) -> None:
    from . import db, sample
    from .sandbox import admin

    init(args)
    database = _database("demo-shop")
    with admin() as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone()
    if not exists:
        sample.create_database(database, args.orders)
    env, load = _register("demo-shop", database), sample.workload(args.orders)
    with db.connect() as conn:
        conn.execute("""INSERT INTO workloads (environment_id, name, events_gz, fingerprints, stats)
            VALUES (%s, 'synthetic shop traffic', %s, %s, %s) ON CONFLICT DO NOTHING""",
            (env, load.packed(), Jsonb(load.fingerprints), Jsonb(load.stats)))
    print("Demo environment is ready.")


def _pg_env(conninfo: str) -> dict[str, str]:
    """Environment for pg_dump and pg_restore. Keeps passwords out of the process list.

    Inherited PG* variables are dropped so a missing option can never point at another server.
    """
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    options = psycopg.pq.Conninfo.parse(conninfo.encode())
    return env | {"PGCONNECT_TIMEOUT": "10"} | {
        o.envvar.decode(): o.val.decode() for o in options if o.envvar and o.val}


def import_database(args) -> None:
    """Copy a database into the sandbox. The source connection string comes from SOURCE_DATABASE_URL."""
    from . import sandbox
    from .config import settings

    source = os.environ.get("SOURCE_DATABASE_URL") or sys.exit("Set SOURCE_DATABASE_URL.")
    database = _database(args.name)
    sandbox.prepare_cluster()
    with sandbox.admin() as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    try:
        dump = subprocess.Popen(["pg_dump", "-Fc", "--no-owner", "--no-acl", "--no-password"],
                                stdout=subprocess.PIPE, env=_pg_env(source))
        target = sandbox.make_conninfo(settings().sandbox_url, dbname=database)
        restore = subprocess.run(["pg_restore", "--no-owner", "--no-acl", "--exit-on-error", "--no-password",
                                  "-d", database], stdin=dump.stdout, env=_pg_env(target), check=False)
        dump.stdout.close()  # if the restore stopped early, let pg_dump stop too
        if dump.wait() or restore.returncode:
            sys.exit("Import failed: see the pg_dump or pg_restore message above.")
        sandbox.adopt(database)
        print("Environment id:", _register(args.name, database))
    except BaseException:
        with sandbox.admin() as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database)))
        raise


def check(args) -> None:
    """Submit a migration through the API, wait, and exit 1 unless it is safe."""
    token = os.environ.get("REHEARSAL_TOKEN") or sys.exit("Set REHEARSAL_TOKEN.")
    with httpx.Client(base_url=args.api, headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
        env = next((e for e in http.get("/environments").raise_for_status().json() if e["name"] == args.environment),
                   None) or sys.exit("Environment not found.")
        loads = [w for w in env["workloads"] if args.workload in (None, w["name"])]
        if len(loads) != 1:  # never guess which traffic a CI gate should use
            sys.exit("Choose one with --workload: " + (", ".join(w["name"] for w in env["workloads"]) or "none exist"))
        load = loads[0]
        made = http.post("/rehearsals", json={"environment_id": env["id"], "workload_id": load["id"],
                                              "title": Path(args.file).name, "sql": Path(args.file).read_text("utf-8"),
                                              "transaction": not args.no_transaction})
        if made.is_error:
            sys.exit(f"Rejected: {made.json()['detail']}")
        until = time.monotonic() + args.timeout
        while time.monotonic() < until:
            row = http.get(f"/rehearsals/{made.json()['id']}").raise_for_status().json()
            if row["status"] in ("done", "error"):
                print(f"Verdict: {row['verdict'] or row['error']}")
                for reason in (row["metrics"] or {}).get("reasons", []):
                    print(" -", reason)
                sys.exit(row["verdict"] != "safe")
            time.sleep(2)
        sys.exit("Timed out waiting for the rehearsal.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="rehearsal")
    commands = parser.add_subparsers(required=True)
    commands.add_parser("init", help="create the metadata schema").set_defaults(run=init)
    p = commands.add_parser("seed", help="create the demo database and workload")
    p.add_argument("--orders", type=int, default=300_000)
    p.set_defaults(run=seed)
    p = commands.add_parser("import", help="copy a database from SOURCE_DATABASE_URL")
    p.add_argument("name")
    p.set_defaults(run=import_database)
    p = commands.add_parser("check", help="rehearse a migration file; for CI")
    p.add_argument("file")
    p.add_argument("--environment", required=True)
    p.add_argument("--workload", help="needed when the environment has more than one")
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--no-transaction", action="store_true")
    p.add_argument("--timeout", type=int, default=600)
    p.set_defaults(run=check)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
