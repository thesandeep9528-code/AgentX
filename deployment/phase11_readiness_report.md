# Phase 11 readiness report

Status: **NOT PRODUCTION READY**.

## Verified in this workspace

- Python 3.11 dependency installation completed from `requirements.txt` plus
  `ruff` and `pip-audit`.
- `compileall` completed successfully for application, API, MCP, security,
  service, UI and test modules.
- 12 targeted Phase 11 and regression tests passed: scrypt password verification,
  revocable sessions, cross-user task/history isolation, local document
  ownership, unknown remote tool approval, and discovered MCP schema validation.
- Phase 11 local load tests passed. One measured run submitted 64 tasks through
  8 threads to temporary SQLite in 0.7241 seconds (88.38 submissions/second),
  including an idempotency replay. The run used Python 3.11.0 on Windows 10
  build 10.0.26300; this is a local test figure, not a production capacity claim.
- Stale task lease handling passed: an expired worker lease is marked failed
  with an outcome-review error, and the old worker cannot overwrite the terminal
  state. Unknown work is not automatically replayed, since that could repeat an
  external action.
- Source audit checks passed for session hashing, task ownership, parameterized
  queries, traversal guard, upload validation, MCP default-deny, request bounds,
  CORS allowlist and production storage selection. See `security/SECURITY_AUDIT.md`.
- Vercel source audit reports production blockers: no shared execution/event
  history store and local document/report path assumptions remain in the codebase. See
  `python -m deployment.vercel_audit` for all examined components.
- CI intentionally blocks on the non-ready Vercel audit and the unresolved
  dependency advisory; successful code tests do not override these release gates.

## Not verified here

- The API authentication end-to-end test and full async regression/MCP suites
  could not complete because `asyncio.run` hangs in this Windows command
  environment, including a trivial coroutine independent of AgentX. They must
  run in CI or another supported Python runtime before release.
- PostgreSQL schema and connection pools, S3 signed downloads, remote MCP
  servers, Vercel build/runtime limits, external worker recovery, and distributed
  rate limiting were not live-tested because no staging services are configured.
- `pip-audit` found one unresolved advisory: Pillow 13.0.0, CVE-2026-137940,
  with no fix version listed by the current advisory database. Pillow 13 is
  required by the current ReportLab release. The CI workflow keeps this scan
  blocking until a fixed release is available.

## Release blockers

1. Implement a shared durable PostgreSQL repository for execution history and
   events; enable production task history/SSE only after that.
2. Host and verify the worker, remote MCP servers and Streamlit frontend
   separately from Vercel functions.
3. Add the actual Vercel Python function adapter/configuration and run a deployed
   smoke test on the target plan.
4. Configure distributed edge rate limiting, PostgreSQL/S3 credentials and
   policies, backups, alerting, and staging end-to-end tests.
5. Run all async regressions in CI and replace/upgrade the Pillow dependency as
   soon as a fixed release is available; dependency advisory scanning currently
   fails on CVE-2026-137940.
