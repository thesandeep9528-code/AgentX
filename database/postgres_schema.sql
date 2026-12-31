-- Apply once to the PostgreSQL database used by AgentX production adapters.
CREATE TABLE IF NOT EXISTS agentx_storage_objects (
    namespace text NOT NULL,
    object_key text NOT NULL,
    value bytea NOT NULL,
    content_type text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, object_key)
);

CREATE TABLE IF NOT EXISTS agentx_users (
    user_id uuid PRIMARY KEY,
    email text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agentx_sessions (
    token_hash char(64) PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES agentx_users(user_id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agentx_sessions_user_idx ON agentx_sessions(user_id);
CREATE INDEX IF NOT EXISTS agentx_sessions_expiry_idx ON agentx_sessions(expires_at);

CREATE TABLE IF NOT EXISTS agentx_tasks (
    task_id uuid PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    owner_id uuid REFERENCES agentx_users(user_id) ON DELETE CASCADE,
    payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    result jsonb,
    error text,
    attempts integer NOT NULL DEFAULT 0,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE agentx_tasks ADD COLUMN IF NOT EXISTS owner_id uuid REFERENCES agentx_users(user_id) ON DELETE CASCADE;
UPDATE agentx_tasks SET lease_until=now() WHERE status='running' AND lease_until IS NULL;
CREATE INDEX IF NOT EXISTS agentx_tasks_queue_idx ON agentx_tasks(status, created_at);
CREATE INDEX IF NOT EXISTS agentx_tasks_owner_idx ON agentx_tasks(owner_id, created_at);

CREATE TABLE IF NOT EXISTS agentx_memory (
    memory_id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES agentx_users(user_id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('conversation', 'preference', 'task_summary')),
    memory_key text,
    content text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agentx_memory_owner_idx
    ON agentx_memory(owner_id, kind, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS agentx_memory_key_idx
    ON agentx_memory(owner_id, kind, memory_key) WHERE memory_key IS NOT NULL;
