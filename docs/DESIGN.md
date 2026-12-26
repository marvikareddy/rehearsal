# Rehearsal: requirements and design

## Requirement
Given a PostgreSQL snapshot, a captured workload and a migration, answer with measurements:

1. How long would this migration block the application, and which statement is responsible?
2. Does it break queries the application still sends?
3. Is there a safer plan that ends in the same schema and data?

## Rules the design must keep
- **AI never decides.** Deterministic rules or a model propose a plan. Policy, equivalence and a second rehearsal decide.
- **Never run against production.** Migrations only run on disposable clones, as an unprivileged role.
- **A crash loses no job.** Jobs are leased; an expired lease makes the job available again.
- **No key required.** Without a model, the rule-based rewriter still works.

## Flow
```mermaid
sequenceDiagram
  participant U as User or CI
  participant A as API
  participant Q as Job queue (PostgreSQL)
  participant W as Worker
  participant C as Disposable clone
  participant E as Java replay engine
  U->>A: Submit migration
  A->>Q: Insert rehearsal and job in one transaction
  W->>Q: Lease job (SKIP LOCKED)
  W->>C: Create clone and restricted role
  W->>E: Start workload
  Note over C,E: Baseline window
  W->>C: Run migration while sampling locks
  Note over C,E: After window, detects broken queries
  W->>Q: Store metrics and verdict
  U->>A: Request safer plan
  W->>W: Propose, policy check, equivalence check
  W->>C: Rehearse candidate on a fresh clone
  U->>A: Approve or reject verified plan
```

## Main decisions
| Decision | Reason | Cost |
|---|---|---|
| Open-loop replay | Each query has an intended time. Latency counts from then, so a frozen database cannot hide its own delay | Queries burst after a block, as they do in practice |
| One virtual thread per captured session | Keeps transaction order; blocking JDBC stays simple | Connection count is limited by PostgreSQL |
| `pg_blocking_pids` sampling | Includes queue-ahead waits, which is how one waiting `ALTER` freezes reads | Blocks shorter than the sampling interval can be missed |
| PostgreSQL job queue | The job and the rehearsal row commit together; volume is low | Not suited to very high job rates |
| Typed plan instead of free SQL | Batched backfills and retries are explicit and can be validated | Fewer things can be expressed |
| Equivalence on idle clones | Live traffic makes two runs differ by timing alone | Does not prove behaviour under every interleaving |

## Verdict
- **failed**: the migration raised an error or hit the deadline.
- **unsafe**: a query was blocked longer than the limit, or a query class that worked before fails afterwards.
- **risky**: p99 latency rose past the ratio and absolute limits without a long block.
- **safe**: none of the above, *for this workload and data size*.
