# Rehearsal

**Find out what a PostgreSQL migration does to live traffic, before it does it.**

A migration that passes CI can still freeze production, because CI has little data and no traffic. Rehearsal copies
the database, replays captured queries at their original timing, and runs the migration in the middle. It reports which
queries were blocked, for how long, and which ones broke. If the migration is unsafe, it builds a safer plan, checks
that the plan ends in the same schema and data, and rehearses that plan too. A person approves the result.

![The original migration blocks every connection for 2.1 seconds; the safer plan shows no blocking](docs/images/before-after.jpg)

*Real output. Demo database with 300,000 orders and synthetic traffic at 153 queries per second.*

## Measured results

20 migrations, three runs each, on a laptop (Ryzen 5 5500U, PostgreSQL 17, everything on one machine).
A block over 200 ms or a query that stops working counts as harmful.

| | Rehearsal (60 runs) | Squawk 2.77 linter (20 files) |
|---|---|---|
| Harmful migrations flagged | 33 of 33 | 9 of 11 |
| Harmless migrations flagged by mistake | 0 of 27 | 4 of 9 |

- **Safer plans:** 7 of the 11 harmful migrations got a verified rewrite. I then ran each rewrite three
  more times: all 21 runs were safe. The median longest block went from 1,221 ms to none detected (locks are sampled about
  every 30 ms), and the worst was 63 ms. The other four rename or drop something in use, or add a rule that live
  writes break, so no plan with the same end result can fix them.
- **An earlier full run had one false alarm in 27:** a real deadlock between a `NOT VALID` foreign key and the traffic. It is
  kept in [suite-previous.json](bench/results/suite-previous.json). Verdicts near the limit can vary between runs.
- **Replay engine:** reached 15,845 of 16,000 target queries/s over 32 connections. Queries started within 5.9 ms of
  their scheduled time at p99 (2.3 ms at 8,000/s).
- **Capture:** all 1,527 statements were recovered from PostgreSQL's log, with 4.1 ms spacing error at p99.
- **API:** 6.6 to 11.4 ms median and 8.7 to 24.5 ms p99 with one client. With eight clients, one process served 82 to
  113 requests/s; p99 was 62 to 93 ms, except the list endpoint at 541 ms.

**Read these numbers with care.** I wrote and labelled the 20 cases, the traffic is synthetic, and a linter sees only
the SQL file while Rehearsal sees the data and the traffic. Lint rules about style and timeouts were left out. The suite
shows the approach works on these cases. It does not measure accuracy on your migrations.

<details><summary>Lock time estimate shown before a run</summary>

A ridge regression trained on measured runs up to a smaller size, tested on an unseen 800,000-row table (9 runs each).
Error factor 1.18 means the typical estimate was off by 18%. The baseline predicts the training median.

| Operation | Median error factor | Baseline | Runs inside the 90% interval |
|---|---|---|---|
| Create index | 1.18 | 4.52 | 100% |
| Table rewrite | 1.10 | 7.88 | 100% |
| Update all rows | 1.16 | 8.51 | 89% |
| Validate foreign key | 1.47 | 6.01 | 100% |
| Scan for NOT NULL | 1.32 | 5.87 | **67%** |

The last interval is too narrow. The estimate is only a hint and never affects the verdict.
</details>

## How it works

```mermaid
flowchart LR
  U[Browser or CI] --> P[Caddy] --> W[Next.js dashboard]
  P --> A[FastAPI]
  A --> M[(PostgreSQL: results and job queue)]
  K[Worker] -- leases jobs --> M
  K -- creates and drops --> S[(Sandbox PostgreSQL: disposable copies)]
  K --> E[Java replay engine]
  E -- captured queries, original timing --> S
  K -- migration + lock sampling --> S
  K -. only when rules find no plan .-> L[Language model]
```

| Feature | How |
|---|---|
| Honest latency | Every query has a scheduled time and latency counts from it, so a frozen database cannot hide its own delay |
| Blame | Walks PostgreSQL's wait-for graph, including queries stuck behind a *waiting* `ALTER` |
| Safer plans | Known patterns first. If none fits, a language model proposes a typed plan and gets the checker's feedback |
| Proof of equivalence | Compares catalog definitions and per-column checksums of both results |
| AI cannot decide | Allow-listed SQL, disposable copy, unprivileged role, second rehearsal, human approval |
| Crash safety | Jobs are leased. A test kills a real worker and checks that another finishes the job |
| Access | Viewer, engineer and admin roles, audit log, rate limits |

More detail: [design](docs/DESIGN.md) · [API (OpenAPI)](docs/openapi.json), or `/docs` on a running API ·
[interview guide](docs/INTERVIEW.md) · [demo script](docs/DEMO.md)

## Run it

### Without Docker
Needs Python 3.13, Java 21+, Maven, Node 22, the PostgreSQL 17 client tools on your `PATH`, and a **spare** PostgreSQL 17
server you can use as superuser. Rehearsal creates and drops databases on it, so never use a production server.

```powershell
# 1. Replay engine
cd engine; mvn package; cd ..

# 2. Backend
cd backend
python -m venv .venv; .venv\Scripts\Activate.ps1      # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```
Create `backend/.env`:
```ini
REHEARSAL_JWT_SECRET=<at least 32 random characters>
REHEARSAL_DATABASE_URL=postgresql://postgres:<password>@127.0.0.1:5432/rehearsal
REHEARSAL_SANDBOX_URL=postgresql://postgres:<password>@127.0.0.1:5432/postgres
```
Then use three terminals:
```powershell
cd backend; .venv\Scripts\Activate.ps1; rehearsal seed; uvicorn rehearsal.api:app --port 8000
```
```powershell
cd backend; .venv\Scripts\Activate.ps1; python -m rehearsal.worker
```
```powershell
cd web; npm ci; $env:NEXT_PUBLIC_WS_BASE="ws://localhost:8000"; npm run dev
```
Open http://localhost:3000 and create an account. **The first account becomes the admin.** Later ones can only view.

### With Docker
```powershell
Copy-Item .env.example .env      # then fill in the two secrets
docker compose up -d --build     # http://localhost:8080
docker compose --profile monitoring up -d   # adds Prometheus, Grafana (:3001) and Jaeger (:16686)
```
The first build took about 5 minutes on the test laptop. The sandbox container has no internet access and cannot reach the results
database. For traces in Jaeger, set `REHEARSAL_OTLP_ENDPOINT` as shown in `.env.example`.

> **Status:** the full stack, including monitoring, was built and tested with Docker 29 on Windows. GitHub Actions runs the
> tests and builds the full stack on every push. The Terraform files have not been run yet.

### Your own database and traffic
```powershell
$env:SOURCE_DATABASE_URL="postgresql://..."; rehearsal import my-app
```
Capture traffic with `log_destination = 'jsonlog'` and `log_min_duration_statement = 0`, then upload the file with
`POST /environments/{id}/workloads`. Emails, phone numbers and similar values are replaced with stable fake ones, but
pattern matching can miss things, so treat captures as sensitive. Statement logging costs disk and speed, so keep the capture short.

### In CI
```powershell
$env:REHEARSAL_TOKEN="..."; rehearsal check migrations/042.sql --environment my-app --workload peak   # exits 1 unless safe
```

### Optional language model
Set `REHEARSAL_MODELS` to any OpenAI-compatible endpoint, local or hosted (examples in [.env.example](.env.example)).
Table definitions and the migration are sent to it. Rows are not.
> **Status:** tested against a scripted stand-in server covering bad plans, feedback and outages. Not yet tested with a real model.

## Test and reproduce
```powershell
cd backend; $env:TEST_POSTGRES_URL="postgresql://postgres:<password>@127.0.0.1:5432"; pytest --cov=rehearsal
cd web; npm test; npm run build
cd bench; python run_suite.py; python engine.py; python api.py; python train_predictor.py
```
Raw results are in [bench/results](bench/results). The suite takes about 45 minutes. Close other programs first.

## Limits
- "Safe" means safe for this traffic, data size and hardware. Capture busy periods and long reports.
- Blocks shorter than the sampling interval (about 30 ms) can be missed.
- Equivalence is checked on one dataset. That is strong evidence, not a proof.
- Copies are full file copies. Databases of hundreds of GB need copy-on-write storage, which is not built.
- One rehearsal at a time per sandbox server, because two would disturb each other's timing.
- Clones hide data from other clones, not from the server's administrator.

## Related work
[Squawk](https://squawkhq.com) lints migrations, [Database Lab](https://postgres.ai) makes thin clones and
[Atlas](https://atlasgo.io) manages and tests schema changes. Rehearsal combines captured traffic, measured blame and
rewrites that are checked by a second rehearsal.

MIT licensed.
