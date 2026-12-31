"""Environment configuration for AgentX."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    openai_api_key: str | None = field(default=None, repr=False)
    web_search_api_key: str | None = field(default=None, repr=False)
    tavily_api_key: str | None = field(default=None, repr=False)
    serpapi_key: str | None = field(default=None, repr=False)
    amadeus_client_id: str | None = field(default=None, repr=False)
    amadeus_client_secret: str | None = field(default=None, repr=False)
    model_name: str = "gpt-4.1-mini"
    max_plan_steps: int = 12
    max_execution_iterations: int = 3
    tool_timeout_seconds: int = 60
    max_tool_retries: int = 2
    document_chunk_size: int = 4000
    document_chunk_overlap: int = 400
    max_document_size_mb: int = 20

    def credential_status(self) -> dict[str, bool]:
        """Return presence only, without exposing credential values."""
        return {
            "OPENAI_API_KEY": bool(self.openai_api_key),
            "WEB_SEARCH_API_KEY": bool(self.web_search_api_key),
            "TAVILY_API_KEY": bool(self.tavily_api_key),
            "SERPAPI_KEY": bool(self.serpapi_key),
            "AMADEUS_CLIENT_ID": bool(self.amadeus_client_id),
            "AMADEUS_CLIENT_SECRET": bool(self.amadeus_client_secret),
        }


def load_settings() -> Settings:
    """Load the project .env without overriding existing environment variables."""
    load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

    def optional_value(name: str) -> str | None:
        return os.getenv(name, "").strip() or None

    def bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(os.getenv(name, str(default)))
            return value if minimum <= value <= maximum else default
        except ValueError:
            return default

    try:
        max_plan_steps = int(os.getenv("AGENTX_MAX_PLAN_STEPS", "12"))
        if not 1 <= max_plan_steps <= 100:
            raise ValueError
    except ValueError:
        max_plan_steps = 12

    document_chunk_size = bounded_int("AGENTX_DOCUMENT_CHUNK_SIZE", 4000, 500, 20_000)
    document_chunk_overlap = bounded_int("AGENTX_DOCUMENT_CHUNK_OVERLAP", 400, 0, 19_999)
    if document_chunk_overlap >= document_chunk_size:
        document_chunk_overlap = min(400, document_chunk_size - 1)
    return Settings(
        openai_api_key=optional_value("OPENAI_API_KEY"),
        web_search_api_key=optional_value("WEB_SEARCH_API_KEY"),
        tavily_api_key=optional_value("TAVILY_API_KEY"),
        serpapi_key=optional_value("SERPAPI_KEY"),
        amadeus_client_id=optional_value("AMADEUS_CLIENT_ID"),
        amadeus_client_secret=optional_value("AMADEUS_CLIENT_SECRET"),
        model_name=optional_value("MODEL_NAME") or "gpt-4.1-mini",
        max_plan_steps=max_plan_steps,
        max_execution_iterations=bounded_int("AGENTX_MAX_EXECUTION_ITERATIONS", 3, 1, 20),
        tool_timeout_seconds=bounded_int("AGENTX_TOOL_TIMEOUT_SECONDS", 60, 1, 3600),
        max_tool_retries=bounded_int("AGENTX_MAX_TOOL_RETRIES", 2, 0, 5),
        document_chunk_size=document_chunk_size,
        document_chunk_overlap=document_chunk_overlap,
        max_document_size_mb=bounded_int("AGENTX_MAX_DOCUMENT_SIZE_MB", 20, 1, 100),
    )


def validate_production_settings(settings: Settings | None = None, *, environ=None) -> list[str]:
    """Return missing production configuration names without revealing values."""
    env = os.environ if environ is None else environ
    if env.get("VERCEL") != "1" and env.get("AGENTX_ENV") != "production":
        return []
    configured = settings or load_settings()
    missing = []
    if not configured.openai_api_key:
        missing.append("OPENAI_API_KEY")
    if not env.get("DATABASE_URL", "").startswith(("postgres://", "postgresql://")):
        missing.append("DATABASE_URL (PostgreSQL URL)")
    if env.get("AGENTX_QUEUE_BACKEND", "").lower() != "postgres":
        missing.append("AGENTX_QUEUE_BACKEND=postgres")
    if env.get("AGENTX_STORAGE_BACKEND", "").lower() != "postgres_s3":
        missing.append("AGENTX_STORAGE_BACKEND=postgres_s3")
    if not env.get("AGENTX_OBJECT_STORAGE_BUCKET"):
        missing.append("AGENTX_OBJECT_STORAGE_BUCKET")
    if not [item for item in env.get("AGENTX_ALLOWED_ORIGINS", "").split(",") if item.strip()]:
        missing.append("AGENTX_ALLOWED_ORIGINS")
    return missing
