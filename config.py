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

    return Settings(
        openai_api_key=optional_value("OPENAI_API_KEY"),
        web_search_api_key=optional_value("WEB_SEARCH_API_KEY"),
        amadeus_client_id=optional_value("AMADEUS_CLIENT_ID"),
        amadeus_client_secret=optional_value("AMADEUS_CLIENT_SECRET"),
    )
