import os
from unittest.mock import patch

from askr.voice import tasks


def test_hidden_claude_never_gets_an_api_key():
    # 2026-11-02: an inherited ANTHROPIC_API_KEY (from askr's .env) made every
    # background task fail with "Credit balance is too low".
    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-x", "ANTHROPIC_AUTH_TOKEN": "t", "PATH": "/bin"}):
        env = tasks.claude_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["PATH"] == "/bin"


def test_run_passes_the_clean_env(tmp_path):
    class Proc:
        returncode, stdout, stderr = 0, '{"result": "391", "is_error": false}', ""

    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-x"}), \
         patch.object(tasks.subprocess, "run", return_value=Proc()) as run:
        ok, result = tasks._run_claude("17*23?", str(tmp_path))
    assert (ok, result) == (True, "391")
    assert "ANTHROPIC_API_KEY" not in run.call_args.kwargs["env"]


def test_resolve_project_by_name_or_path(tmp_path):
    proj = tmp_path / "Leaps"
    proj.mkdir()
    with patch.object(tasks.os.path, "expanduser", side_effect=lambda p: p.replace("~", str(tmp_path))):
        assert tasks.resolve_project("~/Desktop/missing") == ""
    assert tasks.resolve_project(str(proj)) == str(proj)
    assert tasks.resolve_project("") == ""


def test_heavy_work_runs_inside_the_project(tmp_path):
    seen = []
    t = tasks.Tasks(runner=lambda task, folder, cwd, tier: (seen.append(cwd), (True, "ok"))[1])
    with patch.object(tasks, "TASKS_DIR", str(tmp_path / "logs")):
        t.start("refactor the backend", cwd=str(tmp_path))
        t.finished.get(timeout=5)
        t.start("look something up")
        t.finished.get(timeout=5)
    assert seen[0] == str(tmp_path)                       # in the project
    assert seen[1].startswith(str(tmp_path / "logs"))     # no project: its own folder


def _argv_for(tier, tmp_path):
    class Proc:
        returncode, stdout, stderr = 0, '{"result": "ok", "is_error": false}', ""
    with patch.object(tasks.subprocess, "run", return_value=Proc()) as run:
        tasks._run_claude("x", str(tmp_path), "", tier)
    return run.call_args.args[0]


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def test_each_difficulty_picks_its_model_and_effort(tmp_path):
    for tier, (model, effort) in tasks.TIERS.items():
        argv = _argv_for(tier, tmp_path)
        assert (_flag(argv, "--model"), _flag(argv, "--effort")) == (model, effort)
    assert _flag(_argv_for("light", tmp_path), "--model") == "claude-haiku-5-5"
    assert _flag(_argv_for("heavy", tmp_path), "--model") == "claude-opus-5-6"


def test_missing_or_unknown_difficulty_is_standard(tmp_path):
    for d in ("", None, "HARD", "extreme"):
        assert tasks.tier_of(d) == "standard"
    assert tasks.tier_of(" Heavy ") == "heavy"
    assert _flag(_argv_for("bogus", tmp_path), "--model") == "claude-sonnet-5-6"


def test_start_passes_tier_to_runner_and_logs_it(tmp_path):
    seen = []
    t = tasks.Tasks(runner=lambda task, folder, cwd, tier: (seen.append((tier, folder)), (True, "ok"))[1])
    with patch.object(tasks, "TASKS_DIR", str(tmp_path / "logs")):
        t.start("rewrite the auth layer", difficulty="heavy")
        t.finished.get(timeout=5)
        t.start("what does main.py do")
        t.finished.get(timeout=5)
    assert [s[0] for s in seen] == ["heavy", "standard"]
    assert "model: claude-opus-5-6" in open(os.path.join(seen[0][1], "task.txt")).read()


def test_same_second_tasks_get_separate_folders(tmp_path):
    t = tasks.Tasks(runner=lambda task, folder, cwd, tier: (True, task))
    with patch.object(tasks, "TASKS_DIR", str(tmp_path / "logs")), \
         patch.object(tasks.time, "strftime", return_value="20261229-120000"):
        folders = [t.start(f"task {i}") for i in range(3)]
        dones = [t.finished.get(timeout=5) for _ in range(3)]
    assert len(set(folders)) == 3
    assert sorted(open(os.path.join(d.folder, "result.txt")).read() for d in dones) == ["task 0", "task 1", "task 2"]
