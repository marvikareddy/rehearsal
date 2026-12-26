CREATE TABLE users (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  email text NOT NULL,
  password_hash text NOT NULL,
  role text NOT NULL CHECK (role IN ('viewer', 'engineer', 'admin')),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_key ON users (lower(email));

CREATE TABLE environments (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name text NOT NULL UNIQUE,
  template_db text NOT NULL UNIQUE,
  stats jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE workloads (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  environment_id bigint NOT NULL REFERENCES environments ON DELETE CASCADE,
  name text NOT NULL,
  events_gz bytea NOT NULL,
  fingerprints jsonb NOT NULL,
  stats jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (environment_id, name)
);

CREATE TABLE rehearsals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  environment_id bigint NOT NULL REFERENCES environments,
  workload_id bigint NOT NULL REFERENCES workloads,
  parent_id bigint REFERENCES rehearsals ON DELETE CASCADE,
  title text NOT NULL,
  plan jsonb NOT NULL,
  config jsonb NOT NULL,
  hazards jsonb NOT NULL DEFAULT '[]',
  prediction jsonb,
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'error')),
  phase text NOT NULL DEFAULT 'queued',
  verdict text CHECK (verdict IN ('safe', 'risky', 'unsafe', 'failed')),
  metrics jsonb,
  error text,
  created_by bigint REFERENCES users,
  created_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE INDEX rehearsals_recent ON rehearsals (created_at DESC) WHERE parent_id IS NULL;
CREATE INDEX rehearsals_parent ON rehearsals (parent_id);

CREATE TABLE timeline (
  rehearsal_id bigint NOT NULL REFERENCES rehearsals ON DELETE CASCADE,
  seq int NOT NULL,
  kind text NOT NULL,
  data jsonb NOT NULL,
  PRIMARY KEY (rehearsal_id, seq)
);

CREATE TABLE proposals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  rehearsal_id bigint NOT NULL REFERENCES rehearsals ON DELETE CASCADE,
  attempt int NOT NULL,
  origin text NOT NULL CHECK (origin IN ('rules', 'model')),
  plan jsonb NOT NULL,
  rationale text NOT NULL,
  state text NOT NULL CHECK (state IN
    ('checking', 'rejected_policy', 'not_equivalent', 'unsafe', 'verified', 'approved', 'declined')),
  equivalence jsonb,
  detail text,
  candidate_id bigint REFERENCES rehearsals ON DELETE SET NULL,
  decided_by bigint REFERENCES users,
  decided_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (rehearsal_id, attempt)
);

CREATE TABLE jobs (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind text NOT NULL CHECK (kind IN ('rehearse', 'improve')),
  rehearsal_id bigint NOT NULL REFERENCES rehearsals ON DELETE CASCADE,
  state text NOT NULL DEFAULT 'ready' CHECK (state IN ('ready', 'leased', 'done', 'dead')),
  attempts int NOT NULL DEFAULT 0,
  max_attempts int NOT NULL DEFAULT 3,
  lease_token uuid,
  lease_until timestamptz,
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX jobs_claimable ON jobs (id) WHERE state IN ('ready', 'leased');
CREATE UNIQUE INDEX jobs_one_active ON jobs (rehearsal_id, kind) WHERE state IN ('ready', 'leased');

CREATE TABLE model_calls (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  rehearsal_id bigint REFERENCES rehearsals ON DELETE CASCADE,
  provider text NOT NULL,
  model text NOT NULL,
  ok boolean NOT NULL,
  latency_ms int NOT NULL,
  input_tokens int,
  output_tokens int,
  cost_usd numeric(12, 6),
  error text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id bigint REFERENCES users,
  action text NOT NULL,
  target text,
  detail jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);
