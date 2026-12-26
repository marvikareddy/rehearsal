"""HTTP and WebSocket API."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from . import auth, capture, db, hazards, jobs, predictor, telemetry
from .config import settings
from .metrics import RunConfig
from .plan import Plan, PolicyError, original, to_script

log = logging.getLogger("api")
MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_ACTIVE = 3
login_limit, submit_limit = auth.RateLimit(10, 60), auth.RateLimit(30, 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    telemetry.setup("rehearsal-api")
    await run_in_threadpool(db.migrate)
    with ConnectionPool(settings().database_url, min_size=1, max_size=10, kwargs={"row_factory": dict_row}) as pool:
        app.state.pool = pool
        yield


app = FastAPI(title="Rehearsal API", version="0.1.0", lifespan=lifespan,
              description="Rehearse PostgreSQL migrations against captured traffic.")
app.add_middleware(CORSMiddleware, allow_origins=settings().cors_origins, allow_credentials=True,
                   allow_methods=["*"], allow_headers=["content-type", "authorization"])


@app.middleware("http")
async def guard(request: Request, call_next):
    """Origin check for cookie sessions (CSRF), security headers, and latency metrics."""
    origin = request.headers.get("origin")
    if (request.method not in ("GET", "HEAD", "OPTIONS") and auth.COOKIE in request.cookies
            and origin and origin not in settings().cors_origins):
        return JSONResponse({"detail": "Origin not allowed."}, 403)
    begun = time.perf_counter()
    with telemetry.tracer.start_as_current_span(f"{request.method} {request.url.path}"):
        response = await call_next(request)
    route = getattr(request.scope.get("route"), "path", "unmatched")
    telemetry.REQUESTS.labels(request.method, route, response.status_code).observe(time.perf_counter() - begun)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(PolicyError)
async def policy_error(_: Request, e: PolicyError):
    return JSONResponse({"detail": str(e)}, 422)


def connection(request: Request):
    with request.app.state.pool.connection() as conn:
        yield conn


Conn = Annotated[psycopg.Connection, Depends(connection)]


def audit(conn: Conn, user: dict, action: str, target: str, **detail) -> None:
    conn.execute("INSERT INTO audit_log (user_id, action, target, detail) VALUES (%s, %s, %s, %s)",
                 (user["id"], action, target, Jsonb(detail)))


def found(row: dict | None, what: str) -> dict:
    if not row:
        raise HTTPException(404, f"{what} not found.")
    return row


class Credentials(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    password: str = Field(min_length=10, max_length=200)


class Draft(BaseModel):
    environment_id: int
    sql: str = Field(min_length=1, max_length=100_000)
    transaction: bool = True


class Submission(Draft):
    workload_id: int
    title: str = Field(min_length=1, max_length=200)
    config: RunConfig = RunConfig()


class Decision(BaseModel):
    approve: bool


class RoleChange(BaseModel):
    role: Literal["viewer", "engineer", "admin"]


def sign_in(response: Response, user: dict) -> dict:
    token = auth.issue(user["id"])
    secure = all(o.startswith("https://") for o in settings().cors_origins)
    response.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax", secure=secure,
                        max_age=settings().token_minutes * 60)
    return {"user": {k: user[k] for k in ("id", "email", "role")}, "token": token}


@app.post("/auth/register", status_code=201, dependencies=[Depends(login_limit)])
def register(body: Credentials, response: Response, conn: Conn):
    if not settings().allow_signup:
        raise HTTPException(403, "Sign-up is turned off.")
    conn.execute("SELECT pg_advisory_xact_lock(727276)")  # so only one account can be the first
    role = "viewer" if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() else "admin"
    try:
        user = conn.execute("INSERT INTO users (email, password_hash, role) VALUES (%s, %s, %s) RETURNING *",
                            (body.email, auth.hasher.hash(body.password), role)).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "That email is already registered.") from None
    audit(conn, user, "register", f"user:{user['id']}", role=role)
    return sign_in(response, user)


@app.post("/auth/login", dependencies=[Depends(login_limit)])
def login(body: Credentials, response: Response, conn: Conn):
    user = conn.execute("SELECT * FROM users WHERE lower(email) = lower(%s)", (body.email,)).fetchone()
    if not auth.verify(body.password, user and user["password_hash"]):
        raise HTTPException(401, "Email or password is incorrect.")
    return sign_in(response, user)


@app.post("/auth/logout", status_code=204)
def logout(response: Response):
    response.delete_cookie(auth.COOKIE)


@app.get("/me")
def me(user: dict = auth.require("viewer")):
    return user


@app.get("/users")
def users(conn: Conn, user: dict = auth.require("admin")):
    return conn.execute("SELECT id, email, role, created_at FROM users ORDER BY id").fetchall()


@app.patch("/users/{user_id}")
def change_role(user_id: int, body: RoleChange, conn: Conn, user: dict = auth.require("admin")):
    if user_id == user["id"]:
        raise HTTPException(409, "You cannot change your own role.")
    row = found(conn.execute("UPDATE users SET role = %s WHERE id = %s RETURNING id, email, role",
                             (body.role, user_id)).fetchone(), "User")
    audit(conn, user, "change_role", f"user:{user_id}", role=body.role)
    return row


@app.get("/audit")
def audit_entries(conn: Conn, user: dict = auth.require("admin"), limit: int = Query(100, ge=1, le=500)):
    return conn.execute("""SELECT a.*, u.email FROM audit_log a LEFT JOIN users u ON u.id = a.user_id
                           ORDER BY a.id DESC LIMIT %s""", (limit,)).fetchall()


@app.get("/environments")
def environments(conn: Conn, user: dict = auth.require("viewer")):
    rows = conn.execute("SELECT id, name, stats, created_at FROM environments ORDER BY name").fetchall()
    loads = conn.execute("SELECT id, environment_id, name, stats, fingerprints FROM workloads ORDER BY id").fetchall()
    return [r | {"workloads": [w for w in loads if w["environment_id"] == r["id"]]} for r in rows]


@app.post("/environments/{environment_id}/workloads", status_code=201)
async def upload_workload(environment_id: int, request: Request, name: str = Query(min_length=1, max_length=100),
                          database: str | None = None, user: dict = auth.require("engineer")):
    """Upload a PostgreSQL jsonlog file as the request body. Emails and phone numbers are pseudonymised."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_LOG_BYTES:
            raise HTTPException(413, "The log is larger than 64 MB.")

    def store() -> dict:
        load = capture.parse_jsonlog(bytes(body).decode("utf-8", "replace").splitlines(), database)
        with request.app.state.pool.connection() as conn:
            row = conn.execute("""INSERT INTO workloads (environment_id, name, events_gz, fingerprints, stats)
                VALUES (%s, %s, %s, %s, %s) RETURNING id, name, stats""",
                (environment_id, name, load.packed(), Jsonb(load.fingerprints), Jsonb(load.stats))).fetchone()
            audit(conn, user, "upload_workload", f"workload:{row['id']}", events=load.stats["events"])
            return row

    try:
        return await run_in_threadpool(store)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "A workload with that name exists.") from None
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(404, "Environment not found.") from None


def prepare(conn: Conn, draft: Draft) -> tuple[Plan, list[dict], dict | None]:
    env = found(conn.execute("SELECT stats FROM environments WHERE id = %s", (draft.environment_id,)).fetchone(),
                "Environment")
    plan = original(draft.sql, draft.transaction)
    risks = hazards.analyse(plan, env["stats"])
    return plan, risks, predictor.for_hazards(risks, env["stats"])


@app.post("/analyse")
def analyse(body: Draft, conn: Conn, user: dict = auth.require("viewer")):
    """Instant static analysis and lock estimate. Runs nothing."""
    plan, risks, prediction = prepare(conn, body)
    return {"statements": len(plan.steps[0].statements), "hazards": risks, "prediction": prediction}


@app.post("/rehearsals", status_code=202, dependencies=[Depends(submit_limit)])
def submit(body: Submission, conn: Conn, user: dict = auth.require("engineer")):
    plan, risks, prediction = prepare(conn, body)
    if not conn.execute("SELECT 1 FROM workloads WHERE id = %s AND environment_id = %s",
                        (body.workload_id, body.environment_id)).fetchone():
        raise HTTPException(404, "Workload not found in this environment.")
    conn.execute("SELECT pg_advisory_xact_lock(727277, %s)", (user["id"],))
    active = conn.execute("""SELECT count(*) AS n FROM rehearsals WHERE created_by = %s AND parent_id IS NULL
                             AND status IN ('queued', 'running')""", (user["id"],)).fetchone()["n"]
    if active >= MAX_ACTIVE:
        raise HTTPException(429, f"You already have {MAX_ACTIVE} rehearsals in progress.")
    row = conn.execute("""INSERT INTO rehearsals (environment_id, workload_id, title, plan, config, hazards,
        prediction, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (body.environment_id, body.workload_id, body.title, Jsonb(plan.model_dump()),
         Jsonb(body.config.model_dump()), Jsonb(risks), prediction and Jsonb(prediction), user["id"])).fetchone()
    jobs.enqueue(conn, "rehearse", row["id"])
    audit(conn, user, "submit_rehearsal", f"rehearsal:{row['id']}")
    return row


@app.get("/rehearsals")
def list_rehearsals(conn: Conn, user: dict = auth.require("viewer"), before: int | None = None,
                    limit: int = Query(25, ge=1, le=100)):
    return conn.execute("""SELECT r.id, r.title, r.status, r.phase, r.verdict, r.created_at, r.error,
          e.name AS environment, (r.metrics->>'max_block_ms')::float AS max_block_ms,
          EXISTS (SELECT 1 FROM proposals p WHERE p.rehearsal_id = r.id
                  AND p.state IN ('verified', 'approved')) AS has_safe_plan
        FROM rehearsals r JOIN environments e ON e.id = r.environment_id
        WHERE r.parent_id IS NULL AND (%(before)s::bigint IS NULL OR r.id < %(before)s)
        ORDER BY r.id DESC LIMIT %(limit)s""", {"before": before, "limit": limit}).fetchall()


@app.get("/rehearsals/{rehearsal_id}")
def get_rehearsal(rehearsal_id: int, conn: Conn, user: dict = auth.require("viewer")):
    row = found(conn.execute("""SELECT r.*, e.name AS environment, w.name AS workload, w.stats AS workload_stats
        FROM rehearsals r JOIN environments e ON e.id = r.environment_id JOIN workloads w ON w.id = r.workload_id
        WHERE r.id = %s""", (rehearsal_id,)).fetchone(), "Rehearsal")
    row["proposals"] = conn.execute("""SELECT p.*, c.metrics, c.verdict, c.status AS candidate_status,
        c.phase AS candidate_phase FROM proposals p LEFT JOIN rehearsals c ON c.id = p.candidate_id
        WHERE p.rehearsal_id = %s ORDER BY p.attempt""", (rehearsal_id,)).fetchall()
    row["job"] = conn.execute("""SELECT kind, state, attempts, last_error FROM jobs WHERE rehearsal_id = %s
                                 ORDER BY id DESC LIMIT 1""", (rehearsal_id,)).fetchone()
    row["model_usage"] = conn.execute("""SELECT count(*) AS calls, coalesce(sum(input_tokens), 0) AS input_tokens,
        coalesce(sum(output_tokens), 0) AS output_tokens, sum(cost_usd) AS cost_usd FROM model_calls
        WHERE rehearsal_id = %s""", (rehearsal_id,)).fetchone()
    return row


@app.post("/rehearsals/{rehearsal_id}/improve", status_code=202, dependencies=[Depends(submit_limit)])
def improve(rehearsal_id: int, conn: Conn, user: dict = auth.require("engineer")):
    row = found(conn.execute("SELECT status, verdict, parent_id FROM rehearsals WHERE id = %s",
                             (rehearsal_id,)).fetchone(), "Rehearsal")
    if row["parent_id"] or row["status"] != "done" or row["verdict"] == "safe":
        raise HTTPException(409, "A safer plan can be requested for a finished rehearsal that was not safe.")
    try:
        job = jobs.enqueue(conn, "improve", rehearsal_id)
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "A search is already running.") from None
    audit(conn, user, "request_plan", f"rehearsal:{rehearsal_id}")
    return {"job": job}


@app.post("/proposals/{proposal_id}/decision")
def decide(proposal_id: int, body: Decision, conn: Conn, user: dict = auth.require("engineer")):
    # The state condition makes this safe if two people decide at once.
    row = conn.execute("""UPDATE proposals SET state = %s, decided_by = %s, decided_at = now()
        WHERE id = %s AND state = 'verified' RETURNING id, state""",
        ("approved" if body.approve else "declined", user["id"], proposal_id)).fetchone()
    if not row:
        found(conn.execute("SELECT 1 AS x FROM proposals WHERE id = %s", (proposal_id,)).fetchone(), "Proposal")
        raise HTTPException(409, "Only a verified plan that is still undecided can be approved or declined.")
    audit(conn, user, "approve_plan" if body.approve else "decline_plan", f"proposal:{proposal_id}")
    return row


@app.get("/proposals/{proposal_id}/script", response_class=PlainTextResponse)
def script(proposal_id: int, conn: Conn, user: dict = auth.require("viewer")):
    row = found(conn.execute("SELECT plan, state FROM proposals WHERE id = %s", (proposal_id,)).fetchone(), "Proposal")
    if row["state"] != "approved":
        raise HTTPException(409, "Approve the plan before exporting it.")
    return to_script(Plan.model_validate(row["plan"]))


@app.websocket("/rehearsals/{rehearsal_id}/live")
async def live(socket: WebSocket, rehearsal_id: int, after: int = 0):
    """Streams timeline events. Reconnect with ?after=<last seq> to resume without gaps."""
    origin = socket.headers.get("origin")
    user = await run_in_threadpool(auth.user_from, socket)
    if not user or (origin and origin not in settings().cors_origins):
        await socket.close(4401)
        return
    await socket.accept()

    def poll(last: int) -> tuple[list[dict], bool]:
        with socket.app.state.pool.connection() as conn:
            rows = conn.execute("""SELECT seq, kind, data FROM timeline WHERE rehearsal_id = %s AND seq > %s
                                   ORDER BY seq LIMIT 500""", (rehearsal_id, last)).fetchall()
            state = conn.execute("SELECT status FROM rehearsals WHERE id = %s", (rehearsal_id,)).fetchone()
            return rows, not state or state["status"] in ("done", "error")

    try:
        while True:
            rows, finished = await run_in_threadpool(poll, after)
            for row in rows:
                await socket.send_json(row)
                after = row["seq"]
            if finished and not rows:
                await socket.close()
                return
            await asyncio.sleep(0.25)
    except (WebSocketDisconnect, RuntimeError):
        return  # the browser left


@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/readyz")
def ready(conn: Conn):
    conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/metrics", include_in_schema=False)
def metrics(conn: Conn):
    telemetry.QUEUE.set(conn.execute("SELECT count(*) AS n FROM jobs WHERE state IN ('ready', 'leased')")
                        .fetchone()["n"])
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
