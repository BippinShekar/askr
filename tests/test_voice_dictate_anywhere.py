"""
Dictation into whatever app is in front (or a named one): "type what I say",
"dictate into WhatsApp". Text is pasted where the cursor is; "send it"
presses Return; "stop dictation" ends it.
"""

from unittest.mock import patch

import pytest

from askr.voice import mac, notes
from askr.voice.talker import Reply
from tests.test_voice_loop import _loop


@pytest.mark.parametrize("said,want", [
    ("type what I say", ("type", "")),
    ("dictate here", ("type", "")),
    ("start dictating", ("type", "")),
    ("dictate into WhatsApp", ("type", "WhatsApp")),
    ("transcribe what I say in Chrome.", ("type", "Chrome")),
    ("type what I say in the whatsapp app", ("type", "whatsapp")),
    ("transcribe what I say into Notes", ("notes", "")),
    ("take notes", ("notes", "")),
    ("jot down what I say from now on", ("notes", "")),
    ("write the tests in python", None),
    ("put the button in the header", None),
    ("stop dictation", None),
])
def test_what_starts_which_dictation(said, want):
    assert notes.start_target(said) == want


def test_type_text_pastes_and_restores_the_clipboard():
    runs, osa = [], []
    def fake_run(cmd, **k):
        runs.append((cmd[0], k.get("input")))
        class R: stdout = "what was copied before"; returncode = 0
        return R()
    with patch.object(mac.subprocess, "run", side_effect=fake_run), \
         patch.object(mac, "_osa", side_effect=lambda s: (osa.append(s), (True, "WhatsApp"))[1]), \
         patch("time.sleep"):
        result = mac.type_text("hello there ", "WhatsApp")
    assert result == "typed into WhatsApp"
    assert ("pbcopy", "hello there ") in runs
    assert runs[-1] == ("pbcopy", "what was copied before")     # clipboard put back
    assert 'tell application "WhatsApp" to activate' in osa[0] and 'keystroke "v" using command down' in osa[0]


def test_type_text_without_accessibility_says_how_to_fix_it():
    class R: stdout = ""; returncode = 0
    with patch.object(mac.subprocess, "run", return_value=R()), \
         patch.object(mac, "_osa", return_value=(False, "System Events got an error: osascript is not allowed to send keystrokes. (1002)")), \
         patch("time.sleep"):
        assert "Accessibility" in mac.type_text("hi")


def test_resolve_app_matches_spoken_names_to_real_ones():
    with patch.object(mac, "running_apps", return_value="Finder, Google Chrome, WhatsApp, Cursor, Notes"):
        assert mac.resolve_app("chrome") == "Google Chrome"
        assert mac.resolve_app("WhatsApp") == "WhatsApp"
        assert mac.resolve_app("slack") == ""


def test_loop_types_each_line_send_it_presses_return_and_stop_ends(tmp_path):
    loop, talker, speaker, _ = _loop(tmp_path, "Juno type what I say", Reply("x"))
    loop.gate.word = "Juno"
    with patch.object(mac, "open_app", return_value="opened"):
        loop.handle_command("type what I say")
    assert notes.active()["mode"] == "type"
    typed, sent = [], []
    with patch.object(mac, "type_text", side_effect=lambda t, app="": (typed.append(t), "typed into WhatsApp")[1]), \
         patch.object(mac, "press_return", side_effect=lambda app="": (sent.append(app), "sent")[1]), \
         patch.object(loop, "deliver") as deliver:
        for line in ["hey are we still on for 4pm", "send it", "stop dictation", "after stopping"]:
            loop.transcriber.text = line
            loop.handle_utterance(b"a")
    assert typed == ["hey are we still on for 4pm "]
    assert sent == [""]
    assert notes.active() is None
    deliver.assert_not_called()                 # nothing dictated went to Claude


def test_named_app_that_isnt_open_is_reported_not_typed_elsewhere(tmp_path):
    loop, talker, speaker, _ = _loop(tmp_path, "", Reply("x"))
    with patch.object(mac, "resolve_app", return_value=""), \
         patch.object(mac, "open_app", return_value="error: couldn't open"):
        result = loop.start_dictation(mode="type", app="Slak")
    assert result.startswith("error") and notes.active() is None
    assert "couldn't find" in speaker.said[-1]


def test_typing_failure_stops_dictation_and_says_why(tmp_path):
    loop, talker, speaker, _ = _loop(tmp_path, "", Reply("x"))
    notes.start(mode="type")
    with patch.object(mac, "type_text", return_value=mac._ACCESSIBILITY_HINT):
        loop.transcriber.text = "hello"
        loop.handle_utterance(b"a")
    assert notes.active() is None
    assert "Accessibility" in speaker.said[-1]


def test_agent_tool_routes_into(tmp_path):
    loop, *_ = _loop(tmp_path, "", Reply("x"))
    with patch.object(mac, "resolve_app", return_value="WhatsApp"), patch.object(mac, "open_app"):
        assert "WhatsApp" in loop._tool_start_dictation({"into": "whatsapp"})
    assert notes.active()["app"] == "WhatsApp"
    notes.stop()
    assert "app in front" in loop._tool_start_dictation({"into": "here"})
    notes.stop()
    with patch.object(notes, "_osascript", return_value=True):
        assert "Notes" in loop._tool_start_dictation({})
