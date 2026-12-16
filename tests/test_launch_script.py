"""
Claude launches go through a self-deleting script instead of typed text.
Found 2026-12-16: a typed `claude --allowedTools <long MCP list>` passed what
a tty accepts as input (~1 KB), got chopped, Claude never started, and the
prompt was then typed into zsh (an apostrophe left it at `quote>`).
"""

import os
import subprocess
from unittest.mock import patch

from askr.session import lifecycle


def test_launch_script_passes_long_tools_and_tricky_prompt_intact(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text('#!/bin/bash\npwd\nfor a in "$@"; do echo "ARG:$a"; done\n')
    fake.chmod(0o755)
    project = tmp_path / "my project"
    project.mkdir()
    tools = ",".join(f"mcp__claude-in-chrome__tool_{i}" for i in range(60))
    prompt = "Don't redo work — it's \"in flight\" there. $HOME `x`"

    with patch.object(lifecycle, "_LAUNCH_DIR", str(tmp_path / "launch")):
        script = lifecycle.write_launch_script(str(project), str(fake), f" --allowedTools {tools}", prompt)
    out = subprocess.run(["bash", script], capture_output=True, text=True).stdout.splitlines()

    assert os.path.realpath(out[0]) == os.path.realpath(project)   # started in the project
    assert out[1:] == ["ARG:--allowedTools", f"ARG:{tools}", f"ARG:{prompt}"]
    assert not os.path.exists(script)                               # deleted itself


def test_fallback_types_only_a_short_command(tmp_path):
    notif = tmp_path / "notification.json"
    notif.write_text('{"shown": false}')
    calls = []
    with patch.object(lifecycle, "_LAUNCH_DIR", str(tmp_path / "launch")), \
         patch.object(lifecycle.subprocess, "run", side_effect=lambda cmd, **k: calls.append(cmd)), \
         patch("time.sleep"):
        lifecycle._terminal_app_fallback_worker(str(tmp_path), "claude", " --allowedTools " + "x," * 900,
                                                "Don't stop", str(notif), delay=0)
    assert len(calls) == 1                         # no second keystroke step
    applescript = calls[0][-1]
    assert "bash " in applescript and len(applescript) < 400
