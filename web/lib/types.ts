export type Verdict = "safe" | "risky" | "unsafe" | "failed";
export type User = { id: number; email: string; role: "viewer" | "engineer" | "admin" };
export type Workload = { id: number; name: string; stats: { events: number; sessions: number; per_second: number; synthetic?: boolean } };
export type Environment = {
  id: number; name: string; workloads: Workload[];
  stats: { tables: Record<string, { rows: number; bytes: number }> };
};
export type Hazard = { step: number; statement: number; rule: string; table: string | null; rows: number; message: string };
export type Prediction = { ms: number; low_ms: number; high_ms: number; extrapolated: boolean; rule: string; table: string };
export type SqlStep = { kind: "sql"; statements: string[]; transaction: boolean; lock_timeout_ms: number | null; retries: number };
export type BackfillStep = { kind: "backfill"; table: string; key: string; assignments: string; where: string | null; batch_size: number; pause_ms: number };
export type Plan = { steps: (SqlStep | BackfillStep)[] };
export type Series = [number, number][];
export type Win = { count: number; errors: number; p50_ms: number | null; p99_ms: number | null; max_ms: number | null };
export type Metrics = {
  reasons: string[]; migration_ms: number; before: Win; during: Win; after: Win;
  max_block_ms: number; blocked_queries: number; peak_blocked: number;
  broken: { sql: string; sqlstate: string; failed: number; attempted: number }[];
  worst_queries: { sql: string; count: number; max_ms: number }[];
  locks_held: { table: string; mode: string; granted: boolean; ms: number }[];
  latency_series: Series; blocked_series: Series; migration_window_ms: [number, number];
  replay_start_error_p99_ms: number | null; sampler: { mean_interval_ms: number };
};
export type Proposal = {
  id: number; attempt: number; origin: "rules" | "model"; plan: Plan; rationale: string; detail: string | null;
  state: "checking" | "rejected_policy" | "not_equivalent" | "unsafe" | "verified" | "approved" | "declined";
  equivalence: { equivalent: boolean; tables: number; rows: number; compared_by_shape: string[] } | null;
  metrics: Metrics | null; verdict: Verdict | null; candidate_phase: string | null;
};
export type Rehearsal = {
  id: number; title: string; status: "queued" | "running" | "done" | "error"; phase: string; verdict: Verdict | null;
  error: string | null; environment: string; workload: string; workload_stats: Workload["stats"]; plan: Plan;
  hazards: Hazard[]; prediction: Prediction | null; metrics: Metrics | null; proposals: Proposal[];
  job: { kind: "rehearse" | "improve"; state: "ready" | "leased" | "done" | "dead"; last_error: string | null } | null;
  model_usage: { calls: number; input_tokens: number; output_tokens: number; cost_usd: string | null };
  created_at: string;
};
export type Row = Pick<Rehearsal, "id" | "title" | "status" | "phase" | "verdict" | "environment" | "created_at"> & {
  max_block_ms: number | null; has_safe_plan: boolean;
};
