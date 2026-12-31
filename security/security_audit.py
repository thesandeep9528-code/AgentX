"""Repeatable static checks for AgentX's security-sensitive boundaries.

This is intentionally an evidence-oriented source audit, not a substitute for
dependency scanning, a penetration test, or review of deployed infrastructure.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_SUFFIXES = {".py", ".sql", ".yaml", ".yml", ".toml", ".json"}
SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]([A-Za-z0-9_./+=-]{16,})['\"]"
)


def run_audit(root: Path = ROOT) -> dict:
    findings: list[dict] = []
    files = [
        p
        for p in root.rglob("*")
        if p.is_file()
        and p.suffix.lower() in SOURCE_SUFFIXES
        and not any(
            part.startswith((".venv", ".git")) or part == "site-packages"
            for part in p.parts
        )
    ]
    for path in files:
        relative = path.relative_to(root).as_posix()
        if relative == ".env.example":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeError, OSError):
            continue
        # Tests deliberately embed synthetic credentials to verify redaction and
        # authentication. They are not deployable application configuration.
        if relative.startswith("tests/"):
            continue
        for match in SECRET_ASSIGNMENT.finditer(text):
            value = match.group(1)
            if value.lower() not in {
                "changeme",
                "your_api_key",
                "example",
                "placeholder",
            }:
                findings.append(
                    {
                        "severity": "high",
                        "check": "possible_hardcoded_secret",
                        "file": relative,
                        "line": text.count("\n", 0, match.start()) + 1,
                    }
                )

    required_evidence = {
        "auth_opaque_hashed_sessions": (
            "security/auth.py",
            ("sha256", "token_urlsafe", "scrypt"),
        ),
        "task_owner_filter": ("services/task_queue.py", ("owner_id", "list_for_user")),
        "parameterized_database_queries": (
            "services/user_store.py",
            ("db.execute", "placeholder"),
        ),
        "path_guard": (
            "services/storage_interface.py",
            ("..", "Invalid storage namespace"),
        ),
        "upload_type_and_size_validation": (
            "services/document_processor.py",
            ("SUPPORTED", "max_bytes", "_validate_actual"),
        ),
        "mcp_unknown_tool_default_deny": (
            "security/tool_permissions.py",
            ("external_communication", "requires_approval"),
        ),
        "request_size_and_timeout": (
            "api/index.py",
            ("AGENTX_MAX_REQUEST_BYTES", "asyncio.timeout"),
        ),
        "cors_allowlist": (
            "api/index.py",
            ("AGENTX_ALLOWED_ORIGINS", "allow_origins=allowed_origins"),
        ),
        "production_rejects_local_storage": (
            "services/storage_interface.py",
            ("Production cannot use local",),
        ),
    }
    checks = {}
    for name, (relative, tokens) in required_evidence.items():
        path = root / relative
        content = path.read_text(encoding="utf-8") if path.exists() else ""
        passed = all(token in content for token in tokens)
        checks[name] = {"passed": passed, "file": relative}
        if not passed:
            findings.append({"severity": "high", "check": name, "file": relative})

    env_example = (root / ".env.example").read_text(encoding="utf-8")
    if re.search(r"(?m)^\w*(?:KEY|SECRET|PASSWORD|TOKEN)=\S+", env_example):
        findings.append(
            {
                "severity": "high",
                "check": "nonempty_example_credential",
                "file": ".env.example",
            }
        )
    # Deployment-specific limitations are explicit, verified constraints rather
    # than static vulnerabilities. Keep them visible in every generated report.
    limitations = [
        "ExecutionLogger/event history is local SQLite only; production worker logging refuses SQLite and production SSE is disabled until a shared PostgreSQL event store exists.",
        "A separate worker must consume the PostgreSQL queue; Vercel functions do not run the durable worker loop.",
        "Local stdio MCP servers and Streamlit are not Vercel function components; deploy remote MCP servers and the UI separately.",
        "Rate limiting includes a process-local guard. Production requires a distributed edge or gateway rate limiter.",
        "PostgreSQL, S3-compatible storage, remote MCP auth, TLS, backup/restore and incident response were not available for live integration testing.",
        "Run pip-audit against the resolved deployment lock or installed environment; requirements ranges alone do not pin or prove vulnerability status.",
    ]
    return {
        "project": "AgentX",
        "audit": "static source and configuration review",
        "files_inspected": len(files),
        "checks": checks,
        "findings": findings,
        "limitations": limitations,
        "production_ready": not findings and not limitations,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, help="Write JSON report to this path")
    args = parser.parse_args()
    report = run_audit()
    serialized = json.dumps(report, indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(serialized + "\n", encoding="utf-8")
    print(serialized)
    return 1 if report["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
