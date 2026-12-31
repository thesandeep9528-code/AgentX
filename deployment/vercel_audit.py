"""Source-backed Vercel compatibility audit for the current AgentX tree."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def audit(root: Path = ROOT) -> dict:
    checks = []

    def add(name, status, evidence, detail):
        checks.append(
            {"name": name, "status": status, "evidence": evidence, "detail": detail}
        )

    add(
        "api_framework",
        "supported_with_adapter_required",
        "api/index.py imports FastAPI; vercel.json routes requests to the @vercel/python function",
        "A Vercel Python function configuration is present, but its build, FastAPI adapter behavior, function duration, and deployed smoke test have not been verified.",
    )
    add(
        "persistent_database",
        "blocked",
        "monitoring/execution_logger.py is SQLite-only and refuses production; api/index.py disables production SSE",
        "Task queue and user/session stores have PostgreSQL adapters; SQLite execution history is disabled in production, and no shared PostgreSQL history/event store is implemented.",
    )
    add(
        "durable_background_worker",
        "external_service_required",
        "services/task_queue.py provides PostgresTaskQueue and QueueWorker",
        "QueueWorker is a library loop, not a deployed worker service. Host a continuously running worker separately and provision PostgreSQL.",
    )
    add(
        "mcp_connectivity",
        "external_service_required",
        "mcp_client/server_manager.py and config/mcp_servers.yaml",
        "Vercel functions cannot start local stdio servers as durable processes. Configure authenticated remote Streamable HTTP MCP endpoints hosted separately.",
    )
    add(
        "object_storage",
        "external_service_required",
        "services/storage_interface.py S3ObjectStorage",
        "Production rejects local storage; configure private S3-compatible storage with runtime IAM credentials and CORS/download policy.",
    )
    add(
        "local_filesystem",
        "blocked_for_production",
        "services/document_processor.py and mcp_servers/document_server.py",
        "Temporary extraction can use ephemeral /tmp, but reports/uploads require configured external storage. Local development paths are not durable.",
    )
    add(
        "streaming",
        "limited",
        "api/index.py task_events rejects Vercel production",
        "SSE is not available in production until event_journal is moved to a shared durable repository and function limits are validated.",
    )
    add(
        "ui",
        "external_service_required",
        "ui/app.py and ui/monitor.py use Streamlit",
        "Streamlit cannot run as a Vercel frontend. The current app uses local SQLite and starts a local worker subprocess; separate hosting alone does not make those production-safe.",
    )
    add(
        "frontend_api_integration",
        "blocked",
        "ui/app.py uses ApplicationStore and subprocess.Popen; it does not call api/index.py",
        "The current frontend is not connected to the Vercel API. Production UI task submission, authentication, memory, and report flows are not integrated with the API.",
    )
    add(
        "timeouts_and_limits",
        "deployment_configuration_required",
        "api/index.py AGENTX_API_TIMEOUT_SECONDS and root vercel.json",
        "Set function duration, request body limits and edge rate limits within the selected Vercel plan; long tasks stay on external workers.",
    )
    add(
        "dependency_size",
        "not_verified",
        "requirements.txt",
        "No Vercel build or bundle-size measurement has been run in this environment.",
    )
    add(
        "environment",
        "documented",
        ".env.example",
        "Production configuration requires PostgreSQL, S3-compatible object storage, allowed origins and OpenAI/provider credentials as used by enabled features.",
    )
    blockers = [
        check["name"]
        for check in checks
        if check["status"] in {"blocked", "blocked_for_production"}
    ]
    return {
        "target": "Vercel",
        "checks": checks,
        "blocking_items": blockers,
        "production_ready": not blockers,
    }


if __name__ == "__main__":
    result = audit()
    print(json.dumps(result, indent=2))
    raise SystemExit(1 if not result["production_ready"] else 0)
