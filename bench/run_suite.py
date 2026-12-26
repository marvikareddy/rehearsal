"""Rehearse every case several times, search for safer plans, and compare detection with Squawk."""
import argparse
import json
import platform
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

from psycopg.types.json import Jsonb
from suite import CASES

from rehearsal import db, hazards, pipeline, sample
from rehearsal.metrics import RunConfig
from rehearsal.plan import Plan, original
from rehearsal.sandbox import admin

RESULTS = Path(__file__).parent / "results"
LIMIT_MS = 200


def environment(orders: int) -> tuple[int, int, dict]:
    db.ensure_database(db.settings().database_url)
    db.migrate()
    name = f"rh_env_bench_{orders}"
    with admin() as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
    if not exists:
        sample.create_database(name, orders)
    with admin(name) as conn:
        stats = hazards.catalog(conn)
    load = sample.workload(orders)
    with db.connect() as conn:
        env = conn.execute("""INSERT INTO environments (name, template_db, stats) VALUES (%s, %s, %s)
            ON CONFLICT (name) DO UPDATE SET stats = excluded.stats RETURNING id""",
            (name, name, Jsonb(stats))).fetchone()["id"]
        workload = conn.execute("""INSERT INTO workloads (environment_id, name, events_gz, fingerprints, stats)
            VALUES (%s, 'bench', %s, %s, %s) ON CONFLICT (environment_id, name)
            DO UPDATE SET stats = excluded.stats RETURNING id""",
            (env, load.packed(), Jsonb(load.fingerprints), Jsonb(load.stats))).fetchone()["id"]
    return env, workload, stats


def rehearse(env: int, workload: int, stats: dict, title: str, plan: Plan) -> tuple[int, dict]:
    with db.connect() as conn:
        rid = conn.execute("""INSERT INTO rehearsals (environment_id, workload_id, title, plan, config, hazards)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (env, workload, title, Jsonb(plan.model_dump()), Jsonb(RunConfig(max_block_ms=LIMIT_MS).model_dump()),
             Jsonb(hazards.analyse(plan, stats)))).fetchone()["id"]
    verdict, _ = pipeline.rehearse(rid)
    with db.connect() as conn:
        m = conn.execute("SELECT metrics FROM rehearsals WHERE id = %s", (rid,)).fetchone()["metrics"]
    return rid, {"verdict": verdict, "max_block_ms": m["max_block_ms"], "p99_during_ms": m["during"]["p99_ms"],
                 "migration_ms": m["migration_ms"], "broken": len(m["broken"]), "reasons": m["reasons"],
                 "replay_start_error_p99_ms": m["replay_start_error_p99_ms"]}


def squawk(sql: str) -> list[str]:
    """Rules fired, without style-only rules that make no claim about availability."""
    style = {"prefer-robust-stmts", "prefer-text-field", "prefer-bigint-over-int", "prefer-identity",
             "require-lock-timeout", "require-statement-timeout", "require-timeout-settings",
             "require-enum-value-ordering", "prefer-timestamp-tz", "prefer-timestamptz"}
    exe = shutil.which("squawk") or str(Path(sys.executable).with_name("squawk"))
    done = subprocess.run([exe, "--reporter", "json", "--pg-version", "17"], input=sql + ";", capture_output=True,
                          text=True, check=False)
    return sorted(set(re.findall(r'"rule_name":\s*"([^"]+)"', done.stdout)) - style)


def score(pairs: list[tuple[bool, bool]]) -> dict:
    tp = sum(a and b for a, b in pairs)
    fp = sum(b and not a for a, b in pairs)
    fn = sum(a and not b for a, b in pairs)
    return {"precision": round(tp / (tp + fp), 3) if tp + fp else None, "recall": round(tp / (tp + fn), 3),
            "true_positive": tp, "false_positive": fp, "false_negative": fn, "true_negative": len(pairs) - tp - fp - fn}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--orders", type=int, default=300_000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--resume", action="store_true", help="continue after an interruption")
    args = parser.parse_args()
    env, workload, stats = environment(args.orders)
    RESULTS.mkdir(exist_ok=True)
    partial = RESULTS / "suite.partial.json"
    rows = json.loads(partial.read_text()) if args.resume and partial.exists() else []
    done = {r["name"] for r in rows}
    for name, harmful, sql in CASES:
        if name in done:
            continue
        plan = original(sql, "CONCURRENTLY" not in sql)
        found = [rehearse(env, workload, stats, name, plan) for _ in range(args.repeats)]
        first, runs = found[0][0], [r for _, r in found]
        row = {"name": name, "harmful": harmful, "sql": sql, "runs": runs, "squawk": squawk(sql)}
        if runs[0]["verdict"] != "safe":
            row["rewrite"] = pipeline.improve(first, models=[])
            if row["rewrite"] == "verified":
                with db.connect() as conn:
                    safer = Plan.model_validate(conn.execute(
                        "SELECT plan FROM proposals WHERE rehearsal_id = %s AND state = 'verified'",
                        (first,)).fetchone()["plan"])
                # Fresh runs: the one that verified the plan was selected for passing.
                row["after"] = [rehearse(env, workload, stats, name + " (safer)", safer)[1]
                                for _ in range(args.repeats)]
        rows.append(row)
        partial.write_text(json.dumps(rows))
        print(name, harmful, [r["verdict"] for r in runs], [r["max_block_ms"] for r in runs], row["squawk"],
              row.get("rewrite"), [(a["verdict"], a["max_block_ms"]) for a in row.get("after", [])], flush=True)
    flagged = [r for r in rows if r["runs"][0]["verdict"] != "safe"]
    verified = [r for r in flagged if r.get("rewrite") == "verified"]
    summary = {
        "orders": args.orders, "limit_ms": LIMIT_MS, "repeats": args.repeats, "machine": platform.processor(),
        "rehearsal_per_run": score([(r["harmful"], x["verdict"] != "safe") for r in rows for x in r["runs"]]),
        "squawk": score([(r["harmful"], bool(r["squawk"])) for r in rows]),
        "cases_with_same_verdict_every_run": sum(len({x["verdict"] != "safe" for x in r["runs"]}) == 1 for r in rows),
        "flagged": len(flagged), "verified_rewrites_by_rules": len(verified),
        "median_longest_block_ms_before": verified and statistics.median(
            x["max_block_ms"] for r in verified for x in r["runs"]),
        "median_longest_block_ms_after": verified and statistics.median(
            x["max_block_ms"] for r in verified for x in r["after"]),
        "worst_block_ms_after": max((x["max_block_ms"] for r in verified for x in r["after"]), default=None),
        "safer_plan_runs": sum(len(r["after"]) for r in verified),
        "safer_plan_runs_safe": sum(x["verdict"] == "safe" for r in verified for x in r["after"]),
        "replay_start_error_p99_ms_median": statistics.median(
            x["replay_start_error_p99_ms"] for r in rows for x in r["runs"]),
    }
    (RESULTS / "suite.json").write_text(json.dumps({"summary": summary, "cases": rows}, indent=1) + "\n")
    partial.unlink()
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
