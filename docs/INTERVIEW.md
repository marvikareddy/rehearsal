# Interview guide

Learn this in order: say the pitch, draw the flow, then explain one hard problem in depth.
If you used AI assistance to build this, say so when asked, and show that you can change any part of it.

## The 30-second pitch
"Database migrations pass in CI because CI has no traffic and little data. In production the same statement can
freeze the application. Rehearsal copies the database, replays captured queries at their original timing, runs the
migration in the middle, and measures who was blocked and by what. If it is unsafe, it proposes a safer plan, proves
that plan ends in the same schema and data, and rehearses it too. A person approves the result."

## Five ideas you must be able to explain

**1. Why a 10 ms statement can freeze an application.** `ALTER TABLE` needs an ACCESS EXCLUSIVE lock. If one long
query holds a weaker lock, the `ALTER` waits, and *every later query queues behind the `ALTER`*, even plain reads.
That is why the safe plans use a short `lock_timeout` with retries: leave the queue quickly and try again.

**2. Coordinated omission.** Suppose a client sends one query every 10 ms and the database freezes for 2 s. A client
that waits for each answer records *one* slow query. Real users would have sent 200. We give every query an intended
time and count latency from there, so all the waiting is visible. See `SessionRunner` and `Recorder`.

**3. The wait-for graph.** `pg_blocking_pids` says who each waiting session waits for. Query A may wait for B, which
waits for the migration. A graph search from A reaches the migration, so A's wait is blamed on it. The `seen` set
matters: deadlocks make cycles. See `locks.py`.

**4. Equivalence.** Both plans run on idle clones. We compare catalog definitions (columns, constraints, indexes,
triggers, functions, sequences) and data. For data, each column gets the sum of hash(value, primary key). Sums ignore
row order. Including the key catches values that moved to another row. Random columns such as UUIDs differ even
between two runs of the original, so we compare filled and distinct counts for those.

**5. Leases.** A worker claims a job with `FOR UPDATE SKIP LOCKED` and gets a token that expires. It renews the lease
while alive. If it dies, the lease expires and another worker claims the job with a new token. The old worker cannot
finish the job even if it wakes up, because its token no longer matches (a fencing token).

## Questions and answers

**Why this project?** Linters judge the text of a migration. They cannot know your table sizes or your traffic, so
they warn about harmless changes and miss some harmful ones. Measuring answers the actual question.

**Is it original?** The parts exist: Squawk lints, DBLab clones, Atlas released testing under defined traffic in
December 2026. What I combined is *captured* traffic, measurement, an automatic rewrite, and proof that the rewrite is
equivalent. I would not claim to be the first at any single part.

**Why Java for replay and Python for the rest?** Replay needs many blocking connections with accurate timing. Virtual
threads give one simple thread per session. Python has the real PostgreSQL parser (`pglast`) and good AI and numeric
libraries. They talk over stdin and stdout, so there is no network service to run or secure.

**Why not Kafka or Redis?** A rehearsal lasts about 15 seconds or more, so the queue sees a few jobs per minute.
PostgreSQL lets the rehearsal row and its job commit in one transaction, which removes a whole class of "saved but
never queued" bugs. I would add a broker when the queue itself becomes the bottleneck, and it is far from that.

**Where is the AI, honestly?** Three layers. Deterministic rules handle known patterns. A language model is asked only
when the rules fail; it returns a typed plan, and verifier output is fed back for the next attempt. A small regression
model predicts lock time from table size before the run. None of them decides anything: policy, equivalence and a second
rehearsal do.

**How do you stop a model from doing damage?** It returns data, not commands. The plan must match a strict schema, and
every statement is parsed and checked against an allow-list. It then runs on a disposable clone, as a role that cannot
read files, create roles, or connect to any other database. SQL comments are removed before prompting, because a
comment is an easy place to hide instructions. A person must approve.

**What if the model is down?** Each provider gets three tries for timeouts, 429s and 5xx, then the next provider is
used. Client errors such as 401 are not retried. If all fail, the job reports why. The rules never need a model.

**How accurate is the lock prediction?** See the README table, including where it is weak: for `NOT NULL` scans at an
unseen table size, the 90% interval covered fewer runs than it should. Conformal intervals assume new data resembles
the calibration data, and a larger table does not. The page says so when it extrapolates.

**What happens if a worker crashes mid-rehearsal?** The Java engine sees its input close and exits. The lease expires,
another worker restarts the rehearsal from the beginning on a new clone, and a sweeper removes the old clone. There is
a test that kills a real worker process.

**Why start over instead of resuming?** A half-finished rehearsal is not a valid measurement.

**How does it scale?** Add workers: claims never collide. The real limit is the sandbox server, because two rehearsals
on one machine disturb each other's timing. So scale out with one sandbox server per worker, and use copy-on-write
storage so clones of large databases take seconds instead of a full file copy.

**What changes at 10x users?** One sandbox per worker, an object store for workloads instead of `bytea`, a shared rate
limit (today it is per API process), and pushing timeline events instead of polling the table.

**Why JWT in an httpOnly cookie?** Scripts cannot read it, which limits XSS damage. Cookies bring CSRF risk, so there
is `SameSite=Lax` plus an Origin check. The role is read from the database on every request, so demoting someone works
immediately. The cost: a stolen token stays valid until it expires, because there is no revocation list.

**What was the hardest bug?** Rewriting a small table worked in the sandbox but a large one failed with "permission
denied for database". Large tables use *parallel* index workers, which open their own connection as the *current* role.
I had used `SET ROLE` to a shared owner that lacked CONNECT. Granting CONNECT would have let clones reach each other.
Instead, each clone's single-use role now owns its own objects.

**Tell me about a time testing changed your design.** A test of a "safer" plan failed now and then. It looked like noise,
but repeating it 8 times showed 2 runs over the limit. After a backfill, autovacuum often holds a lock that conflicts
with the final `ALTER`. The `ALTER` waited up to its 200 ms `lock_timeout`, and live queries queued behind it. The wait
itself was the outage. I cut it to 50 ms with more retries, and 12 of 12 runs passed with a worst block of 63 ms. I also
changed the benchmark to run every rewrite three more times, because the run that approves a plan is a lucky one by selection.

**What are the limits?**
- A pass means safe *for this traffic and this data size*, on this hardware.
- Lock samples are about 30 ms apart, so shorter blocks can be missed.
- Unique violations are not counted as broken queries, because looping a workload can cause them.
- Equivalence is tested on one dataset with no traffic. It is strong evidence, not a formal proof.
- Queries that depend on earlier results are replayed with the captured values.

**What did you reject?** Formal lock modelling (needs PostgreSQL's internals re-implemented), one transaction with
rollback instead of clones (rollback cannot undo sequences and holds the locks you are trying to measure), and letting
the model output free SQL (backfills and retries could not be validated).

## Scenario practice
1. *"The verdict was safe but production still froze. Why?"* Different data size, a long-running report not in the
   capture, a block shorter than the sampling interval, slower disks, or autovacuum holding a lock.
2. *"The rewrite passed equivalence but failed under traffic."* New rows arrived during the backfill without a trigger
   or default. That is why there is a second rehearsal.
3. *"Two people approve and decline at the same moment."* The update only matches rows still in `verified`. One wins,
   the other gets a 409.
4. *"Add MySQL support."* Keep the queue, verdict and UI. Replace the parser, clone, lock queries, catalog queries and
   rules. The engine only needs another JDBC driver.
5. *"A customer's database is 2 TB."* File copies are too slow. Use ZFS or cloud snapshots, or rehearse at several
   smaller sizes and extrapolate, stating the uncertainty.

## Code to know by heart
`pipeline.rehearse`, `locks.blocked_by`, `equivalence.checksums`, `jobs.claim`, `SessionRunner.run`.
Practise: change the sampler interval, add a new hazard and its rule, and explain each test in `test_integration.py`.
