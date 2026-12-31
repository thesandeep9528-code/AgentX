# AgentX security audit (Phase 11)

## Scope and method

Reviewed the Phase 1–10 Python modules, API routes, MCP server boundaries,
storage and queue adapters, schema, environment example, and installed dependency
declarations. `python -m security.security_audit` repeats source evidence checks
and scans for credential-like literals. Unit tests exercise key auth and
ownership boundaries. This is not a penetration test or a production deployment
review.

## Confirmed findings and fixes

| Finding | Evidence | Change |
| --- | --- | --- |
| A shared bearer token could not represent user ownership; a caller with it could query another task. | Prior API used one configured bearer value; queue reads were not owner filtered. | Added scrypt password hashes, opaque random sessions stored as SHA-256 token hashes, revocation, authenticated endpoints, owner-filtered task reads/history, and owner-scoped idempotency. |
| Uploaded documents/reports lacked a complete authenticated ownership boundary. | Phase 10 document storage paths/metadata did not consistently carry an owner. | API validates task ownership; uploads and report keys include the authenticated owner; external document metadata checks owner; MCP executor overwrites model-supplied `owner_id` with authenticated task identity. |
| Unknown remote tools could be treated like reviewed tools. | Approval policy was based on a list of local known names. | Added classification and schema validation. Unknown server/tool combinations default to external/sensitive and require explicit approval. |
| S3-backed file requests downloaded the complete object before returning a URL. | API read object then generated signed URL. | Signed URL is created first; expiry is bounded to 60–900 seconds (API uses 300). |
| Production configuration could silently imply local persistence. | Local SQLite defaults were suitable only for development. | Production rejects local queue/storage and user store requires PostgreSQL. |

## Controls inspected

- SQL values use parameters; dynamic SQL identifiers/clauses are selected from
  fixed code paths. Storage keys reject traversal components.
- Uploads have extension allowlists, byte limits, signature/container checks,
  bounded extraction, and temporary external-storage files are removed.
- API validation errors are generic to avoid echoing submitted credentials;
  request IDs, request size/time limits, restrictive CORS and security headers
  are in the API layer. Password/session values are not logged by request logs.
- `.env` is gitignored and `.env.example` contains blank values only.
- The source scanner omits test-only fixture values from the exposed-secret
  check; these synthetic credentials are intentionally used by redaction and
  authentication tests and are not application configuration.
- Document generation escapes PDF text and prefixes formula-like spreadsheet
  cells. The executor validates MCP args against discovered schemas and enforces
  approvals independently from model-produced plans.

## Remaining risks and mandatory external work

- SQLite execution history/event journal is not multi-instance durable. Worker
  execution logging refuses to use SQLite in production, and Vercel production
  SSE remains disabled until a shared store is implemented.
- Rate limiting is a local process guard. Put a distributed limiter at the edge.
- User-ID arguments in MCP document tools are trusted only when calls pass
  through the authenticated AgentX worker. Do not expose these MCP tools directly
  to untrusted callers; remote MCP needs its own auth/tenant policy.
- PostgreSQL, S3, remote MCP, Vercel adapter/runtime, worker recovery, TLS,
  backups, and dependency vulnerability status need live staging tests.
- Requirements are ranges, not a resolved lock. Run `pip-audit` on deployment
  artifacts and pin a reviewed lock for a release.
- The latest actual `pip-audit` run found Pillow 13.0.0 CVE-2026-137940, with no
  fix version listed. ReportLab 5.2 requires Pillow 13.0.0 or newer. CI runs
  `pip-audit` as a blocking step until a fixed compatible release is available.
- Scrypt is a standard-library password hash with a fixed cost. Production
  deployments should capacity-test login cost and consider a managed identity
  provider if that better fits the deployment.

Conclusion: this audit does not certify production readiness.
