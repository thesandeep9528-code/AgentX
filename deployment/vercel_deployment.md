# Vercel deployment notes

The source audit is available with `python -m deployment.vercel_audit`. Current
status is **not production deployable yet**: task submission can use PostgreSQL,
but monitoring history has no shared production repository and the worker, Streamlit UI, and MCP
servers must be hosted separately.

## Required services

- Vercel Python function configuration is provided in the root `vercel.json`.
  Verify the `@vercel/python` build and FastAPI entrypoint on the selected Vercel
  runtime, and configure the maximum function duration. No Vercel deployment
  smoke test has been run.
- PostgreSQL with `database/postgres_schema.sql` applied. Provide `DATABASE_URL`
  through Vercel project settings and network allowlisting appropriate to the DB.
- Private S3-compatible object storage. Give the runtime a least-privilege role;
  do not put AWS credentials in frontend variables. Signed downloads last 300 s.
- A separately hosted worker process for `QueueWorker` and the existing executor.
- Remote MCP servers using authenticated Streamable HTTP. Do not configure local
  stdio subprocesses in the serverless function.
- A shared event repository before enabling task SSE; it is currently disabled
  in production because event history has no shared durable repository. The
  SQLite execution logger explicitly refuses to run in production.
- A separately hosted Streamlit UI. Configure its exact origin in
  `AGENTX_ALLOWED_ORIGINS`.

## Commands

Install: `python -m pip install -r requirements.txt`

Apply schema using your managed PostgreSQL migration process:
`psql "$DATABASE_URL" -f database/postgres_schema.sql`

Local API: `python -m uvicorn api.index:app --host 127.0.0.1 --port 8000`

Local UI: `python -m streamlit run ui/app.py`

Health: `GET /api/health`. A healthy response only reflects services actually
probed by the running deployment. Configure edge rate limiting and request body
limits at the gateway too; process-local rate counters are not distributed.

## Deployment blockers and common failures

- Production refuses SQLite/local object storage and a non-PostgreSQL queue.
- Missing `DATABASE_URL`, schema, bucket access, or remote MCP credentials yields
  an unavailable service rather than a local fallback.
- Long work must be claimed by the external worker; do not execute it inside a
  request function.
- Vercel function duration, dependency bundle size, SSE behavior, and the final
  FastAPI adapter need verification on the selected plan before launch.
- No deployment URL is supplied or claimed here.
