# Production readiness checklist

Status: **NOT READY**. Phase 11 code-level changes and local tests do not prove
the external production system is secure or available.

## Before launch

- [ ] Set `AGENTX_ENV=production`, `AGENTX_STORAGE_BACKEND=postgres_s3`,
  `AGENTX_QUEUE_BACKEND=postgres`, `DATABASE_URL`, bucket and region in secret
  managers. Configure `AGENTX_ALLOWED_ORIGINS` with exact HTTPS origins.
- [ ] Apply and verify `database/postgres_schema.sql`; test backup restore,
  connection limits, TLS, least-privilege DB roles and schema migration rollback.
- [ ] Configure private S3 policies, runtime IAM role, retention/lifecycle rules,
  encryption, and signed URL access. Test upload/download isolation by user.
- [ ] Deploy a durable external worker with bounded concurrency, graceful stop,
  lease recovery, dead-letter/reconciliation policy, and monitoring.
- [ ] Host remote MCP servers independently; authenticate transport; review each
  tool's permissions and explicit approval rules.
- [ ] Move execution logs, task history, and event journal to shared PostgreSQL
  storage before enabling production history/SSE.
- [ ] Configure distributed rate limiting, WAF/body limits, TLS, observability,
  alerting, data retention, and incident response.
- [ ] Verify Vercel Python runtime/adapter, function duration, build size, cold
  start, deployment, health and authenticated end-to-end workflow on the actual
  plan. The current Streamlit app is not connected to the API and still uses
  local SQLite plus a local worker subprocess; resolve that before production.
- [ ] Implement or provide a shared PostgreSQL execution history/event journal;
  task SSE is intentionally unavailable in production until then.
- [ ] Run `python -m security.security_audit`, `python -m deployment.vercel_audit`,
  `python -m unittest discover -s tests -v`, and `pip-audit` against resolved
  dependencies. Review all findings before launch.
- [ ] Validate session revocation, user isolation, upload limits, backups, and
  failure recovery in a staging environment using non-production credentials.

## Current verified locally

Source-level checks and unit tests cover local SQLite queue ownership,
registration/login/logout, session revocation, schema validation, default-deny
remote tools, upload constraints, and local concurrency. PostgreSQL, S3, remote
MCP, Vercel, and distributed rate limiting were not live-tested here.
