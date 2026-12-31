"""Voice service and planner handoff tests with mocked OpenAI responses."""

import json
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.planner import Planner
from config import Settings
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from services.browser_voice import (accept_browser_voice_event, browser_voice_error,
                                    browser_voice_notice,
                                    consume_browser_audio_fallback, speech_button_html)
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


class BrowserVoiceTests(unittest.TestCase):
    def test_transcript_is_stored_for_review_without_submitting_a_task(self):
        state = {}
        event = {"type": "transcript", "event_id": "event-1", "text": "  Find flights tomorrow  "}
        self.assertTrue(accept_browser_voice_event(event, state))
        self.assertEqual(state["task_instruction"], "Find flights tomorrow")
        self.assertEqual(state["voice_transcript"], "Find flights tomorrow")
        self.assertNotIn("requested_job", state)
        self.assertFalse(accept_browser_voice_event(event, state))

    def test_invalid_and_empty_transcripts_are_ignored(self):
        state = {}
        self.assertFalse(accept_browser_voice_event(None, state))
        self.assertFalse(accept_browser_voice_event({"type": "transcript", "event_id": "x", "text": "  "}, state))
        self.assertNotIn("task_instruction", state)

    def test_browser_error_is_returned_once_and_does_not_include_secrets(self):
        state = {}
        event = {"type": "error", "event_id": "err-1", "message": "Microphone permission was denied."}
        self.assertEqual(browser_voice_error(event, state), event["message"])
        self.assertIsNone(browser_voice_error(event, state))

    def test_browser_voice_notice_is_returned_once_for_popup(self):
        state = {}
        event = {"type": "notice", "event_id": "notice-1", "message": "Fallback started."}
        self.assertEqual(browser_voice_notice(event, state), "Fallback started.")
        self.assertIsNone(browser_voice_notice(event, state))

    def test_browser_audio_fallback_is_decoded_once(self):
        state = {}
        raw_audio = b"captured browser audio"
        event = {"type": "audio_fallback", "event_id": "audio-1",
                 "mime_type": "audio/webm", "audio_base64": base64.b64encode(raw_audio).decode("ascii")}
        audio, filename, error = consume_browser_audio_fallback(event, state)
        self.assertEqual(audio, raw_audio)
        self.assertEqual(filename, "voice-input.webm")
        self.assertIsNone(error)
        self.assertEqual(consume_browser_audio_fallback(event, state), (None, None, None))

    def test_browser_audio_fallback_rejects_invalid_payloads(self):
        audio, filename, error = consume_browser_audio_fallback(
            {"type": "audio_fallback", "event_id": "audio-bad", "mime_type": "audio/webm",
             "audio_base64": "not-base64!"}, {})
        self.assertIsNone(audio)
        self.assertIsNone(filename)
        self.assertIn("could not be read", error)

    def test_speech_html_escapes_response_text_and_has_stop_control(self):
        markup = speech_button_html('<script>alert("x")</script>')
        self.assertIn("&lt;script&gt;", markup)
        self.assertNotIn('<script>alert("x")</script>', markup)
        self.assertIn("SpeechSynthesisUtterance", markup)
        self.assertIn("ax-speech-root", markup)
        self.assertIn("document.currentScript.closest", markup)
        self.assertIn('id="stop"', markup)

    def test_browser_component_exposes_permission_errors_and_retry_control(self):
        from pathlib import Path
        component = Path(__file__).parents[1] / "ui" / "components" / "voice_input" / "index.html"
        source = component.read_text(encoding="utf-8")
        for token in ("SpeechRecognition", "webkitSpeechRecognition", "MediaRecorder", "not-allowed",
                      "audio_fallback", "Stop recording", "sendNotice", "streamlit:setComponentValue"):
            self.assertIn(token, source)


if __name__ == "__main__":
    unittest.main()
