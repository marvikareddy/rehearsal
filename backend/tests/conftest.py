import os
import secrets

import pytest

os.environ["REHEARSAL_JWT_SECRET"] = "test-secret-that-is-at-least-32-characters"
BASE = os.environ.get("TEST_POSTGRES_URL", "postgresql://postgres@127.0.0.1:55432")
os.environ["REHEARSAL_DATABASE_URL"] = f"{BASE}/rh_test_{secrets.token_hex(3)}"
os.environ["REHEARSAL_SANDBOX_URL"] = f"{BASE}/postgres"
os.environ["REHEARSAL_MODELS"] = "[]"

from psycopg.types.json import Jsonb  # noqa: E402

from rehearsal import db, hazards, sample  # noqa: E402
from rehearsal.config import settings  # noqa: E402
from rehearsal.metrics import RunConfig  # noqa: E402
from rehearsal.plan import original  # noqa: E402
from rehearsal.sandbox import admin  # noqa: E402

ORDERS = 150_000


@pytest.fixture(scope="session")
def database():
    url = settings().database_url
    db.ensure_database(url)
    db.migrate()
    yield url
    with admin() as conn:
        conn.execute(f"DROP DATABASE {url.rsplit('/', 1)[1]} WITH (FORCE)")


@pytest.fixture
def clean(database):
    with db.connect() as conn:
        conn.execute("TRUNCATE users, audit_log, jobs, proposals, model_calls, timeline, rehearsals RESTART IDENTITY "
                     "CASCADE")


@pytest.fixture(scope="session")
def shop(database):
    """A demo template plus registered environment and workload."""
    name = f"rh_test_shop_{secrets.token_hex(3)}"
    sample.create_database(name, ORDERS)
    with admin(name) as conn:
        stats = hazards.catalog(conn)
    load = sample.workload(ORDERS, seconds=6)
    with db.connect() as conn:
        env = conn.execute("INSERT INTO environments (name, template_db, stats) VALUES ('shop', %s, %s) RETURNING id",
                           (name, Jsonb(stats))).fetchone()["id"]
        workload = conn.execute("""INSERT INTO workloads (environment_id, name, events_gz, fingerprints, stats)
            VALUES (%s, 'traffic', %s, %s, %s) RETURNING id""",
            (env, load.packed(), Jsonb(load.fingerprints), Jsonb(load.stats))).fetchone()["id"]
    yield {"environment": env, "workload": workload, "template": name, "stats": stats}
    with admin() as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def make(shop):
    def create(sql: str, transaction: bool = True, **config) -> int:
        plan = original(sql, transaction)
        values = {"warmup_s": 1, "baseline_s": 2, "after_s": 2} | config
        with db.connect() as conn:
            return conn.execute("""INSERT INTO rehearsals (environment_id, workload_id, title, plan, config, hazards)
                VALUES (%s, %s, 'test', %s, %s, %s) RETURNING id""",
                (shop["environment"], shop["workload"], Jsonb(plan.model_dump()),
                 Jsonb(RunConfig(**values).model_dump()),
                 Jsonb(hazards.analyse(plan, shop["stats"])))).fetchone()["id"]
    return create


def fetch(query: str, *args) -> dict:
    with db.connect() as conn:
        return conn.execute(query, args).fetchone()
