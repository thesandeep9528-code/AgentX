"""OpenAI JSON completion client for planning."""

import json

from openai import APIConnectionError, APIError, APIStatusError, OpenAI, RateLimitError

from config import load_settings


class LLMError(RuntimeError):
    """A safe, user-facing OpenAI integration error."""


class LLMClient:
    def __init__(self, settings=None):
        self.settings = settings or load_settings()

    def complete_json(self, system: str, user: str) -> dict:
        if not self.settings.openai_api_key:
            raise LLMError("OPENAI_API_KEY is not configured.")
        try:
            with OpenAI(api_key=self.settings.openai_api_key, timeout=45, max_retries=1) as client:
                response = client.chat.completions.create(
                    model=self.settings.model_name,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    response_format={"type": "json_object"},
                )
            content = response.choices[0].message.content
            result = json.loads(content or "")
            if not isinstance(result, dict):
                raise ValueError
            return result
        except RateLimitError:
            raise LLMError("OpenAI rate limit reached. Try again later.") from None
        except APIConnectionError:
            raise LLMError("Could not connect to OpenAI.") from None
        except APIStatusError as exc:
            raise LLMError(f"OpenAI returned HTTP {exc.status_code}.") from None
        except APIError:
            raise LLMError("OpenAI request failed.") from None
        except (ValueError, IndexError, AttributeError):
            raise LLMError("OpenAI returned an invalid JSON response.") from None
