"""
Companion carry-over: what the user had typed (unsent) in the old session's
input box goes into the new session's first prompt. Found 2026-12-29: the
parser never matched because Claude Code draws footer lines under the input
box, and it read whichever terminal was focused, not the old session's.
"""

import json
import os
import shutil
import subprocess

import pytest

EXT = os.path.join(os.path.dirname(__file__), "..", "askr", "ide", "vscode-extension")
BORDER = "─" * 80

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def extract(screen: str):
    js = ("const { extractPendingInput } = require(process.argv[1]);"
          "let s='';process.stdin.on('data',d=>s+=d).on('end',()=>"
          "process.stdout.write(JSON.stringify(extractPendingInput(s))));")
    out = subprocess.run(["node", "-e", js, os.path.abspath(os.path.join(EXT, "pending_input.js"))],
                         input=screen, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def screen(box_lines, footer=("  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt", "  askr chat:15%")):
    history = ["> fix the voice bug", "", "⏺ Done. Pushed as f2bae26.", ""]
    return "\n".join(history + [BORDER] + list(box_lines) + [BORDER] + list(footer) + ["", ""])


def test_typed_text_above_the_footer_is_found():
    assert extract(screen(["> make the dashboard load faster"])) == "make the dashboard load faster"


def test_wrapped_multiline_entry_is_joined():
    text = extract(screen(["> first part of a long request that wraps", "  onto a second line"]))
    assert text == "first part of a long request that wraps onto a second line"


def test_empty_box_carries_nothing_not_an_old_prompt():
    assert extract(screen([">"])) is None
    assert extract(screen(["> "])) is None


def test_placeholder_hint_is_not_carried():
    assert extract(screen(['> Try "how does <filepath> work?"'])) is None


def test_boxed_style_and_chevron_prompt():
    assert extract("╭" + BORDER + "╮\n│ ❯ ship it │\n╰" + BORDER + "╯\n  ? for shortcuts\n") == "ship it"


def test_no_prompt_on_screen_is_none():
    assert extract("just some shell output\n$ ls\nfile.txt\n") is None
    assert extract("") is None


def test_lifecycle_companion_notification_names_the_old_terminal(tmp_path, monkeypatch):
    from askr.session import lifecycle
    from askr.voice import terminal
    notif = tmp_path / "notification.json"
    monkeypatch.setattr(lifecycle, "_NOTIFICATION_PATH", str(notif))
    monkeypatch.setattr(terminal, "session_pid", lambda sid: 4242 if sid == "old" else None)
    monkeypatch.setattr(lifecycle, "_get_ancestor_pids", lambda pid: [4200, 1])
    for name in ("_pre_kill_update_tools", "_write_launch_mode", "_spawn_terminal_app_fallback", "_speak"):
        monkeypatch.setattr(lifecycle, name, lambda *a, **k: None)
    monkeypatch.setattr("askr.state.writer.append_event", lambda *a, **k: None)
    lifecycle._open_companion_session(str(tmp_path), "old")
    n = json.loads(notif.read_text())
    assert n["type"] == "context"
    assert n["session_id"] == "old" and n["ancestor_pids"] == [4242, 4200, 1]
