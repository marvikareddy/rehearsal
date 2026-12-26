# Demo video script (about 2 minutes)

| Time | Screen | Say |
|---|---|---|
| 0:00 | New rehearsal page | "This one-line migration adds a UUID column. It passes in CI. What would it do to live traffic?" |
| 0:12 | Click the UUID example, point at the estimate | "Before running anything, a small model trained on measured runs estimates the lock." |
| 0:22 | Start, watch the live chart | "Now it copies the database, replays about 150 queries a second, and runs the migration in the middle." |
| 0:42 | Verdict and charts | "Unsafe. Every connection was stuck behind one lock, and here is how long." |
| 0:55 | Click *Find a safer plan* (cut the wait) | "It builds a safer plan, checks it ends in the same schema and data, and rehearses that too." |
| 1:10 | Before and after | "Same result. Same traffic. The block is almost gone." |
| 1:25 | Steps, then Approve and Download | "A person approves, and gets a script to run." |
| 1:35 | Rename example result | "This one takes milliseconds, so timing looks perfect. But queries still use the old name, and it catches that." |
| 1:50 | README architecture | "PostgreSQL, Python, a Java replay engine using virtual threads, and Next.js. The AI proposes. The database decides." |

Record at 1280×800 or larger. Say on screen that the demo workload is synthetic.
