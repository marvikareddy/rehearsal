import pytest
from conftest import fetch
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from rehearsal import api, db

pytestmark = pytest.mark.integration
PASSWORD = "correct horse battery"


@pytest.fixture
def client(clean, shop):
    api.login_limit.hits.clear()
    api.submit_limit.hits.clear()
    with TestClient(api.app) as c:
        yield c


def account(client, email, role=None):
    token = client.post("/auth/register", json={"email": email, "password": PASSWORD}).json()["token"]
    client.cookies.clear()
    if role:
        with db.connect() as conn:
            conn.execute("UPDATE users SET role = %s WHERE email = %s", (role, email))
    return {"Authorization": f"Bearer {token}"}


def body(shop, sql="CREATE INDEX i ON orders (status)", **extra):
    return {"environment_id": shop["environment"], "workload_id": shop["workload"], "title": "t", "sql": sql} | extra


def test_first_user_is_admin_and_later_users_are_viewers(client, shop):
    admin, viewer = account(client, "a@x.io"), account(client, "b@x.io")
    assert client.get("/me", headers=admin).json()["role"] == "admin"
    assert client.get("/me", headers=viewer).json()["role"] == "viewer"
    assert client.post("/rehearsals", json=body(shop), headers=viewer).status_code == 403
    assert client.get("/audit", headers=viewer).status_code == 403
    uid = client.get("/me", headers=viewer).json()["id"]
    assert client.patch(f"/users/{uid}", json={"role": "engineer"}, headers=admin).status_code == 200
    assert client.post("/rehearsals", json=body(shop), headers=viewer).status_code == 202  # no new token needed


@pytest.mark.parametrize("path", ["/me", "/environments", "/rehearsals", "/rehearsals/1", "/audit", "/users"])
def test_reads_need_a_session(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer forged.token.here"}).status_code == 401


def test_login_errors_do_not_reveal_accounts_and_are_limited(client):
    account(client, "a@x.io")
    wrong = [client.post("/auth/login", json={"email": e, "password": "wrong password"}) for e in ("a@x.io", "no@x.io")]
    assert [r.status_code for r in wrong] == [401, 401] and wrong[0].json() == wrong[1].json()
    codes = [client.post("/auth/login", json={"email": "a@x.io", "password": "wrong password"}).status_code
             for _ in range(10)]
    assert codes[-1] == 429


def test_cookie_requests_from_other_sites_are_refused(client):
    account(client, "a@x.io")
    client.post("/auth/login", json={"email": "a@x.io", "password": PASSWORD})
    assert client.get("/me").status_code == 200
    assert client.post("/rehearsals", json={}, headers={"Origin": "https://evil.example"}).status_code == 403


def test_submission_validates_and_queues_one_job(client, shop):
    who = account(client, "a@x.io")
    assert client.post("/rehearsals", json=body(shop, "DROP DATABASE x"), headers=who).status_code == 422
    assert client.post("/rehearsals", json=body(shop, workload_id=999), headers=who).status_code == 404
    assert fetch("SELECT count(*) AS n FROM jobs")["n"] == 0
    for _ in range(3):
        assert client.post("/rehearsals", json=body(shop), headers=who).status_code == 202
    assert client.post("/rehearsals", json=body(shop), headers=who).status_code == 429
    assert fetch("SELECT count(*) AS n FROM jobs")["n"] == 3
    row = client.get("/rehearsals/1", headers=who).json()
    assert row["hazards"][0]["rule"] == "index-blocks-writes" and row["job"]["state"] == "ready"
    assert "events_gz" not in row
    assert [r["id"] for r in client.get("/rehearsals?before=3", headers=who).json()] == [2, 1]


def test_analyse_runs_nothing(client, shop):
    out = client.post("/analyse", json=body(shop), headers=account(client, "a@x.io")).json()
    assert out["prediction"]["low_ms"] < out["prediction"]["ms"] < out["prediction"]["high_ms"]


def test_only_verified_plans_can_be_approved_once(client, shop, make):
    who, rid = account(client, "a@x.io"), make("SELECT 1")
    with db.connect() as conn:
        conn.execute("""INSERT INTO proposals (rehearsal_id, attempt, origin, plan, rationale, state) VALUES
            (%(r)s, 1, 'rules', %(p)s, '', 'unsafe'), (%(r)s, 2, 'rules', %(p)s, '', 'verified')""",
            {"r": rid, "p": Jsonb({"steps": [{"kind": "sql", "statements": ["SELECT 1"]}]})})
    assert client.post("/proposals/1/decision", json={"approve": True}, headers=who).status_code == 409
    assert client.get("/proposals/2/script", headers=who).status_code == 409
    assert client.post("/proposals/2/decision", json={"approve": True}, headers=who).status_code == 200
    assert client.post("/proposals/2/decision", json={"approve": False}, headers=who).status_code == 409
    assert "SELECT 1;" in client.get("/proposals/2/script", headers=who).text
    assert client.get("/audit", headers=who).json()[0]["action"] == "approve_plan"


def test_improve_needs_a_finished_unsafe_rehearsal(client, make):
    who, rid = account(client, "a@x.io"), make("SELECT 1")
    assert client.post(f"/rehearsals/{rid}/improve", headers=who).status_code == 409
    with db.connect() as conn:
        conn.execute("UPDATE rehearsals SET status = 'done', verdict = 'unsafe'")
    assert client.post(f"/rehearsals/{rid}/improve", headers=who).status_code == 202
    assert client.post(f"/rehearsals/{rid}/improve", headers=who).status_code == 409


def test_live_stream_resumes_and_needs_a_session(client, make):
    who, rid = account(client, "a@x.io"), make("SELECT 1")
    with db.connect() as conn:
        for seq in (1, 2, 3):
            conn.execute("INSERT INTO timeline VALUES (%s, %s, 'phase', '{}')", (rid, seq))
        conn.execute("UPDATE rehearsals SET status = 'done'")
    with client.websocket_connect(f"/rehearsals/{rid}/live?after=1", headers=who) as ws:
        assert [ws.receive_json()["seq"] for _ in range(2)] == [2, 3]
    with pytest.raises(Exception), client.websocket_connect(f"/rehearsals/{rid}/live"):  # noqa: B017
        pass


def test_upload_and_health(client, shop):
    from pathlib import Path
    who = account(client, "a@x.io")
    log = Path(__file__).with_name("fixtures").joinpath("postgres17.jsonlog").read_bytes()
    url = f"/environments/{shop['environment']}/workloads?name=real&database=capfix"
    assert client.post(url, content=log, headers=who).json()["stats"]["events"] > 5
    assert client.post(url, content=log, headers=who).status_code == 409
    assert client.post(url.replace("real", "x"), content=b"junk", headers=who).status_code == 422
    assert client.get("/readyz").json() == {"ok": True}
    assert "rehearsal_http_seconds" in client.get("/metrics").text
