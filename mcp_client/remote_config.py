"""Validated remote MCP endpoint configuration with environment-only secrets."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")


@dataclass(frozen=True)
class RemoteServerConfig:
    server_id: str
    display_name: str
    endpoint: str = field(repr=False)
    transport: str = "streamable-http"
    auth_env_var: str | None = field(default=None, repr=False)
    timeout_seconds: float = 20
    enabled: bool = False

    def validate(self, *, allow_insecure_localhost=None):
        if not isinstance(self.server_id, str) or not IDENTIFIER.fullmatch(self.server_id):
            raise ValueError("Invalid remote MCP server identifier.")
        if not isinstance(self.display_name, str) or not self.display_name.strip() or len(self.display_name) > 120:
            raise ValueError("Invalid remote MCP display name.")
        if self.transport != "streamable-http":
            raise ValueError("Only Streamable HTTP is supported for remote MCP servers.")
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(self.timeout_seconds, bool) or not 1 <= self.timeout_seconds <= 120:
            raise ValueError("Remote MCP timeout must be between 1 and 120 seconds.")
        if self.auth_env_var and not ENV_NAME.fullmatch(self.auth_env_var):
            raise ValueError("Authentication must reference an environment variable name.")
        try:
            parts = urlsplit(self.endpoint)
            port = parts.port
        except (ValueError, TypeError):
            raise ValueError("Invalid remote MCP endpoint.") from None
        if (parts.scheme not in ("https", "http") or not parts.hostname or parts.username or
                parts.password or parts.query or parts.fragment or port in (0,)):
            raise ValueError("Remote MCP endpoint must be an HTTP(S) URL without embedded credentials.")
        loopback = parts.hostname.casefold() in {"localhost", "127.0.0.1", "::1"}
        allow = (os.getenv("AGENTX_ALLOW_INSECURE_MCP") == "1"
                 if allow_insecure_localhost is None else allow_insecure_localhost)
        if parts.scheme != "https" and not (loopback and allow):
            raise ValueError("Remote MCP endpoints require HTTPS.")
        return self

    def auth_headers(self):
        if not self.auth_env_var:
            return {}
        token = os.getenv(self.auth_env_var, "").strip()
        if not token:
            raise ValueError(f"Credentials for {self.display_name} are not configured.")
        return {"Authorization": "Bearer " + token}


def _config_path(path=None):
    raw = path or os.getenv("AGENTX_REMOTE_MCP_CONFIG", "config/mcp_servers.yaml")
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else ROOT / candidate


def load_remote_server_configs(path=None, *, include_disabled=True):
    file_path = _config_path(path)
    try:
        data = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        if path is None and os.getenv("AGENTX_REMOTE_MCP_CONFIG") is None:
            return []
        raise ValueError("Remote MCP configuration file is unavailable.") from None
    except (OSError, yaml.YAMLError):
        raise ValueError("Remote MCP configuration could not be read.") from None
    if not isinstance(data, dict) or set(data) - {"servers"} or not isinstance(data.get("servers", []), list):
        raise ValueError("Remote MCP configuration must contain a servers list.")
    results, ids, names = [], set(), set()
    for item in data.get("servers", []):
        if not isinstance(item, dict):
            raise ValueError("Remote MCP server entries must be objects.")
        allowed = {"id", "display_name", "endpoint", "transport", "auth_env_var",
                   "timeout_seconds", "enabled"}
        if set(item) - allowed:
            raise ValueError("Unknown remote MCP configuration field.")
        try:
            config = RemoteServerConfig(
                server_id=item["id"], display_name=item["display_name"],
                endpoint=item["endpoint"], transport=item.get("transport", "streamable-http"),
                auth_env_var=item.get("auth_env_var"),
                timeout_seconds=float(item.get("timeout_seconds", 20)),
                enabled=item.get("enabled", False))
            if type(config.enabled) is not bool:
                raise ValueError
            config.validate()
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid remote MCP server configuration: {item.get('id', 'unknown')}.") from None
        if config.server_id in ids or config.display_name in names:
            raise ValueError("Remote MCP IDs and display names must be unique.")
        ids.add(config.server_id)
        names.add(config.display_name)
        if include_disabled or config.enabled:
            results.append(config)
    return results
