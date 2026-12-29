"""
Dictation: everything said goes somewhere, no wake word needed, until "stop
dictation" (or "stop taking notes" / "stop typing").

  mode "notes"  "transcribe what I say into Notes" — one Apple Notes note,
                a paragraph per utterance.
  mode "type"   "type what I say", "dictate into WhatsApp", "transcribe this
                in Chrome" — pasted where the cursor is in that app, or in
                whatever app is in front (askr/voice/mac.py type_text).
                "Send it" presses Return (a chat message).

State lives in voice_notes.json so `askr voice notes on|off` and the voice
command agree.
"""

import html
import json
import os
import re
import subprocess
import time

STATE_PATH = os.path.expanduser("~/.config/askr/voice_notes.json")
# Dictation turns itself off after this long with nothing written — found
# 2026-11-01: left on, it silently swallowed every later "askr …" (and a
# YouTube video) into the note for half an hour.
IDLE_SECS = 300.0
last_error = ""  # why the last append failed in type mode (e.g. no Accessibility permission)

_START_RE = re.compile(r"\b(notes? app|into notes|in notes|onto notes|to notes|take notes|"
                       r"taking notes)\b", re.I)
_START_VERB_RE = re.compile(r"\b(transcrib\w*|dictat\w*|write|type|take|put|jot|note)\b", re.I)
_STOP_RE = re.compile(r"\b(stop|end|quit|finish|done)\b.{0,20}\b(notes?|dictat\w*|transcrib\w*|typing)\b", re.I)
# Typing anywhere needs a dictation word or "what I say" — "write the tests in
# python" must stay an ordinary request.
_TYPE_INTENT_RE = re.compile(r"\b(dictat\w*|transcrib\w*|what i(?:'m| am)? (?:say|saying|speak|speaking)|"
                             r"as i (?:say|speak|talk)|type (?:this|for me|what))\b", re.I)
_TYPE_APP_RE = re.compile(r"\b(?:into|in|on|onto|to)\s+(?:the\s+)?([A-Za-z][\w.&' -]{1,30}?)"
                          r"(?:\s+(?:app|window|chat|tab))?\s*(?:[.,!?]|$)", re.I)
_HERE_WORDS = {"here", "this", "it", "this app", "this window", "the front app", "whatever is open",
               "what i say", "what i'm saying"}
_SEND_RE = re.compile(r"^\W*(send|send it|send that|hit enter|press enter)\W*$", re.I)


def start_target(command: str):
    """("notes", "") or ("type", app — "" for the app in front), or None."""
    if wants_stop(command):
        return None
    if _START_RE.search(command) and _START_VERB_RE.search(command):
        return ("notes", "")
    if not _TYPE_INTENT_RE.search(command):
        return None
    if re.search(r"\b(jot\w*|notes?)\b", command, re.I):
        return ("notes", "")  # "jot down what I say" is a note, not typing
    app = ""
    m = _TYPE_APP_RE.search(command)
    if m:
        app = m.group(1).strip().rstrip("'")
        if app.lower() in _HERE_WORDS or app.lower().startswith(("what ", "it ")):
            app = ""
    return ("type", app)


def wants_start(command: str) -> bool:
    return start_target(command) is not None


def wants_send(text: str) -> bool:
    return bool(_SEND_RE.match(text or ""))


def wants_stop(text: str) -> bool:
    return bool(_STOP_RE.search(text))


def active(now: float | None = None) -> dict | None:
    try:
        with open(STATE_PATH) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    now = time.time() if now is None else now
    if now - float(state.get("last") or state.get("started") or 0) > IDLE_SECS:
        stop()
        return None
    return state


def start(now: float | None = None, mode: str = "notes", app: str = "") -> str:
    """Start dictating; returns where it goes ("askr dictation — …" note title,
    or "typing into WhatsApp")."""
    if mode == "type":
        title = f"typing into {app}" if app else "typing into the app in front"
    else:
        title = time.strftime("askr dictation — %Y-%m-%d %H:%M", time.localtime(now))
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump({"title": title, "mode": mode, "app": app,
                   "started": now or time.time(), "last": now or time.time()}, f)
    if mode == "type":
        if app:
            from askr.voice import mac
            mac.open_app(app)  # bring it forward so the user sees where it goes
    else:
        _osascript(_script(title, "", create_only=True))
    return title


def stop():
    try:
        os.remove(STATE_PATH)
    except OSError:
        pass


def append(text: str) -> bool:
    state = active()
    if not state or not text.strip():
        return False
    if state.get("mode") == "type":
        from askr.voice import mac
        result = mac.type_text(text.strip() + " ", state.get("app") or "")
        global last_error
        last_error = "" if not result.startswith("error") else result.removeprefix("error: ")
        ok = not last_error
    else:
        ok = _osascript(_script(state["title"], f"<div>{html.escape(text.strip())}</div>"))
    if ok:
        state["last"] = time.time()
        try:
            with open(STATE_PATH, "w") as f:
                json.dump(state, f)
        except OSError:
            pass
    return ok


def _as_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _script(title: str, body_html: str, create_only: bool = False) -> str:
    t, b = _as_string(title), _as_string(body_html)
    # On creation, bring Notes forward on the note so the user watches it fill in.
    append_line = ("\n  show n\n  activate" if create_only
                   else f"\n    set body of n to (body of n) & {b}")
    return f'''tell application "Notes"
  set found to (notes whose name is {t})
  if (count of found) is 0 then
    set n to make new note with properties {{body:"<h1>" & {_as_string(html.escape(title))} & "</h1>"}}
  else
    set n to item 1 of found
  end if{append_line}
end tell'''


def _osascript(script: str) -> bool:
    try:
        return subprocess.run(["osascript", "-e", script], capture_output=True, timeout=15).returncode == 0
    except Exception:
        return False
