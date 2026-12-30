"""Environment configuration for AgentX."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    openai_api_key: str | None = field(default=None, repr=False)
    web_search_api_key: str | None = field(default=None, repr=False)
    amadeus_client_id: str | None = field(default=None, repr=False)
    amadeus_client_secret: str | None = field(default=None, repr=False)
    model_name: str = "gpt-4.1-mini"
    max_plan_steps: int = 12

    def credential_status(self) -> dict[str, bool]:
        """Return presence only, without exposing credential values."""
        return {
            "OPENAI_API_KEY": bool(self.openai_api_key),
            "WEB_SEARCH_API_KEY": bool(self.web_search_api_key),
            "AMADEUS_CLIENT_ID": bool(self.amadeus_client_id),
            "AMADEUS_CLIENT_SECRET": bool(self.amadeus_client_secret),
        }


def load_settings() -> Settings:
    """Load the project .env without overriding existing environment variables."""
    load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

    def optional_value(name: str) -> str | None:
        return os.getenv(name, "").strip() or None

    try:
        max_plan_steps = int(os.getenv("AGENTX_MAX_PLAN_STEPS", "12"))
        if not 1 <= max_plan_steps <= 100:
            raise ValueError
    except ValueError:
        max_plan_steps = 12

    return Settings(
        openai_api_key=optional_value("OPENAI_API_KEY"),
        web_search_api_key=optional_value("WEB_SEARCH_API_KEY"),
        amadeus_client_id=optional_value("AMADEUS_CLIENT_ID"),
        amadeus_client_secret=optional_value("AMADEUS_CLIENT_SECRET"),
        model_name=optional_value("MODEL_NAME") or "gpt-4.1-mini",
        max_plan_steps=max_plan_steps,
    )
