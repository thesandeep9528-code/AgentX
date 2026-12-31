"""Voice service and planner handoff tests with mocked OpenAI responses."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.planner import Planner
from config import Settings
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from services.voice_service import VoiceService, VoiceServiceError


def ready_plan():
    return {"status": "ready", "objective": "Calculate the result", "questions": [],
            "steps": [{"step_id": "s1", "description": "Calculate", "tool_name": "calculate",
                       "server_name": "AgentX Utilities", "arguments": {"expression": "2 + 2"},
                       "depends_on": [], "execution_type": "sequential"}]}


class VoiceServiceTests(unittest.TestCase):
    @staticmethod
    def client_mock():
        client = MagicMock()
        client.__enter__.return_value = client
        return client

    def test_transcription_uses_openai_and_returns_plain_text(self):
        client = self.client_mock()
        client.audio.transcriptions.create.return_value = SimpleNamespace(text="  Calculate two plus two.  ")
        with patch("services.voice_service.OpenAI", return_value=client) as openai:
            text = VoiceService(Settings(openai_api_key="test-key")).transcribe(b"audio", "clip.wav")
        self.assertEqual(text, "Calculate two plus two.")
        self.assertEqual(openai.call_args.kwargs["api_key"], "test-key")
        self.assertEqual(client.audio.transcriptions.create.call_args.kwargs["model"],
                         "gpt-4o-mini-transcribe")

    def test_speech_response_returns_playable_audio_bytes(self):
        client = self.client_mock()
        client.audio.speech.create.return_value = SimpleNamespace(content=b"fake-mp3-audio")
        with patch("services.voice_service.OpenAI", return_value=client):
            audio = VoiceService(Settings(openai_api_key="test-key")).synthesize("Completed.")
        self.assertEqual(audio, b"fake-mp3-audio")
        self.assertEqual(client.audio.speech.create.call_args.kwargs["response_format"], "mp3")

    def test_missing_key_and_empty_recording_are_clear_errors(self):
        with self.assertRaisesRegex(VoiceServiceError, "OPENAI_API_KEY"):
            VoiceService(Settings()).transcribe(b"audio")
        with self.assertRaisesRegex(VoiceServiceError, "Record audio"):
            VoiceService(Settings(openai_api_key="test-key")).transcribe(b"")

    def test_transcribed_instruction_enters_existing_planner(self):
        client = self.client_mock()
        client.audio.transcriptions.create.return_value = SimpleNamespace(text="Calculate two plus two")
        registry = ToolRegistry()
        registry.register(ToolInfo("AgentX Utilities", "calculate", "Calculate a value.",
            {"type": "object", "properties": {"expression": {"type": "string"}},
             "required": ["expression"], "additionalProperties": False}))
        model = MagicMock()
        model.complete_json.return_value = ready_plan()
        with patch("services.voice_service.OpenAI", return_value=client):
            transcript = VoiceService(Settings(openai_api_key="test-key")).transcribe(b"audio")
        Planner(registry, llm=model).plan(transcript)
        plan_input = json.loads(model.complete_json.call_args.args[1])
        self.assertEqual(plan_input["instruction"], "Calculate two plus two")
        self.assertEqual(plan_input["available_tools"][0]["tool_name"], "calculate")


if __name__ == "__main__":
    unittest.main()
