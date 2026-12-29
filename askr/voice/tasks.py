"""
Errands asked for by voice that have nothing to do with the open Claude Code
session — "open a random YouTube video", "look up X", "draft a reply to Y".
Typing those into the session (what happened before 2026-11-01) derails
whatever it's working on and clutters its transcript, so they run in a
separate, hidden headless Claude (`claude -p`, same "auto" permission mode
the user runs in) and the result is spoken back.

Each run gets its own folder under voice_tasks/ (no askr_state there, so
askr's hooks stay quiet) holding the prompt and the full output.
"""

import json
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass

TASKS_DIR = os.path.expanduser("~/.config/askr/voice_tasks")

# Model per task difficulty, picked by the voice agent (delegate_task's
# "difficulty"). Claude Code's own default would otherwise run every errand,
# even a one-line lookup in another repo, on the biggest model.
TIERS = {
    "light":    ("claude-haiku-5-5",  "low"),     # look something up in a repo, small edit, rename, run a command
    "standard": ("claude-sonnet-5-6", "medium"),  # a normal bug fix or feature in one area
    "heavy":    ("claude-opus-5-6",   "high"),    # multi-file refactor, new app, design, hard debugging
}
DEFAULT_TIER = "standard"


def tier_of(difficulty: str) -> str:
    d = (difficulty or "").strip().lower()
    return d if d in TIERS else DEFAULT_TIER
TIMEOUT_SECS = 30 * 60
_SYSTEM = ("You are running a background errand the user asked for by voice, away from their main "
           "coding session. Do it end to end without asking questions — make reasonable choices. "
           "Finish with one or two plain sentences saying what you did or found; they are read aloud.")


@dataclass
class Done:
    task: str
    result: str
    ok: bool
    folder: str


class Tasks:
    def __init__(self, runner=None):
        self.finished: queue.Queue = queue.Queue()
        self._runner = runner or _run_claude
        self._lock = threading.Lock()
        self.running: list = []

    def start(self, task: str, cwd: str = "", difficulty: str = DEFAULT_TIER) -> str:
        """Run `task` in the background. `cwd` is the project to run it in (its
        code, CLAUDE.md and hooks apply); without one it runs in its own empty
        folder. Prompt and output are always kept in the task's log folder."""
        # Unique even when two errands start in the same second — a shared
        # folder meant the second overwrote the first's prompt and result.
        base = os.path.join(TASKS_DIR, time.strftime("%Y%m%d-%H%M%S"))
        folder, n = base, 1
        while True:
            try:
                os.makedirs(folder)
                break
            except FileExistsError:
                n += 1
                folder = f"{base}-{n}"
        with open(os.path.join(folder, "task.txt"), "w") as f:
            f.write(task + (f"\n\n(cwd: {cwd})" if cwd else "")
                    + f"\n(difficulty: {tier_of(difficulty)}, model: {TIERS[tier_of(difficulty)][0]})")
        with self._lock:
            self.running.append(task)
        threading.Thread(target=self._run, args=(task, folder, cwd or folder, tier_of(difficulty)),
                         daemon=True).start()
        return folder

    def _run(self, task: str, folder: str, cwd: str, tier: str = DEFAULT_TIER):
        try:
            ok, result = self._runner(task, folder, cwd, tier)
        except Exception as e:
            ok, result = False, f"It failed: {e}"
        with open(os.path.join(folder, "result.txt"), "w") as f:
            f.write(result)
        with self._lock:
            if task in self.running:
                self.running.remove(task)
        self.finished.put(Done(task, result, ok, folder))


def claude_env() -> dict:
    """Environment for the hidden Claude: the user's Claude login, never an API key.
    Found 2026-11-02: askr's CLI loads ANTHROPIC_API_KEY from its .env, the
    daemon inherited it, and claude -p — which prefers an API key over the
    claude.ai login — failed every task with "Credit balance is too low"."""
    env = dict(os.environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(key, None)
    return env


def resolve_project(name: str) -> str:
    """A project the user named ("leaps", "~/Desktop/leaps", an absolute path)
    as an existing directory, or "" if it can't be found."""
    name = (name or "").strip()
    if not name:
        return ""
    for candidate in (os.path.expanduser(name), os.path.expanduser(f"~/Desktop/{name}")):
        if os.path.isdir(candidate):
            return os.path.abspath(candidate)
    desktop = os.path.expanduser("~/Desktop")
    try:
        for entry in os.listdir(desktop):
            if entry.lower() == name.lower() and os.path.isdir(os.path.join(desktop, entry)):
                return os.path.join(desktop, entry)
    except OSError:
        pass
    return ""


def create_project(name: str) -> str:
    """A new, empty project folder ~/Desktop/<name> for code the user asked for; '' if the name is unusable."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-.")
    if not slug:
        return ""
    path = os.path.join(os.path.expanduser("~/Desktop"), slug)
    os.makedirs(path, exist_ok=True)
    return path


def _run_claude(task: str, folder: str, cwd: str = "", tier: str = DEFAULT_TIER) -> tuple:
    model, effort = TIERS[tier_of(tier)]
    proc = subprocess.run(
        ["claude", "-p", "--permission-mode", "auto", "--output-format", "json",
         "--model", model, "--effort", effort,
         "--append-system-prompt", _SYSTEM, task],
        cwd=cwd or folder, env=claude_env(), capture_output=True, text=True, timeout=TIMEOUT_SECS,
        stdin=subprocess.DEVNULL)
    with open(os.path.join(folder, "output.json"), "w") as f:
        f.write(proc.stdout)
    if proc.stderr:
        with open(os.path.join(folder, "stderr.txt"), "w") as f:
            f.write(proc.stderr)
    try:
        data = json.loads(proc.stdout)
        return (not data.get("is_error") and proc.returncode == 0), str(data.get("result") or "").strip()
    except ValueError:
        return False, (proc.stderr or proc.stdout or "no output").strip()[-500:]
