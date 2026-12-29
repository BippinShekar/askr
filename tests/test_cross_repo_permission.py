"""
Cross-repo guard: no false blocks on reads, and explicit user permission
lets a cross-repo write through instead of failing it three times (user rule
2026-12-29). Every command in FALSE_BLOCKS was actually blocked in a real
session on 2026-12-22/23.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from askr.hooks import pre_tool_use as ptu

FALSE_BLOCKS = [
    "cd /Users/bippin/Desktop/askr; sed -n 120,200p askr/state/behavior_prefs.py",
    "tail -c 3000 /Users/bippin/.config/askr/voice_daemon.log; echo ----; grep -n x /Users/bippin/.config/askr/voice_heard.jsonl | tail",
    "cd /x && grep -rn y . | head; ls ~/Desktop",
    "grep -v Warning /tmp/out.txt | sed -n '/hey Nova/,$p'",
    "cat ~/.config/askr/voice_profile.json; sleep 4; grep -o '\"wake\": \"[^\"]*\"' ~/.config/askr/voice_status.json",
    "ls /Users/bippin/.config/askr/session_pids | wc -l",
    "cd /Users/bippin/Desktop/cyantist && ls && git log --oneline -8",
    "/bin/zsh -l -c 'cd / && ls ~/.config'",
    "sleep 240; grep -v Warning /tmp/x.output | tail -n +27",
    "ls ~/.claude/sessions 2>/dev/null | head -5",
]


class NoFalseBlocks(unittest.TestCase):
    def test_reads_seen_blocked_in_real_sessions_are_read_only(self):
        for cmd in FALSE_BLOCKS:
            self.assertTrue(ptu._is_read_only_bash(cmd), cmd)

    def test_semicolon_glued_to_a_path_is_not_part_of_it(self):
        self.assertEqual(ptu.extract_bash_paths("cd /a/askr; ls"), ["/a/askr"])

    def test_program_path_and_quoted_patterns_are_not_targets(self):
        self.assertEqual(ptu.extract_bash_paths("/bin/zsh -c 'echo hi'"), [])
        self.assertEqual(ptu.extract_bash_paths("sed -n '/hey Nova/,$p' f"), [])

    def test_heredoc_body_is_not_scanned_for_paths(self):
        cmd = "python3 - <<'EOF'\nprint('/CLAUDE.md).')\nEOF\nls"
        self.assertEqual(ptu.extract_bash_paths(cmd), [])

    def test_real_writes_are_still_writes(self):
        for cmd in ["rm -rf /etc/x", "echo hi > /etc/x", "cd /a; cp f /b/f", "sed -i s/a/b/ /etc/x",
                    "bash -c 'rm /etc/x'", "git -C /other commit -m x", "find /x -delete",
                    "ls > /tmp/listing"]:
            self.assertFalse(ptu._is_read_only_bash(cmd), cmd)
        self.assertEqual(ptu.extract_bash_paths("bash -c 'rm /etc/x'"), ["/etc/x"])
        self.assertIn("/b/f", ptu.extract_bash_paths("cd /a; cp f /b/f"))

    def test_fd_dup_and_dev_null_are_not_writes(self):
        self.assertTrue(ptu._is_read_only_bash("ls /x 2>&1 | head"))
        self.assertTrue(ptu._is_read_only_bash("cat /x 2>/dev/null"))


class ExplicitPermission(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = self._tmp.name
        self.project = os.path.join(base, "askr")
        self.other = os.path.join(base, "cyantist")
        for d in (self.project, self.other):
            os.makedirs(os.path.join(d, ".git"))
        os.makedirs(os.path.join(self.project, "askr_state"))
        self.transcript = os.path.join(base, "t.jsonl")
        self._cwd = os.getcwd()
        os.chdir(self.project)
        self._p = patch.object(ptu, "_CROSS_REPO_ALLOW_PATH", os.path.join(base, "allow.json"))
        self._p.start()

    def tearDown(self):
        self._p.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _say(self, text, tool_results_after=True):
        with open(self.transcript, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
            if tool_results_after:
                f.write(json.dumps({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}}) + "\n")

    def _bash(self, cmd, sid="s1"):
        payload = {"session_id": sid, "transcript_path": self.transcript}
        with patch.object(ptu, "_block_tool") as block:
            ptu._handle_bash({"command": cmd}, payload)
        return block

    def test_blocked_without_permission_and_message_says_how_to_allow(self):
        self._say("fix the voice bug")
        block = self._bash(f"touch {self.other}/x")
        block.assert_called_once()
        reason = block.call_args[0][0]
        self.assertIn(self.other, reason)
        self.assertIn("askr guard allow", reason)
        self.assertIn("Do not retry", reason)

    def test_naming_the_folder_allows_it_and_it_sticks_for_the_session(self):
        self._say("go into cyantist and fix why it can't join calls")
        self._bash(f"touch {self.other}/src/x.ts").assert_not_called()
        self._say("continue")  # later turn, folder not named again
        self._bash(f"rm {self.other}/old.ts").assert_not_called()
        self._bash(f"rm {self.other}/old.ts", sid="other-session").assert_called_once()

    def test_naming_the_path_allows_it(self):
        self._say(f"write the file into {self.other}/notes")
        self._bash(f"cp a {self.other}/notes/a").assert_not_called()

    def test_name_inside_another_word_does_not_count(self):
        self._say("the cyantist-bot repo is unrelated")
        self._bash(f"touch {self.other}/x").assert_called_once()

    def test_guard_allow_permits_every_session(self):
        self._say("nothing about it")
        self.assertEqual(ptu.allow_always(os.path.join(self.other, "src")), os.path.realpath(self.other))
        self._bash(f"touch {self.other}/x", sid="any").assert_not_called()

    def test_write_tool_respects_permission(self):
        self._say("edit cyantist's README")
        self.assertTrue(ptu._user_permitted(os.path.join(self.other, "README.md"),
                                            {"session_id": "s1", "transcript_path": self.transcript}))

    def test_non_repo_target_root_is_two_levels_under_home(self):
        home = os.path.expanduser("~")
        self.assertEqual(ptu._target_root(os.path.join(home, ".config", "askr", "voice", "x.json")),
                         os.path.join(home, ".config", "askr"))


if __name__ == "__main__":
    unittest.main()
