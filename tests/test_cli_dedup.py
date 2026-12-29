"""askr dedup [dir]: compact a project's decision logs."""
import json
import os

import pytest

from askr.cli import askr as cli


def _write(path, rows):
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _count(path):
    with open(path) as f:
        return sum(1 for l in f if l.strip())


def test_compacts_both_files_in_named_project(tmp_path, capsys):
    sd = tmp_path / "askr_state"
    sd.mkdir()
    _write(sd / "decisions.jsonl", [{"decision": "Use the 2–3 day window"}] * 4 + [{"decision": "Other"}])
    _write(sd / "rejected_decisions.jsonl", [{"what_was_proposed": "Add a modal", "user_signal": "no"}] * 3)
    cli.cmd_dedup([str(tmp_path)])
    assert _count(sd / "decisions.jsonl") == 2
    assert _count(sd / "rejected_decisions.jsonl") == 1
    out = capsys.readouterr().out
    assert "5 → 2" in out and "3 duplicates removed" in out


def test_clean_files_reported_unchanged(tmp_path, capsys):
    sd = tmp_path / "askr_state"
    sd.mkdir()
    _write(sd / "decisions.jsonl", [{"decision": "A"}])
    cli.cmd_dedup([str(tmp_path)])
    assert "no duplicates" in capsys.readouterr().out


def test_missing_state_dir_exits(tmp_path):
    with pytest.raises(SystemExit):
        cli.cmd_dedup([str(tmp_path)])
