-- Apply once to the PostgreSQL database used by AgentX production adapters.
CREATE TABLE IF NOT EXISTS agentx_storage_objects (
    namespace text NOT NULL,
    object_key text NOT NULL,
    value bytea NOT NULL,
    content_type text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, object_key)
);

CREATE TABLE IF NOT EXISTS agentx_tasks (
    task_id uuid PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    result jsonb,
    error text,
    attempts integer NOT NULL DEFAULT 0,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agentx_tasks_queue_idx ON agentx_tasks(status, created_at);
