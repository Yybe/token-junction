-- Applied by the control plane on every start, so every statement must be safe to repeat.

CREATE TABLE IF NOT EXISTS teams (
    id              serial PRIMARY KEY,
    name            text UNIQUE NOT NULL,
    policy          text NOT NULL DEFAULT 'cheapest' CHECK (policy IN ('cheapest', 'fastest', 'best')),
    budget_inr      double precision,  -- per calendar month (India time); NULL = no limit, 0 = blocked
    budget_tokens   bigint,
    blocked_topics  text[] NOT NULL DEFAULT '{}',
    cache_enabled   boolean NOT NULL DEFAULT true,
    cache_threshold double precision NOT NULL DEFAULT 0.85,
    cache_ttl_s     int NOT NULL DEFAULT 3600,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- Only the hash is stored: a database leak must not leak usable keys.
CREATE TABLE IF NOT EXISTS api_keys (
    id         serial PRIMARY KEY,
    team_id    int NOT NULL REFERENCES teams ON DELETE CASCADE,
    key_hash   text UNIQUE NOT NULL,
    prefix     text NOT NULL,
    rpm        int NOT NULL DEFAULT 600,
    revoked    boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- A route is a name a team can send as "model", with its own policy. Example: support-chat -> fastest.
CREATE TABLE IF NOT EXISTS routes (
    team_id int NOT NULL REFERENCES teams ON DELETE CASCADE,
    name    text NOT NULL,
    policy  text NOT NULL CHECK (policy IN ('cheapest', 'fastest', 'best')),
    PRIMARY KEY (team_id, name)
);

CREATE TABLE IF NOT EXISTS cache_entries (
    id         bigserial PRIMARY KEY,
    team_id    int NOT NULL REFERENCES teams ON DELETE CASCADE,
    scope      text NOT NULL,  -- hash of the question's important words and the rest of the request
    question   text NOT NULL,
    words      text[],         -- its important words, only for people who look at the table
    response   jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS traces (
    id                uuid PRIMARY KEY,
    ts                timestamptz NOT NULL,
    team_id           int NOT NULL,
    trace_group       text,  -- ties the calls of one agent run together
    route             text NOT NULL,  -- the model name the caller sent
    policy            text,
    provider          text,
    model             text,
    prompt_ref        text,  -- e.g. refund-agent@2
    status            int NOT NULL,
    error             text,
    prompt_tokens     int NOT NULL DEFAULT 0,
    completion_tokens int NOT NULL DEFAULT 0,
    cost_inr          double precision NOT NULL DEFAULT 0,
    latency_ms        double precision NOT NULL,
    provider_ms       double precision NOT NULL DEFAULT 0,
    streamed          boolean NOT NULL DEFAULT false,
    cache_hit         boolean NOT NULL DEFAULT false,
    fallback          boolean NOT NULL DEFAULT false,
    repaired          boolean NOT NULL DEFAULT false,
    attempts          jsonb NOT NULL DEFAULT '[]',
    request_text      text,  -- already redacted
    response_text     text   -- already redacted
);
CREATE INDEX IF NOT EXISTS traces_ts ON traces (ts DESC);
CREATE INDEX IF NOT EXISTS traces_team_ts ON traces (team_id, ts DESC);
CREATE INDEX IF NOT EXISTS traces_group ON traces (trace_group);

CREATE TABLE IF NOT EXISTS prompts (
    name       text NOT NULL,
    version    int NOT NULL,
    template   text NOT NULL,  -- uses {{variable}}
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);
-- Which version is live. Promoting is an UPDATE of this one row.
CREATE TABLE IF NOT EXISTS live_prompts (
    name        text PRIMARY KEY,
    version     int NOT NULL,
    promoted_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (name, version) REFERENCES prompts (name, version)
);

CREATE TABLE IF NOT EXISTS datasets (
    name  text PRIMARY KEY,
    items jsonb NOT NULL  -- [{"variables": {}, "input": "...", "expected": "..."}]
);
CREATE TABLE IF NOT EXISTS eval_runs (
    id          serial PRIMARY KEY,
    prompt_name text NOT NULL,
    versions    int[] NOT NULL,
    models      text[] NOT NULL,
    dataset     text NOT NULL REFERENCES datasets,
    status      text NOT NULL DEFAULT 'queued',  -- queued, running, done, failed
    error       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
CREATE TABLE IF NOT EXISTS eval_results (
    run_id     int NOT NULL REFERENCES eval_runs ON DELETE CASCADE,
    version    int NOT NULL,
    model      text NOT NULL,
    item       int NOT NULL,
    output     text,
    correct    boolean NOT NULL,
    latency_ms double precision NOT NULL,
    cost_inr   double precision NOT NULL,
    error      text,
    PRIMARY KEY (run_id, version, model, item)
);

-- Mock data for the refund agent. "days ago" instead of a date, so the demo never goes stale.
CREATE TABLE IF NOT EXISTS orders (
    id                 text PRIMARY KEY,
    item               text NOT NULL,
    amount_inr         int NOT NULL,
    status             text NOT NULL,  -- delivered or in_transit
    delivered_days_ago int,
    customer_phone     text NOT NULL
);
CREATE TABLE IF NOT EXISTS refunds (
    order_id   text PRIMARY KEY REFERENCES orders,  -- primary key = an order can be refunded only once
    amount_inr int NOT NULL,
    reason     text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Cases the refund agent handed over.
CREATE TABLE IF NOT EXISTS escalations (
    id         serial PRIMARY KEY,
    order_id   text NOT NULL,
    reason     text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE cache_entries ADD COLUMN IF NOT EXISTS words text[];
CREATE INDEX IF NOT EXISTS cache_scope ON cache_entries (team_id, scope);
DROP INDEX IF EXISTS cache_words;  -- held the words themselves, and an index entry has room for only 8 KB
DROP INDEX IF EXISTS cache_lookup;
ALTER TABLE cache_entries DROP COLUMN IF EXISTS embedding;  -- older versions stored vectors

-- A/B routing: a share of a team's traffic goes to a second model, and each trace records its arm.
ALTER TABLE teams ADD COLUMN IF NOT EXISTS ab_model text;  -- NULL = no test running
ALTER TABLE teams ADD COLUMN IF NOT EXISTS ab_percent int NOT NULL DEFAULT 0 CHECK (ab_percent BETWEEN 0 AND 100);
ALTER TABLE traces ADD COLUMN IF NOT EXISTS ab_variant text;  -- 'A' = the policy's choice, 'B' = ab_model

-- Shadow traffic: a share of a team's live requests is copied to a candidate model after the answer is sent.
ALTER TABLE teams ADD COLUMN IF NOT EXISTS shadow_model text;  -- NULL = no shadow test
ALTER TABLE teams ADD COLUMN IF NOT EXISTS shadow_percent int NOT NULL DEFAULT 0 CHECK (shadow_percent BETWEEN 0 AND 100);
CREATE TABLE IF NOT EXISTS shadow_runs (
    trace_id        uuid PRIMARY KEY,  -- the live request's trace
    ts              timestamptz NOT NULL DEFAULT now(),
    team_id         int NOT NULL REFERENCES teams ON DELETE CASCADE,
    live_model      text NOT NULL,
    shadow_model    text NOT NULL,
    status          int NOT NULL,  -- the shadow call's result; the live answer was 200
    error           text,
    live_ms         double precision NOT NULL,
    shadow_ms       double precision,
    live_cost_inr   double precision NOT NULL,
    shadow_cost_inr double precision NOT NULL DEFAULT 0,  -- not charged to the team's budget
    live_tokens     int NOT NULL,
    shadow_tokens   int NOT NULL DEFAULT 0,
    similarity      double precision,  -- cosine of the two answers' embeddings
    same_answer     boolean NOT NULL DEFAULT false,  -- the same words, ignoring case and punctuation
    live_text       text,  -- redacted
    shadow_text     text   -- redacted
);
CREATE INDEX IF NOT EXISTS shadow_runs_ts ON shadow_runs (ts DESC);
