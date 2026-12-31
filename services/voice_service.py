"""One-shot speech-to-text and optional text-to-speech using OpenAI."""

from openai import APIConnectionError, APIError, APIStatusError, OpenAI, RateLimitError

from config import load_settings


class VoiceServiceError(RuntimeError):
    """Safe voice interaction error suitable for display in the UI."""


class VoiceService:
    def __init__(self, settings=None):
        self.settings = settings or load_settings()

    def _client(self):
        if not self.settings.openai_api_key:
            raise VoiceServiceError("OPENAI_API_KEY is not configured.")
        return OpenAI(api_key=self.settings.openai_api_key, timeout=60, max_retries=1)

    @staticmethod
    def _translate_error(exc):
        if isinstance(exc, RateLimitError):
            return VoiceServiceError("OpenAI rate limit reached. Try again later.")
        if isinstance(exc, APIConnectionError):
            return VoiceServiceError("Could not connect to OpenAI voice services.")
        if isinstance(exc, APIStatusError):
            return VoiceServiceError(f"OpenAI voice request returned HTTP {exc.status_code}.")
        return VoiceServiceError("OpenAI voice processing failed.")

    def transcribe(self, audio, filename="recording.wav"):
        if not isinstance(audio, (bytes, bytearray)) or not audio:
            raise VoiceServiceError("Record audio before requesting transcription.")
        if len(audio) > 24 * 1024 * 1024:
            raise VoiceServiceError("Recording exceeds the 24 MB transcription limit.")
        try:
            with self._client() as client:
                response = client.audio.transcriptions.create(
                    model="gpt-4o-mini-transcribe", file=(filename, bytes(audio)))
            text = response.text.strip()
            if not text:
                raise VoiceServiceError("No speech was recognized. Record again and retry.")
            return text
        except VoiceServiceError:
            raise
        except (RateLimitError, APIConnectionError, APIStatusError, APIError) as exc:
            raise self._translate_error(exc) from None
        except (AttributeError, TypeError, ValueError):
            raise VoiceServiceError("OpenAI returned an invalid transcription response.") from None

    def synthesize(self, text, voice="alloy"):
        if not isinstance(text, str) or not text.strip():
            raise VoiceServiceError("There is no response text to speak.")
        if len(text) > 4_000:
            text = text[:4_000]
        try:
            with self._client() as client:
                response = client.audio.speech.create(
                    model="gpt-4o-mini-tts", voice=voice, input=text, response_format="mp3")
            audio = response.content
            if not isinstance(audio, bytes) or not audio:
                raise VoiceServiceError("OpenAI returned an empty audio response.")
            return audio
        except VoiceServiceError:
            raise
        except (RateLimitError, APIConnectionError, APIStatusError, APIError) as exc:
            raise self._translate_error(exc) from None
        except (AttributeError, TypeError, ValueError):
            raise VoiceServiceError("OpenAI returned an invalid audio response.") from None
