# Resume and GitHub text

**Title:** Rehearsal: PostgreSQL Migration Safety Platform

**Stack line:** Python, FastAPI, PostgreSQL, Java 21, Next.js, TypeScript, Docker, Prometheus, Grafana

**Bullets**
- Built a platform that replays captured SQL traffic against a disposable PostgreSQL copy while a migration runs; flagged
  all 11 harmful migrations in a self-built 20-case benchmark, versus 9 for a static linter, with 1 false alarm across 54 runs of harmless ones.
- Designed a rewrite engine that verifies each plan through schema and data equivalence and a second rehearsal, cutting
  worst-case query blocking from over 4 s to 63 ms across the 7 cases it could fix (21 repeat runs).
- Engineered a Java virtual-thread replay engine sustaining 15,800+ queries/s with p99 start error under 6 ms, plus a
  lease-based PostgreSQL job queue tested by killing a live worker.

Every number comes from `bench/results`. Rerun the suite on your own machine and use your own figures.
The Docker Compose stack has been built and tested. GitHub Actions tests every push, so "CI" is fair; nothing deploys automatically, so do not write "CD". Do not add "AWS" or "Terraform" until you have run them, and do not claim results from a language model until
you have tested one.

**GitHub description:** Rehearse PostgreSQL migrations against replayed production traffic. Measures who gets blocked, then builds and verifies a safer plan.

**Topics:** `postgresql` `database-migrations` `load-testing` `fastapi` `java-virtual-threads` `nextjs` `llm`
