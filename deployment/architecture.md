# AgentX deployment architecture

```text
Browser / Streamlit UI (host separately)
              │ HTTPS + authenticated session
              ▼
Vercel FastAPI functions ───── PostgreSQL (users, sessions, durable queue)
              │                         ▲
              ├── private S3 storage    │ lease/claim/finish
              └── remote MCP HTTP       │
                                        │
                         External worker service ── remote MCP servers
```

The API accepts and validates requests, authenticates users from opaque database
sessions, enqueues owner-scoped tasks, and returns task status. An external worker
must claim PostgreSQL queue items and run the existing planner/executor with
genuine MCP sessions. User IDs in task input are discarded; the API attaches the
validated identity in reserved internal context. Reports and uploads use private
storage and owner-prefixed keys. The browser never receives database, object
storage, OpenAI, or MCP credentials.

The current execution history/event journal is SQLite for local development.
Production worker logging refuses that local store, and production task SSE
returns an explicit unavailable response. Move history/events to a shared
repository before enabling production monitoring. Streamlit and local stdio MCP
servers run outside Vercel. No deployed endpoint or infrastructure is asserted
by this repository.
