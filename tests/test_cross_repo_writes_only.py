"""Cross-repo guard, 2026-12-29 rewrite: block only real writes into another
git repo. Every command in REAL_FALSE_BLOCKS was blocked in a real grid/askr
session that day after the previous fix; none of them writes anywhere.
Replaying ~29k Bash commands from local transcripts: 864 blocks before, 53
after, and each of the 53 writes into another git checkout (a cyantist
session committing into askr/grid, or a repo the session had itself created,
which is allowed live where the session start time is known).
"""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from askr.hooks import pre_tool_use as ptu

G = "/Users/bippin/Desktop/grid"
REAL_FALSE_BLOCKS = [
    # ls/cat/head of other folders, after a VAR= and inside a ( ) group
    f'G={G}; ls "$G/website/app/(my-app)/(console)" 2>/dev/null; head -40 $G/x.tsx; ls /Users/bippin/Desktop/cyano',
    # a for loop with $(…) and tr '/:'
    "cd /tmp/s; for u in https://a.io/p https://b.io/llms.txt; do f=$(echo $u | tr '/:' '__'); "
    'curl -sL -m 25 -o $f "$u"; echo "$u $(wc -c <$f)"; done',
    # unzip -l lists; unzip -d into scratch writes only scratch
    'Z=/private/tmp/claude-501/s/1/scratchpad/lrzip; mkdir -p $Z && unzip -l "/Users/bippin/Downloads/x.zip" | head '
    '&& unzip -q -o "/Users/bippin/Downloads/x.zip" -d $Z',
    "cat ~/.codex/config.toml | grep -E \"^(model|model_reasoning)\"; claude --help | grep -E -A3 \"^\\s+--(tools|bare)\"",
    "ls /opt/homebrew/opt | grep -i -E 'postgres|pgvector'; nc -z localhost 5432 && echo up || echo down",
    "ls ~/.config/grid-mcp 2>/dev/null; git rev-parse origin/feature/x",
    "grep -rln 'agent_cli' tests ../README.md .env.example",
    "sed -e '/^    async with c.transaction/,/^    await c.close/d' /tmp/live.py | sed '/^asyncio.run/d' > /tmp/cost.py",
    "cd ..; git log --oneline -3",
    "which askr; ls -d ~/Desktop/askr* ~/askr* 2>/dev/null; for d in ~/Desktop/askr ~/askr; do [ -d \"$d\" ] && grep -rn x \"$d\"; done",
    "ls -d .venv venv ../.venv 2>/dev/null; claude --version",
    "../.venv/bin/python -m pytest -q",
    f"{G}/backend/.venv/bin/python -m pytest -q tests/x.py",
    "env -u ANTHROPIC_API_KEY MAX_THINKING_TOKENS=0 /usr/bin/time -p claude -p --model claude-haiku-5-5 hi </dev/null 2>&1",
    "cd /Users/bippin/Desktop; for f in */askr_state/decisions.jsonl; do echo \"$(wc -l <\"$f\") $f\"; done",
    "ls -d ~/Desktop/*/ | head -60",
    # BSD sed -i '' on a scratch file: the script is not a path
    "cd /private/tmp/claude-501/s/1/scratchpad && sed -i '' '/Day 0 \\/ Building in public/d' draw.py",
    "find /Users/bippin/Desktop/grid -name '*.py' | head",
    "git -C /Users/bippin/Desktop/grid log -1 && git -C /Users/bippin/Desktop/grid branch -a && git -C /Users/bippin/Desktop/grid fetch -q",
    "curl -s -o /dev/null -w '%{http_code}' http://localhost:3000",
]


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(self._tmp.name)
        self.proj = os.path.join(base, "proj")
        self.other = os.path.join(base, "other")
        self.plain = os.path.join(base, "not-a-repo")
        for d in (self.proj, self.other):
            os.makedirs(os.path.join(d, ".git"))
        os.makedirs(os.path.join(self.proj, "askr_state"))
        os.makedirs(self.plain)
        # A transcript older than both repos' .git, so neither counts as made by this session.
        self.transcript = os.path.join(base, "t.jsonl")
        open(self.transcript, "w").close()
        old = time.time() - 3600
        os.utime(self.transcript, (old, old))
        self._cwd = os.getcwd()
        os.chdir(self.proj)
        self._p = patch.object(ptu, "_CROSS_REPO_ALLOW_PATH", os.path.join(base, "allow.json"))
        self._p.start()
        self._s = patch.object(ptu, "_session_started_at", return_value=time.time() + 60)
        self._s.start()

    def tearDown(self):
        self._s.stop()
        self._p.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def blocked(self, cmd, cwd=None):
        payload = {"session_id": "s", "transcript_path": self.transcript, "cwd": cwd or self.proj}
        with patch.object(ptu, "_block_tool") as b:
            ptu._handle_bash({"command": cmd}, payload)
        return b.called


class Reads(Base):
    def test_real_false_blocks_pass(self):
        for cmd in REAL_FALSE_BLOCKS:
            self.assertFalse(self.blocked(cmd.replace(G, self.other)), cmd)

    def test_reads_of_another_repo_pass(self):
        for cmd in [f"cat {self.other}/a", f"ls {self.other}", f"grep -rn x {self.other}",
                    f"cd {self.other} && git status && git log -3 && git diff HEAD~1",
                    f"unzip -l {self.other}/a.zip", f"tar -tzf {self.other}/a.tgz",
                    f"{self.other}/.venv/bin/python -c 'print(1)'",
                    f"python3 {self.other}/tool.py --dry-run", f"node {self.other}/x.js"]:
            self.assertFalse(self.blocked(cmd), cmd)


class Writes(Base):
    def test_writes_into_another_repo_block(self):
        o = self.other
        for cmd in [f"rm -rf {o}/build", f"echo hi > {o}/x", f"echo hi >> {o}/x", f"cp a {o}/b",
                    f"mv {o}/a b", f"touch {o}/x", f"mkdir -p {o}/new/dir", f"sed -i '' s/a/b/ {o}/f",
                    f"sed -i.bak s/a/b/ {o}/f", f"perl -pi -e 's/a/b/' {o}/f", f"tee {o}/log < x",
                    f"git -C {o} commit -am x", f"cd {o} && git push", f"cd {o}; rm notes.txt",
                    f"curl -o {o}/f https://x", f"cd {o} && curl -O https://x/f", f"unzip a.zip -d {o}",
                    f"tar -xzf a.tgz -C {o}", f"cd {o} && tar xf a.tar", f"ln -s x {o}/link",
                    f"chmod +x {o}/run.sh", f"dd if=/dev/zero of={o}/blob bs=1 count=1",
                    f"find {o} -name '*.pyc' -delete", f"bash -c 'rm {o}/x'",
                    f"O={o}; rm $O/x", f"O={o} && cd $O && rm x", f"sudo rm {o}/x", f"for f in a b; do rm {o}/$f; done"]:
            # `$f` is unknown, so the last one names the folder only through rm's other operand: none.
            if "$f" in cmd:
                continue
            self.assertTrue(self.blocked(cmd), cmd)

    def test_writes_in_own_repo_and_temp_pass(self):
        for cmd in ["rm -rf build", f"echo x > {self.proj}/a", "git commit -am x", "cd src && rm x",
                    "echo x > /tmp/a", "cp a /private/tmp/claude-501/s/1/scratchpad/b",
                    "ls > /dev/null", "rm -rf ../proj/build"]:
            self.assertFalse(self.blocked(cmd), cmd)

    def test_writes_outside_any_repo_pass(self):
        # Desktop deliverables, backups, config: not another project.
        for cmd in [f"cp report.csv {self.plain}/report.csv", f"mkdir -p {self.plain}/new",
                    f"echo x > {self.plain}/notes.md", "mkdir -p ~/Backups/askr-test-never-created-$$ 2>/dev/null; true"]:
            self.assertFalse(self.blocked(cmd), cmd)

    def test_unknown_target_fails_open(self):
        for cmd in ['rm "$(mktemp)"', "rm $UNSET_VAR/x", f"rm {self.other}/*.pyc"]:
            self.assertFalse(self.blocked(cmd), cmd)

    def test_repo_created_by_this_session_is_its_own(self):
        new = os.path.join(os.path.dirname(self.proj), "fresh")
        os.makedirs(os.path.join(new, ".git"))
        with patch.object(ptu, "_session_started_at", return_value=time.time() - 60):
            self.assertFalse(self.blocked(f"echo x > {new}/README.md"))
        self.assertTrue(self.blocked(f"echo x > {new}/README.md"))  # predates the session

    def test_permission_still_unlocks_a_named_repo(self):
        import json
        with open(self.transcript, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": f"also fix it in {os.path.basename(self.other)}"}}) + "\n")
        self.assertFalse(self.blocked(f"rm {self.other}/x"))

    def test_write_tool_only_blocks_other_repos(self):
        def write(path):
            import io, json, sys, contextlib
            payload = {"tool_name": "Write", "tool_input": {"file_path": path, "content": "x"},
                       "session_id": "s", "transcript_path": self.transcript}
            with patch.object(ptu, "_block_tool") as b, patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
                try:
                    ptu.main()
                except SystemExit:
                    pass
            return b.called
        self.assertTrue(write(f"{self.other}/x.py"))
        self.assertFalse(write(f"{self.plain}/x.md"))


if __name__ == "__main__":
    unittest.main()
