"""Helpers for browser-native voice capture and playback."""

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


def speech_button_html(text):
    """Build an isolated browser SpeechSynthesis control for one response."""
    safe_text = escape((text or "")[:4_000], quote=True)
    return f'''<!doctype html>
<html><head><meta charset="utf-8"><style>
body {{ margin:0; background:transparent; color:#d9e3f4; font:13px system-ui,sans-serif; }}
.row {{ display:flex; align-items:center; gap:8px; min-height:38px; }}
button {{ border:1px solid rgba(148,133,255,.34); border-radius:9px; padding:8px 12px;
  background:#151d2d; color:#edf2ff; cursor:pointer; }}
button:hover {{ border-color:#65d9ed; }}
span {{ color:#91a0b8; }}
</style></head><body><div class="row" data-text="{safe_text}">
<button type="button" id="speak">🔊 Speak response</button>
<button type="button" id="stop">Stop</button><span id="status" aria-live="polite"></span>
</div><script>
const row = document.querySelector('.row');
const status = document.querySelector('#status');
const speak = document.querySelector('#speak');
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
document.querySelector('#stop').addEventListener('click', () => {{
  if (synth) synth.cancel();
  status.textContent = 'Speech stopped.';
}});
</script></body></html>'''
