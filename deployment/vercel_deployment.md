# AgentX production deployment guide

## Current deployment boundary

The repository has a Vercel Python function for the FastAPI backend in
`api/index.py`. `vercel.json` routes requests to that function and sets a
30-second function duration. The API enqueues tasks; a separately hosted worker
must execute them.

The current Streamlit application in `ui/app.py` is **not** a Vercel frontend
and is not connected to the FastAPI API. It uses local `ApplicationStore`
SQLite files and starts `agent.application_worker` as a local subprocess. Do
not deploy it on Vercel or point users at it as a production UI. The Streamlit
UI must be separately hosted with durable storage and an external worker, or a
future frontend migration must connect it to the API. That migration is not
included here, so full frontend-to-backend production integration remains a
release blocker.

The repository does not provide a production shared execution history/event
store. SQLite execution history is refused in production and API task SSE is
disabled there. Production task history and live monitoring therefore remain
blocked until a shared PostgreSQL event/history implementation is available.

## Services that must exist before deployment

- Managed PostgreSQL with `database/postgres_schema.sql` applied. Use separate
  least-privilege roles for the API and worker where practical.
- Private S3-compatible object storage for uploaded documents and generated
  reports. Configure encryption, access policy, retention, and signed download
  behavior. Give workloads credentials through provider IAM where available.
- A continuously running worker service using the PostgreSQL queue and the
  existing AgentX worker/executor code. Vercel functions are not the worker.
- Authenticated remote MCP servers using Streamable HTTP over HTTPS. Local
  stdio servers cannot be used as production Vercel services.
- A separately hosted Streamlit UI if retaining the current frontend. Its
  current SQLite and subprocess assumptions must be resolved before it can
  serve production users.
- A shared durable event/history repository before enabling production task
  history or event streaming.

## Vercel project settings

- Import the GitHub repository and set the project root to the repository root.
- Keep the Python runtime/build configuration from `vercel.json`.
- Configure the function duration to 30 seconds or a lower supported value for
  the selected plan. The application enqueues work and should not execute long
  tasks in the request function.
- The FastAPI routes are under `/api/*`; verify `/api/health` after deployment.
- Add production variables in Vercel **Project Settings → Environment
  Variables** for Production and Preview separately. Never use a `NEXT_PUBLIC_`
  name for secrets and never put credentials in the repository or frontend.
- Configure an edge/API gateway rate limiter. The application rate counter is
  process-local and is not a distributed production limiter.

## Environment variable names

Set only variables needed by enabled features and services:

- Model and providers: `OPENAI_API_KEY`, `MODEL_NAME`, `TAVILY_API_KEY`,
  `WEB_SEARCH_API_KEY`, `SERPAPI_KEY`,
  `AMADEUS_CLIENT_ID`, `AMADEUS_CLIENT_SECRET`.
- Runtime policy: `AGENTX_ENV`, `AGENTX_ALLOWED_ORIGINS`,
  `AGENTX_MAX_PLAN_STEPS`, `AGENTX_MAX_EXECUTION_ITERATIONS`,
  `AGENTX_TOOL_TIMEOUT_SECONDS`, `AGENTX_MAX_TOOL_RETRIES`,
  `AGENTX_MAX_REQUEST_BYTES`, `AGENTX_API_TIMEOUT_SECONDS`.
- Database and queue: `DATABASE_URL`, `AGENTX_QUEUE_BACKEND`.
- Object storage: `AGENTX_STORAGE_BACKEND`, `AGENTX_OBJECT_STORAGE_BUCKET`,
  `AWS_REGION`. Prefer platform IAM over static AWS credential variables.
- Remote MCP: `AGENTX_ENABLE_LOCAL_MCP`, `AGENTX_REMOTE_MCP_CONFIG`,
  `AGENTX_ALLOW_INSECURE_MCP`, plus the environment variable names referenced
  as `auth_env_var` in the remote MCP config. Use HTTPS and leave insecure MCP
  disabled in production.

Do not configure SQLite paths as production persistence. Production validation
requires PostgreSQL, the PostgreSQL queue, external object storage, an allowed
origin, and `OPENAI_API_KEY`. Search and travel credentials are needed only for
those integrations.

## GitHub and Vercel deployment steps

1. Push the reviewed commit to the GitHub branch you intend to deploy. Confirm
   no `.env`, database files, uploaded documents, generated reports, or secret
   values are tracked.
2. Provision PostgreSQL, object storage, remote MCP endpoints, and the external
   worker. Apply `database/postgres_schema.sql` and verify backup/restore and
   network access.
3. In Vercel, import the GitHub repository. Select the repository root and
   configure the environment variable names above in the appropriate
   environments. Set exact HTTPS origins in `AGENTX_ALLOWED_ORIGINS`.
4. Deploy a Preview first. Check the build log for Python dependency/build
   errors, then call `/api/health` and verify required adapters are healthy.
5. Verify authenticated API registration/login, task submission and polling,
   owner isolation, worker pickup, remote MCP discovery/execution, memory,
   report upload/download, and voice using non-production test accounts and
   credentials. Do not infer success from a healthy API response alone.
6. Promote to Production only after the UI is connected to the production API,
   shared history/monitoring is available, provider workflows pass, and the
   production checklist is signed off.

## Local checks

```powershell
python -m pip install -r requirements.txt
python -m deployment.vercel_audit
python -m security.security_audit
python -m unittest discover -s tests -v
```

These checks do not deploy the app or verify Vercel's build adapter, plan
limits, managed services, remote MCP servers, or browser workflows. Run
`pip-audit` against the resolved deployment environment and review its results
before launch.

## Current release blockers

- Current Streamlit UI does not use the FastAPI API and depends on local SQLite
  plus a local worker subprocess.
- Execution history/event streaming has no shared production repository.
- PostgreSQL, object storage, worker, remote MCP endpoints, provider credentials,
  and Vercel deployment were not available for live tests here.
- Dependency bundle size, Python adapter behavior, cold starts, and the selected
  Vercel plan's function limits have not been validated on an actual deployment.
