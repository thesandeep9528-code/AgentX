"""Helpers for browser-native voice capture and playback."""

import base64
import binascii
from html import escape


def accept_browser_voice_event(event, session_state):
    """Store a reviewed browser transcript in the existing task input state."""
    if not isinstance(event, dict) or event.get("type") != "transcript":
        return False
    event_id = event.get("event_id")
    text = event.get("text")
    if not isinstance(event_id, str) or not event_id or not isinstance(text, str):
        return False
    text = text.strip()
    if not text or session_state.get("browser_voice_event_id") == event_id:
        return False
    if len(text) > 20_000:
        text = text[:20_000]
    session_state["browser_voice_event_id"] = event_id
    session_state["voice_transcript"] = text
    session_state["task_instruction"] = text
    return True


def browser_voice_error(event, session_state):
    """Return each browser permission/runtime error once for an app rerun."""
    if not isinstance(event, dict) or event.get("type") != "error":
        return None
    event_id = event.get("event_id")
    message = event.get("message")
    if not isinstance(event_id, str) or not event_id or not isinstance(message, str):
        return None
    if session_state.get("browser_voice_error_id") == event_id:
        return None
    session_state["browser_voice_error_id"] = event_id
    return message[:500]


def browser_voice_notice(event, session_state):
    """Return each informational browser voice notice once for a toast."""
    if not isinstance(event, dict) or event.get("type") != "notice":
        return None
    event_id = event.get("event_id")
    message = event.get("message")
    if not isinstance(event_id, str) or not event_id or not isinstance(message, str):
        return None
    if session_state.get("browser_voice_notice_id") == event_id:
        return None
    session_state["browser_voice_notice_id"] = event_id
    return message[:500]


def consume_browser_audio_fallback(event, session_state):
    """Decode one browser-recorded audio fallback event, once per event ID.

    Returns ``(audio_bytes, filename, error_message)``. Events that are not
    browser audio fallbacks return three ``None`` values.
    """
    if not isinstance(event, dict) or event.get("type") != "audio_fallback":
        return None, None, None
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return None, None, "The browser returned an invalid audio recording. Please retry."
    if session_state.get("browser_voice_audio_event_id") == event_id:
        return None, None, None
    session_state["browser_voice_audio_event_id"] = event_id

    encoded = event.get("audio_base64")
    mime = event.get("mime_type", "audio/webm")
    extensions = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4",
                  "audio/wav": "wav", "audio/x-wav": "wav"}
    extension = extensions.get(mime)
    if not extension:
        return None, None, "The browser returned an unsupported audio format. Please retry."
    if not isinstance(encoded, str) or not encoded or len(encoded) > 12 * 1024 * 1024:
        return None, None, "The browser audio recording was empty or too large. Please retry."
    try:
        audio = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None, None, "The browser audio recording could not be read. Please retry."
    if not audio or len(audio) > 8 * 1024 * 1024:
        return None, None, "The browser audio recording was empty or too large. Please retry."
    return audio, f"voice-input.{extension}", None


def speech_button_html(text):
    """Build an isolated browser SpeechSynthesis control for one response."""
    safe_text = escape((text or "")[:4_000], quote=True)
    return f'''<style>
.ax-speech-root {{ color:#d9e3f4; font:13px system-ui,sans-serif; }}
.ax-speech-root .row {{ display:flex; align-items:center; gap:8px; min-height:38px; }}
.ax-speech-root button {{ border:1px solid rgba(148,133,255,.34); border-radius:9px; padding:8px 12px;
  background:#151d2d; color:#edf2ff; cursor:pointer; }}
.ax-speech-root button:hover {{ border-color:#65d9ed; }}
.ax-speech-root span {{ color:#91a0b8; }}
</style><div class="ax-speech-root"><div class="row" data-text="{safe_text}">
<button type="button" id="speak">🔊 Speak response</button>
<button type="button" id="stop">Stop</button><span id="status" aria-live="polite"></span>
</div></div><script>
const root = document.currentScript.closest('.ax-speech-root');
const row = root.querySelector('.row');
const status = root.querySelector('#status');
const speak = root.querySelector('#speak');
const synth = window.speechSynthesis;
speak.addEventListener('click', () => {{
  if (!synth || typeof SpeechSynthesisUtterance === 'undefined') {{
    status.textContent = 'Speech playback is not supported in this browser.';
    return;
  }}
  synth.cancel();
  const utterance = new SpeechSynthesisUtterance(row.dataset.text);
  utterance.onstart = () => status.textContent = 'Speaking…';
  utterance.onend = () => status.textContent = 'Finished.';
  utterance.onerror = () => status.textContent = 'Speech playback failed. Try again.';
  synth.speak(utterance);
}});
root.querySelector('#stop').addEventListener('click', () => {{
  if (synth) synth.cancel();
  status.textContent = 'Speech stopped.';
}});
</script>'''
