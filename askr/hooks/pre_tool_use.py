#!/usr/bin/env python3
"""
Claude Code Hook - PreToolUse

Fires before every tool execution. On significant write operations runs a
synchronous guard check. If architectural issues are found, blocks the write
and surfaces the reason directly to Claude so it can self-correct.

Significance thresholds:
  - First new file creation (Write to a path that doesn't exist yet)
  - 3rd file edit in a session (batch implementation detected)
  - Edit to a file listed as a core/shared interface in architecture.md

Blocking: outputs {"decision": "block", "reason": "..."} + exits 2 when
guard detects a real architectural contradiction. Exits 0 (allow) otherwise.
"""

import sys
import os
import json
import re
import shlex
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

_GUARD_SESSION_PATH  = os.path.expanduser("~/.config/askr/guard_session.json")
_GUARD_BLOCKS_PATH   = os.path.expanduser("~/.config/askr/guard_blocks.json")
_GUARD_COOLDOWN_SECS = 300   # don't re-trigger within 5 minutes
_BLOCK_TTL_SECS      = 86400 # expire block entries after 24 hours
_BATCH_THRESHOLD     = 3     # N file edits before a batch trigger fires
_ESCAPE_HATCH_COUNT  = 2     # allow through + escalate after this many consecutive blocks

# Claude Code's own scratchpad dirs (e.g. /private/tmp/claude-501/<cwd-slug>/<session-id>/scratchpad/...)
# are harness-designated temp space, not a sibling repo. The cross-repo guard must not
# treat writes there as a boundary violation.
_SCRATCH_DIR_RE = re.compile(r"^/(?:private/)?tmp/claude-[^/]+(?:/|$)")


def _cross_repo_allowed() -> bool:
    """Hosts that already sandbox each session to its own folders (e.g. Cyantist, which lets a run write only
    where it was granted) set ASKR_ALLOW_CROSS_REPO=1: the cross-repo check would only block those folders."""
    return os.environ.get("ASKR_ALLOW_CROSS_REPO", "").strip().lower() in ("1", "true", "yes", "on")


def _is_scratch_path(path: str) -> bool:
    if not path:
        return False
    return bool(_SCRATCH_DIR_RE.match(path))


def _load_session() -> dict:
    try:
        if os.path.exists(_GUARD_SESSION_PATH):
            with open(_GUARD_SESSION_PATH) as f:
                return json.load(f)
    except Exception:
        pass
    return {"write_count": 0, "last_trigger_at": None, "session_date": _today()}


def _save_session(data: dict):
    try:
        os.makedirs(os.path.dirname(_GUARD_SESSION_PATH), exist_ok=True)
        with open(_GUARD_SESSION_PATH, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _in_cooldown(session: dict) -> bool:
    last = session.get("last_trigger_at")
    if not last:
        return False
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
        return elapsed < _GUARD_COOLDOWN_SECS
    except Exception:
        return False


def _is_new_file(path: str) -> bool:
    if not path:
        return False
    return not os.path.exists(path)


def _is_shared_interface(path: str) -> bool:
    """Check if the file is flagged as a core/shared interface in architecture.md."""
    if not path:
        return False
    try:
        from askr.state.config import state_path
        arch_path = state_path("architecture.md")
        if not os.path.exists(arch_path):
            return False
        with open(arch_path) as f:
            content = f.read()
        filename = os.path.basename(path)
        lower = content.lower()
        name_lower = filename.lower()
        idx = lower.find(name_lower)
        if idx == -1:
            return False
        surrounding = lower[max(0, idx - 80):idx + 80]
        return any(k in surrounding for k in ("core", "shared", "interface", "api", "entry"))
    except Exception:
        return False


def _load_blocks() -> dict:
    try:
        if os.path.exists(_GUARD_BLOCKS_PATH):
            with open(_GUARD_BLOCKS_PATH) as f:
                blocks = json.load(f)
            # Expire stale entries — a block older than 24h is no longer actionable
            now = datetime.now(timezone.utc)
            expired = [
                path for path, entry in blocks.items()
                if _block_is_expired(entry, now)
            ]
            if expired:
                for path in expired:
                    del blocks[path]
                _save_blocks(blocks)
            return blocks
    except Exception:
        pass
    return {}


def _block_is_expired(entry: dict, now: datetime) -> bool:
    last_blocked = entry.get("last_blocked")
    if not last_blocked:
        return False
    try:
        age = (now - datetime.fromisoformat(last_blocked)).total_seconds()
        return age > _BLOCK_TTL_SECS
    except Exception:
        return False


def _save_blocks(blocks: dict):
    try:
        os.makedirs(os.path.dirname(_GUARD_BLOCKS_PATH), exist_ok=True)
        with open(_GUARD_BLOCKS_PATH, "w") as f:
            json.dump(blocks, f)
    except Exception:
        pass


def _block_tool(reason: str):
    """Output block decision to stdout and exit 2 to prevent the tool from running."""
    print(json.dumps({"decision": "block", "reason": reason}))
    sys.exit(2)


_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", ";;", "|&"}
_WRITE_REDIRECTS = {">", ">>", "&>", "&>>", ">|"}
_SHELLS = {"bash", "sh", "zsh", "dash"}


def _strip_heredocs(command: str) -> str:
    """Drop heredoc bodies: they're data fed to a program (a python script, a
    file's text), not paths this command touches. Found 2026-12-23: a python
    heredoc whose docstring mentioned '/CLAUDE.md).' was blocked as a write there."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        out.append(lines[i])
        m = _HEREDOC_RE.search(lines[i])
        i += 1
        if m:
            while i < len(lines) and lines[i].strip() != m.group(2):
                i += 1
            i += 1  # the terminator line
    return "\n".join(out)


def _shell_segments(command: str) -> list:
    """Split a command into simple commands (lists of words), honoring quotes
    and splitting on ; && || | & and newlines even with no space around them.
    Plain shlex.split kept `askr;` from `cd ~/x/askr; ls` as one token, which
    then "resolved" outside the repo and blocked a read."""
    if not command:
        return []
    text = _strip_heredocs(command).replace("\n", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = text.split()
    segments, current = [], []
    for tok in tokens:
        if tok in _SEPARATORS:
            segments.append(current)
            current = []
        else:
            current.append(tok)
    segments.append(current)
    return [s for s in segments if s]


def _command_index(tokens: list):
    for i, tok in enumerate(tokens):
        if tok.startswith("-") or "=" in tok.split("/", 1)[0]:
            continue
        return i
    return None


def _shell_script(tokens: list, idx: int):
    """The script of `bash|zsh|sh [-l] -c '<script>'`, else None."""
    if os.path.basename(tokens[idx]) not in _SHELLS:
        return None
    for j in range(idx + 1, len(tokens) - 1):
        if tokens[j].startswith("-") and "c" in tokens[j][1:] and not tokens[j].startswith("--"):
            return tokens[j + 1]
    return None


def _looks_like_path(tok: str) -> bool:
    if not tok or tok.startswith("-") or "://" in tok:
        return False
    if any(c.isspace() for c in tok) or "$" in tok:
        return False  # a quoted pattern or script ('/hey Nova/,$p'), not a path
    if "=" in tok.split("/", 1)[0]:
        return False  # FOO=/bar
    return tok.startswith("/") or tok.startswith("~") or tok.startswith("..")


def extract_bash_paths(command: str) -> list:
    """High-confidence filesystem path arguments in a shell command.

    Conservative by design (roadmap.md "Conservative detection": a false
    positive blocks a real Bash call). Only absolute, ~-relative and ../
    tokens count; the program itself (/bin/zsh), flags, URLs, env
    assignments, quoted patterns and heredoc bodies don't. `sh -c '<script>'`
    is looked into.
    """
    candidates = []
    for tokens in _shell_segments(command):
        idx = _command_index(tokens)
        if idx is None:
            continue
        script = _shell_script(tokens, idx)
        if script is not None:
            candidates.extend(extract_bash_paths(script))
            continue
        for tok in tokens[idx + 1:]:
            if _looks_like_path(tok):
                candidates.append(tok)
    return candidates


def _resolve_bash_path(candidate: str) -> str:
    """Resolve a candidate path token to an absolute, symlink-resolved path."""
    expanded = os.path.expanduser(candidate)
    return os.path.realpath(os.path.abspath(expanded))


_READ_ONLY_COMMANDS = {
    "ls", "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg",
    "wc", "file", "stat", "du", "df", "tree", "diff", "cmp",
    "md5", "md5sum", "shasum", "sha1sum", "sha256sum", "cksum",
    "realpath", "dirname", "basename", "pwd", "readlink",
    "xxd", "hexdump", "od", "strings", "jq", "yq",
    "which", "type", "nl", "column", "sort", "uniq", "cut", "tr", "comm",
    "lsof", "ps", "pgrep", "env", "date", "whoami", "id", "uname",
    "echo", "printf", "true", "false",
    # Change or inspect shell state only. A write after `cd /elsewhere &&`
    # still has the cd path checked, because the write segment isn't read-only.
    "cd", "pushd", "popd", "sleep", "test", "[", "command", "mdls", "mdfind",
    "plutil", "defaults", "sw_vers", "otool", "codesign", "spctl", "lipo",
}
_WRITE_COMMANDS = {
    "rm", "mv", "cp", "tee", "dd", "shred", "chmod", "chown", "chgrp",
    "mkdir", "rmdir", "touch", "ln", "install", "rsync", "truncate", "patch",
}
_GIT_READ_SUBCOMMANDS = {
    "log", "show", "diff", "status", "blame", "ls-files",
    "rev-parse", "remote", "describe", "shortlog", "reflog", "cat-file",
}
_GIT_VALUE_FLAGS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_HARMLESS_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}


def _redirect_targets(tokens: list) -> list:
    """Files this simple command writes by redirection (`> f`, `>> f`, `&> f`).
    `2>&1` / `>&2` duplicate a descriptor and write no file."""
    out = []
    for i, tok in enumerate(tokens):
        if tok in _WRITE_REDIRECTS and i + 1 < len(tokens):
            out.append(tokens[i + 1])
        elif tok == ">&" and i + 1 < len(tokens) and not tokens[i + 1].isdigit() and tokens[i + 1] != "-":
            out.append(tokens[i + 1])
    return [t for t in out if t not in _HARMLESS_TARGETS]


def _is_read_only_bash(command: str) -> bool:
    """True only if every simple command in `command` is confidently
    read-only — used to exempt Bash reads from the cross-repo check.
    Write/Edit/MultiEdit are unaffected by this.

    Conservative: anything not recognized as read-only — an unknown program,
    `python -c`, `xargs`, a redirect into a file — is "not read-only" and
    gets the write check. `sh -c '<script>'` is judged by its script.
    """
    if not command:
        return True
    for tokens in _shell_segments(command):
        if _redirect_targets(tokens):
            return False
        idx = _command_index(tokens)
        if idx is None:
            return False
        cmd = os.path.basename(tokens[idx])
        args = tokens[idx:]
        script = _shell_script(tokens, idx)
        if script is not None:
            if not _is_read_only_bash(script):
                return False
            continue
        if cmd == "find":
            if any(t in ("-delete", "-exec", "-execdir") for t in args):
                return False
            continue
        if cmd == "sed":
            if any(t == "--in-place" or t.startswith("-i") for t in args):
                return False
            continue
        if cmd == "perl":
            if any(t.startswith("-i") for t in args):
                return False
            continue
        if cmd in ("curl", "wget"):
            if any(t in ("-o", "-O", "--output") or t.startswith("-o") for t in args):
                return False
            continue
        if cmd == "git":
            # Skip global flags before the subcommand — including -C/-c, which
            # consume a separate following token (`git -C /some/path log`).
            sub = None
            i = 1
            while i < len(args):
                t = args[i]
                if t in _GIT_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                sub = t
                break
            if sub in _GIT_READ_SUBCOMMANDS:
                continue
            return False
        if cmd in _READ_ONLY_COMMANDS:
            continue
        return False  # a write command, or unrecognized (python, xargs, ...) — ambiguous
    return True


# ---------------------------------------------------------------------------
# Write-target detection (2026-12-29 rewrite)
# ---------------------------------------------------------------------------
# The old check treated a command as a write unless every part of it was a
# known read, and then counted EVERY path in it as a write target. So
# `ls /opt/homebrew/opt`, `cat ~/.codex/config.toml`, `../.venv/bin/python`,
# `unzip -l ~/Downloads/x.zip`, `sed '/^asyncio.run/d'`, a `for … do` loop,
# all got blocked (17 false blocks across grid/askr sessions in one day; zero
# real cross-repo writes). Now: find only what the command actually writes —
# redirects, rm/mv/cp/…, sed -i, curl -o, unzip/tar extract, git writes —
# following `cd` and `VAR=` within the command. Anything else (reads, unknown
# programs, interpreters) is allowed. Known, accepted gap: writes made from
# inside a script (python -c "open('x','w')") aren't seen.

_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_WRAPPERS = {"sudo", "nohup", "time", "nice", "command", "exec", "builtin", "caffeinate"}
_KEYWORD_PREFIXES = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "}", "time"}
_NO_WRITE_STARTS = {"for", "case", "select", "function", "done", "fi", "esac", "in", "return", "break",
                    "continue", "export", "local", "declare", "set", "unset", "source", ".", "alias", "trap"}
_ALL_OPERANDS = {"rm", "rmdir", "unlink", "touch", "mkdir", "truncate", "shred", "tee", "mv", "srm"}
_FIRST_IS_SPEC = {"chmod", "chown", "chgrp", "chflags", "xattr"}
_DEST_LAST = {"cp", "ln", "install", "rsync", "scp", "ditto"}
_GIT_READS = _GIT_READ_SUBCOMMANDS | {
    "ls-tree", "grep", "fetch", "check-ignore", "show-ref", "for-each-ref", "rev-list", "merge-base",
    "name-rev", "count-objects", "help", "version", "var", "whatchanged", "range-diff", "cherry",
    "ls-remote", "verify-commit", "check-attr", "archive",
}
_TEMP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", "/dev/")


def _expand_word(tok: str, vars_: dict):
    """Expand $VAR/${VAR} from assignments seen earlier and ~. None when it
    can't be known statically ($(…), `…`, an unset variable)."""
    if "$(" in tok or "`" in tok:
        return None
    missing = []

    def sub(m):
        name = m.group(1) or m.group(2)
        if name in vars_:
            return vars_[name]
        missing.append(name)
        return ""
    out = _VAR_RE.sub(sub, tok)
    if missing or "$" in out:
        return None
    return os.path.expanduser(out)


def _abs(tok: str, cwd, vars_: dict):
    p = _expand_word(tok, vars_)
    if not p or any(c in p for c in "*?[{"):
        return None  # unknown, or a glob — can't say what it names
    if not os.path.isabs(p):
        if not cwd:
            return None
        p = os.path.join(cwd, p)
    try:
        return os.path.realpath(p)
    except Exception:
        return None


def _operands(args: list, value_flags=()) -> list:
    out, i = [], 0
    while i < len(args):
        t = args[i]
        if t == "--":
            out.extend(args[i + 1:])
            break
        if t in value_flags:
            i += 2
            continue
        if t.startswith("-") and t != "-":
            i += 1
            continue
        out.append(t)
        i += 1
    return out


def _flag_value(args: list, names) -> list:
    vals = []
    for i, t in enumerate(args):
        for n in names:
            if t == n and i + 1 < len(args):
                vals.append(args[i + 1])
            elif n.startswith("--") and t.startswith(n + "="):
                vals.append(t[len(n) + 1:])
    return vals


def _segment_writes(cmd: str, args: list, cwd):
    """(written path words, writes-into-cwd) for one simple command, args
    excluding the program. Words are unexpanded."""
    words, into_cwd = [], False
    if cmd in _ALL_OPERANDS:
        words = _operands(args, {"-s", "--size", "-m", "--mode"} if cmd in ("truncate", "mkdir") else ())
    elif cmd in _FIRST_IS_SPEC:
        words = _operands(args)[1:]
    elif cmd in _DEST_LAST:
        t = _flag_value(args, ("-t", "--target-directory"))
        ops = _operands(args, {"-e", "--rsh", "--exclude", "--include", "-S", "--suffix", "-m", "-o", "-g"})
        words = t or ops[-1:] if len(ops) >= 2 or t else []
    elif cmd == "dd":
        words = [a[3:] for a in args if a.startswith("of=")]
    elif cmd in ("sed", "gsed", "perl"):
        if any(a == "--in-place" or a.startswith("--in-place=") or (a.startswith("-") and not a.startswith("--")
               and "i" in a[1:]) for a in args):
            has_script_flag = any(a in ("-e", "-f", "--expression", "--file") for a in args)
            # BSD/macOS `sed -i '' …` / `sed -i .bak …`: -i takes the backup suffix as its own word.
            a2 = []
            k = 0
            while k < len(args):
                a2.append(args[k])
                if args[k] == "-i" and k + 1 < len(args) and re.match(r"^(\.[\w.~-]*)?$", args[k + 1]):
                    k += 1
                k += 1
            ops = _operands(a2, {"-e", "-f", "--expression", "--file", "-I"})
            words = ops if has_script_flag else ops[1:]
    elif cmd in ("curl",):
        words = _flag_value(args, ("-o", "--output"))
        words += [a[2:] for a in args if a.startswith("-o") and len(a) > 2 and not a.startswith("--")]
        if any(a in ("-O", "--remote-name", "--remote-name-all") or (a.startswith("-") and not a.startswith("--")
               and "O" in a[1:]) for a in args):
            od = _flag_value(args, ("--output-dir",))
            words += od
            into_cwd = not od
    elif cmd == "wget":
        words = _flag_value(args, ("-O", "--output-document", "-P", "--directory-prefix"))
        into_cwd = not words and not any(a in ("-O-", "-q-") for a in args)
    elif cmd == "unzip":
        if not any(a in ("-l", "-v", "-t", "-Z", "-p", "-z") or (a.startswith("-") and set(a[1:]) & set("lvtpZ"))
                   for a in args if a.startswith("-")):
            words = _flag_value(args, ("-d",))
            into_cwd = not words
    elif cmd in ("tar", "gtar", "bsdtar"):
        mode = (args[0] if args and not args[0].startswith("-") else "") + "".join(
            a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
        long_ = {a for a in args if a.startswith("--")}
        if "x" in mode or "--extract" in long_ or "--get" in long_:
            words = _flag_value(args, ("-C", "--directory"))
            into_cwd = not words
        elif set(mode) & set("cru") or long_ & {"--create", "--append", "--update"}:
            words = _flag_value(args, ("-f", "--file"))
            if not words and args and not args[0].startswith("-") and "f" in args[0]:
                ops = _operands(args[1:])
                words = ops[:1]
    elif cmd == "patch":
        d = _flag_value(args, ("-d", "--directory"))
        words, into_cwd = d, not d
    elif cmd == "git":
        sub, i, gdir = None, 0, []
        while i < len(args):
            t = args[i]
            if t in _GIT_VALUE_FLAGS:
                if t == "-C" and i + 1 < len(args):
                    gdir.append(args[i + 1])
                i += 2
                continue
            if t.startswith("-"):
                i += 1
                continue
            sub = t
            break
        rest = args[i + 1:] if sub else []
        listing = sub in ("branch", "tag", "stash", "worktree", "remote", "config") and (
            not _operands(rest) or (rest and rest[0] in ("list", "show", "-l", "--list", "-a", "-r", "-v", "-vv",
                                                         "--get", "--get-all", "--get-regexp", "--show-current")))
        if sub and sub not in _GIT_READS and not listing:
            if gdir:
                words = gdir[-1:]
            else:
                into_cwd = True
    elif cmd == "find":
        acts = {"-delete", "-exec", "-execdir", "-ok", "-okdir"}
        if any(a in acts for a in args):
            j = next((k for k, a in enumerate(args) if a.startswith("-") or a in ("(", "!")), len(args))
            exec_cmd = ""
            for k, a in enumerate(args):
                if a in ("-exec", "-execdir", "-ok", "-okdir") and k + 1 < len(args):
                    exec_cmd = os.path.basename(args[k + 1])
            if "-delete" in args or exec_cmd in _ALL_OPERANDS | _FIRST_IS_SPEC | _DEST_LAST | {"sed", "perl"}:
                words = args[:j] or ["."]
    return words, into_cwd


def bash_write_targets(command: str, cwd=None, _vars=None) -> list:
    """[(word as written, absolute path)] that `command` writes to."""
    vars_ = dict(_vars or {"HOME": _HOME_DIR()})
    out = []
    for tokens in _shell_segments(command):
        # Redirections write wherever the command is (cwd as of this segment).
        for t in _redirect_targets(tokens):
            a = _abs(t, cwd, vars_)
            if a:
                out.append((t, a))
        redir = _WRITE_REDIRECTS | {">&", "<", "<<", "<<<", "<&", "<>"}
        toks = [t for k, t in enumerate(tokens)
                if t not in redir
                and not (k > 0 and tokens[k - 1] in redir)
                and not (t.isdigit() and k + 1 < len(tokens) and tokens[k + 1] in redir)]  # the 2 in 2>x
        # Leading keywords/assignments/wrappers.
        i = 0
        assigns = {}
        while i < len(toks):
            t = toks[i]
            m = _ASSIGN_RE.match(t)
            if m and "/" not in m.group(1):
                v = _expand_word(m.group(2), {**vars_, **assigns})
                assigns[m.group(1)] = v if v is not None else "\0unknown"
                i += 1
            elif t in _KEYWORD_PREFIXES or t in _WRAPPERS:
                i += 1
            elif t == "env":
                i += 1
                while i < len(toks) and (toks[i].startswith("-") or _ASSIGN_RE.match(toks[i])):
                    i += 2 if toks[i] in ("-u", "-C", "-S", "-P") else 1
            elif t == "timeout":
                i += 1
                while i < len(toks) and toks[i].startswith("-"):
                    i += 1
                i += 1  # the duration
            else:
                break
        if i >= len(toks):
            # Bare assignments persist for the rest of the command.
            vars_.update({k: v for k, v in assigns.items() if not v.startswith("\0")})
            for k, v in assigns.items():
                if v.startswith("\0"):
                    vars_.pop(k, None)
            continue
        prog = toks[i]
        cmd = os.path.basename(prog)
        args = toks[i + 1:]
        if cmd in _NO_WRITE_STARTS:
            continue
        if cmd in ("cd", "pushd"):
            ops = _operands(args)
            if not ops:
                cwd = vars_.get("HOME")
            elif ops[0] == "-":
                cwd = None
            else:
                cwd = _abs(ops[0], cwd, vars_)
            continue
        if cmd == "popd":
            cwd = None
            continue
        script = _shell_script(toks, i)
        if script is not None:
            out.extend(bash_write_targets(script, cwd, vars_))
            continue
        words, into_cwd = _segment_writes(cmd, args, cwd)
        for w in words:
            a = _abs(w, cwd, vars_)
            if a:
                out.append((w, a))
        if into_cwd and cwd:
            out.append((cwd, os.path.realpath(cwd)))
    return out


def _HOME_DIR() -> str:
    return os.path.expanduser("~")


def _exempt_target(abs_path: str) -> bool:
    if "askr_state" in abs_path or "/.claude" in abs_path or abs_path in _HARMLESS_TARGETS:
        return True
    if _is_scratch_path(abs_path):
        return True
    tmp = os.environ.get("TMPDIR", "")
    in_temp = (bool(tmp) and abs_path.startswith(os.path.realpath(tmp).rstrip("/") + "/")) or \
        any(abs_path.startswith(p) or abs_path + "/" == p for p in _TEMP_PREFIXES)
    # Temp space is free to write — unless it's a git checkout (a repo is a repo wherever it lives).
    return abs_path.startswith("/dev/") or (in_temp and not _git_root(abs_path))


def _git_root(path: str) -> str:
    d = path
    while d and d != "/":
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return ""


def _session_started_at(payload: dict) -> float:
    t = (payload or {}).get("transcript_path") or ""
    try:
        st = os.stat(t)
        return getattr(st, "st_birthtime", st.st_ctime)
    except Exception:
        return 0.0


def _protected(abs_path: str, payload: dict = None) -> bool:
    """Is a write here a write into ANOTHER repo? Only git checkouts are
    guarded — a cross-repo guard protects other projects, not the whole disk
    (Desktop deliverables, ~/Backups, ~/.config, a brand-new folder are
    fine). A repo this session created itself (`git init` / clone / a new
    worktree after the session started) is the session's own work, not
    another project."""
    root = _git_root(abs_path)
    if not root:
        return False
    started = _session_started_at(payload)
    if started:
        try:
            st = os.stat(os.path.join(root, ".git"))
            if getattr(st, "st_birthtime", st.st_ctime) > started:
                return False
        except Exception:
            pass
    return True


def find_cross_repo_bash_path(command: str, project_root: str, cwd: str = None, payload: dict = None):
    """The first path `command` writes inside another repo (as written in
    the command), or None. Reads never count. Fails open."""
    try:
        abs_root = os.path.realpath(project_root)
        targets = bash_write_targets(command or "", cwd if cwd is not None else os.getcwd())
    except Exception:
        return None
    for word, a in targets:
        if _exempt_target(a):
            continue
        if a != abs_root and not a.startswith(abs_root + os.sep) and _protected(a, payload):
            return word if os.path.isabs(os.path.expanduser(word)) else a
    return None


# ---------------------------------------------------------------------------
# Explicit permission for a cross-repo read/write
# ---------------------------------------------------------------------------
# User rule 2026-12-29: when they've explicitly asked for work outside the
# repo, the guard must let it through instead of blocking it three times.
# Permission = their latest message names the target folder (its name or
# path), or `askr guard allow <path>`. Once granted in a session it holds for
# the rest of that session.

_CROSS_REPO_ALLOW_PATH = os.path.expanduser("~/.config/askr/cross_repo_allow.json")
_HOME = os.path.expanduser("~")


def _target_root(abs_path: str) -> str:
    """The folder a permission covers: the git repo holding `abs_path`, else
    the first two levels under $HOME (or /), e.g. ~/.config/askr."""
    probe = abs_path
    while probe and probe != os.path.dirname(probe):
        if os.path.exists(os.path.join(probe, ".git")):
            if probe != _HOME:
                return probe
            break
        probe = os.path.dirname(probe)
    base = _HOME if abs_path.startswith(_HOME + os.sep) else os.sep
    parts = os.path.relpath(abs_path, base).split(os.sep)
    return os.path.join(base, *parts[:2])


def _load_allow() -> dict:
    try:
        with open(_CROSS_REPO_ALLOW_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_allow(data: dict):
    try:
        os.makedirs(os.path.dirname(_CROSS_REPO_ALLOW_PATH), exist_ok=True)
        tmp = _CROSS_REPO_ALLOW_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, _CROSS_REPO_ALLOW_PATH)
    except Exception:
        pass


def allow_always(path: str) -> str:
    """`askr guard allow <path>`: permit that folder from every session."""
    root = _target_root(os.path.realpath(os.path.abspath(os.path.expanduser(path))))
    data = _load_allow()
    always = data.setdefault("always", [])
    if root not in always:
        always.append(root)
    _save_allow(data)
    return root


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _last_user_text(transcript_path: str) -> str:
    """The user's latest typed message in this session's transcript."""
    if not transcript_path or not os.path.exists(transcript_path):
        return ""
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 2_000_000))
            lines = f.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if entry.get("type") != "user" or entry.get("isMeta"):
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        else:
            continue
        text = text.strip()
        if text and not text.startswith("[Request interrupted"):
            return text
    return ""


def _mentions(text: str, root: str) -> bool:
    if not text:
        return False
    low = text.lower()
    forms = {root, root.replace(_HOME, "~", 1)}
    if any(f.lower() in low for f in forms):
        return True
    name = os.path.basename(root.rstrip(os.sep)).lstrip(".")
    if len(name) < 3 or name.lower() in ("users", "desktop", "documents", "downloads", "library", "tmp", "private"):
        return False
    return re.search(rf"(?<![\w-]){re.escape(name.lower())}(?![\w-])", low) is not None


def _user_permitted(abs_path: str, payload: dict) -> bool:
    """Has the user explicitly allowed work in the folder holding `abs_path`?"""
    try:
        root = _target_root(abs_path)
        data = _load_allow()
        sid = str((payload or {}).get("session_id") or "")
        granted = list(data.get("always") or []) + list((data.get("sessions") or {}).get(sid) or [])
        if any(_under(abs_path, g) for g in granted):
            return True
        if _mentions(_last_user_text((payload or {}).get("transcript_path") or ""), root):
            if sid:
                sessions = data.setdefault("sessions", {})
                if root not in sessions.setdefault(sid, []):
                    sessions[sid].append(root)
                _save_allow(data)
            return True
    except Exception:
        pass
    return False


def _cross_repo_block_message(target: str, project_root: str, abs_target: str) -> str:
    root = _target_root(abs_target)
    return (
        f"Cross-repo write blocked: {target} is outside the current project root ({project_root}). "
        f"If the user explicitly asked for work in {root}, ask them to confirm by naming that folder "
        f"in their next message (or to run `askr guard allow {root}`); it is then allowed for this session. "
        f"Do not retry this with another tool or a workaround."
    )


def _handle_bash(tool_input: dict, payload: dict = None):
    """Cross-repo boundary check for Bash commands.

    Bash's tool_input carries an opaque shell command string rather than a
    file_path, so it bypasses the Write/Edit file_path check entirely. This
    mirrors that check's logic on paths extracted from the command. Reads are
    exempt; a folder the user explicitly permitted is exempt. Fails open.
    """
    if _cross_repo_allowed():
        return
    try:
        from askr.state.config import get_state_dir as _gsd
        if not os.path.isdir(_gsd()):
            return
        project_root = os.path.dirname(os.path.normpath(_gsd()))
        command = tool_input.get("command", "")
        cwd = (payload or {}).get("cwd") or os.getcwd()
        offending = find_cross_repo_bash_path(command, project_root, cwd, payload)
        if offending:
            abs_target = _resolve_bash_path(offending if os.path.isabs(os.path.expanduser(offending))
                                            else os.path.join(cwd, offending))
            if _user_permitted(abs_target, payload or {}):
                return
            _block_tool(_cross_repo_block_message(offending, project_root, abs_target))
    except SystemExit:
        raise
    except Exception:
        pass


def main():
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        sys.exit(0)

    from askr.utils.hook_capture import capture_hook_payload
    capture_hook_payload("PreToolUse", payload)

    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input", {})

    # Bash gets only the cross-repo boundary check, then exits immediately —
    # the write_count/batch/shared-interface trigger pipeline below is
    # Write/Edit-specific and doesn't apply conceptually to shell commands.
    if tool_name == "Bash":
        _handle_bash(tool_input, payload)
        sys.exit(0)

    # Only care about write/edit operations
    if tool_name not in ("Write", "Edit", "MultiEdit"):
        sys.exit(0)

    try:
        from askr.state.config import get_state_dir
        if not os.path.isdir(get_state_dir()):
            sys.exit(0)
    except Exception:
        sys.exit(0)

    file_path = tool_input.get("file_path") or tool_input.get("path", "")

    # Skip askr's own state files — guard is for project code, not state artifacts
    if "askr_state" in file_path or ".claude" in file_path:
        sys.exit(0)

    # Scratch space (Claude Code's own harness-designated temp dirs) is never project
    # code — skip the cross-repo check AND the architectural guard trigger pipeline
    # below entirely. Previously only the cross-repo check exempted scratch paths;
    # new_file/batch_writes/shared_interface still fired on them, running the guard's
    # decisions/rejected_decisions matching (a path-blind substring match, see guard.py)
    # against content that was never in this project's scope to begin with.
    if _is_scratch_path(os.path.realpath(os.path.abspath(file_path))):
        sys.exit(0)

    # Cross-repo boundary check: block writes to paths outside the current project root.
    # Prevents a session in repo A from silently modifying repo B via handover continuation.
    try:
        from askr.state.config import get_state_dir as _gsd
        project_root = os.path.dirname(os.path.normpath(_gsd()))
        abs_file = os.path.realpath(os.path.abspath(file_path))
        abs_root = os.path.realpath(project_root)
        if (
            abs_file and abs_root
            and not abs_file.startswith(abs_root + os.sep) and abs_file != abs_root
            and not _is_scratch_path(abs_file)
            and _protected(abs_file, payload)
            and not _cross_repo_allowed()
            and not _user_permitted(abs_file, payload)
        ):
            _block_tool(_cross_repo_block_message(file_path, project_root, abs_file))
    except Exception:
        pass

    session = _load_session()
    blocks  = _load_blocks()

    # Reset counter if it's a new day
    if session.get("session_date") != _today():
        session = {"write_count": 0, "last_trigger_at": None, "session_date": _today()}

    # A human explicitly approved this exact file via `askr guard approve` —
    # let this one retry through, then clear the entry so it isn't treated as
    # permanently pre-approved for later, unrelated edits to the same file.
    if blocks.get(file_path, {}).get("approved"):
        del blocks[file_path]
        _save_blocks(blocks)
        _save_session(session)
        sys.exit(0)

    # Still awaiting a human decision from a prior escape-hatch — block again,
    # every retry, until approve/discard actually happens. Must not let
    # Claude keep attempting the same write while this is pending; that's
    # exactly the silent-bypass behavior this replaced.
    if blocks.get(file_path, {}).get("pending_approval"):
        _block_tool(
            f"Still awaiting human approval for {file_path} "
            f"(blocked {blocks[file_path].get('count', _ESCAPE_HATCH_COUNT)}x already). "
            f"Do not retry this write — tell the user to run "
            f"`askr guard approve {file_path}` or `askr guard discard {file_path}`."
        )

    # Previously-blocked files bypass the cooldown so retries are always checked
    previously_blocked = file_path in blocks
    if _in_cooldown(session) and not previously_blocked:
        sys.exit(0)

    session["write_count"] = session.get("write_count", 0) + 1

    trigger_reason = None

    if tool_name == "Write" and _is_new_file(file_path):
        trigger_reason = "new_file"
    elif session["write_count"] == _BATCH_THRESHOLD:
        trigger_reason = "batch_writes"
    elif _is_shared_interface(file_path):
        trigger_reason = "shared_interface"
    elif previously_blocked:
        # Retry of a previously-blocked file — re-check regardless of standard triggers
        trigger_reason = blocks[file_path].get("trigger_reason", "retry")

    if trigger_reason:
        # Escape hatch: after this many CONSECUTIVE blocks with no genuine
        # correction, this can no longer resolve itself — it requires an
        # explicit human decision, not a silent bypass. The old behavior let
        # the write through here with only an after-the-fact Discord
        # message ("allowing write through... requires manual review" —
        # but the write had already happened by the time anyone read that).
        # Confirmed in real use, twice: Claude retrying the same or a
        # superficially different approach twice is not evidence a human
        # ever reviewed it. Block again, mark pending_approval, and require
        # askr guard approve/discard before this file can be written at all.
        block_count = blocks.get(file_path, {}).get("count", 0)
        if block_count >= _ESCAPE_HATCH_COUNT:
            blocks.setdefault(file_path, {"count": block_count})
            blocks[file_path]["pending_approval"] = True
            _save_blocks(blocks)
            _save_session(session)
            _on_escape_hatch_pending_approval(file_path, blocks[file_path])
            _block_tool(
                f"Blocked {block_count}x without a genuinely different approach — this now "
                f"requires explicit human approval, not another retry. Stop attempting this "
                f"write. Tell the user: run `askr guard approve {file_path}` to allow it, or "
                f"`askr guard discard {file_path}` to reject it — then wait for their decision."
            )

        trigger = {
            "reason": trigger_reason,
            "tool": tool_name,
            "file_path": file_path,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        result = _run_guard(trigger)

        if not result.get("clean", True):
            # Do NOT update last_trigger_at — blocked writes must not enter cooldown
            # so the corrected retry will also be checked.
            blocks.setdefault(file_path, {"count": 0})
            blocks[file_path]["count"] = blocks[file_path].get("count", 0) + 1
            blocks[file_path]["last_blocked"] = datetime.now(timezone.utc).isoformat()
            blocks[file_path]["trigger_reason"] = trigger_reason
            blocks[file_path]["issues"] = result.get("issues", [])
            _save_blocks(blocks)
            _save_session(session)
            _on_block(result, file_path, trigger_reason)
            # _on_block calls _block_tool which exits — nothing below runs on block
        else:
            session["last_trigger_at"] = datetime.now(timezone.utc).isoformat()

    _save_session(session)
    sys.exit(0)


def _run_guard(trigger: dict) -> dict:
    """Run guard check synchronously. Returns {"clean": True} on any failure."""
    try:
        from askr.state.config import load_developer, get_state_dir
        from askr.session.guard import run_guard_check
        developer = load_developer()
        state_dir = get_state_dir()
        return run_guard_check(trigger, developer, state_dir)
    except Exception:
        return {"clean": True}


def _on_block(result: dict, file_path: str, trigger_reason: str):
    """Send Discord alert, log the block, then emit the block signal. Does not return (exits 2)."""
    issues  = result.get("issues", [])
    summary = result.get("summary", "Architectural issue detected.")

    reason_label = {
        "new_file":         "New file creation",
        "batch_writes":     "Batch file edits",
        "shared_interface": "Shared interface edit",
    }.get(trigger_reason, "Implementation change")

    issues_text = "\n".join(f"• {i}" for i in issues) if issues else ""
    block_reason = (
        f"Guard blocked: {summary}"
        + (f"\n\n{issues_text}" if issues_text else "")
        + "\n\nRevise your approach to address these architectural concerns before proceeding."
        + "\n\nIMPORTANT: Do NOT write any entry to decisions.jsonl or failed_approaches.md based on this guard block. Guard blocks are operational events, not architectural decisions. Writing guard concerns as decisions creates a self-reinforcing loop."
    )

    _send_discord_block_alert(file_path, reason_label, summary, issues)
    _append_guard_log_block(file_path, reason_label, summary, issues)
    _block_tool(block_reason)


def _send_discord_block_alert(file_path: str, reason_label: str, summary: str, issues: list):
    try:
        from askr.clients.discord import send_message
        issues_text = "\n".join(f"• {i}" for i in issues) if issues else ""
        msg = (
            f"⛔ **[askr guard] Blocked** — {reason_label}: `{os.path.basename(file_path)}`\n"
            f"{summary}"
            + (f"\n{issues_text}" if issues_text else "")
        )
        send_message(msg)
    except Exception:
        pass


def _append_guard_log_block(file_path: str, reason_label: str, summary: str, issues: list):
    try:
        from askr.state.config import get_state_dir
        from datetime import datetime
        log_path = os.path.join(get_state_dir(), "guard_log.md")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")

        lines = [f"\n## {ts} — {reason_label} [BLOCKED]"]
        lines.append(f"**File:** `{file_path}`")
        lines.append(f"**Summary:** {summary}")
        if issues:
            lines.append("**Issues:**")
            lines.extend(f"- {i}" for i in issues)
        lines.append("**Outcome:** Write blocked — awaiting Claude correction")
        lines.append("")

        header = ""
        if not os.path.exists(log_path):
            header = "# Guard Log\n\nAppend-only log of architectural warnings raised during implementation.\n"

        with open(log_path, "a") as f:
            if header:
                f.write(header)
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


_NOTIFICATION_PATH = os.path.expanduser("~/.config/askr/notification.json")


def _on_escape_hatch_pending_approval(file_path: str, block_entry: dict):
    """
    Blocked _ESCAPE_HATCH_COUNT times with no genuine correction — this can
    no longer resolve itself automatically. Used to auto-allow the write
    through here with only an after-the-fact Discord message; confirmed in
    real use (twice) that Claude retrying the same or a superficially
    different approach twice is not evidence a human ever reviewed it, so
    the write was going through with zero actual approval. Now: block stays
    in place, and this only ever announces that a decision is needed — the
    write itself does not proceed until `askr guard approve/discard` runs.
    """
    count  = block_entry.get("count", _ESCAPE_HATCH_COUNT)
    issues = block_entry.get("issues", [])
    issues_text = "\n".join(f"• {i}" for i in issues) if issues else ""

    try:
        from askr.clients.discord import send_message
        msg = (
            f"🚨 **[askr guard] Awaiting your approval** — `{os.path.basename(file_path)}`\n"
            f"Blocked {count}x without a genuine correction. Write is held, not allowed.\n"
            f"Run `askr guard approve {file_path}` or `askr guard discard {file_path}`."
            + (f"\n{issues_text}" if issues_text else "")
        )
        send_message(msg)
    except Exception:
        pass

    try:
        os.makedirs(os.path.dirname(_NOTIFICATION_PATH), exist_ok=True)
        with open(_NOTIFICATION_PATH, "w") as f:
            json.dump({
                "type": "guard_approval_pending",
                "message": f"Guard blocked {os.path.basename(file_path)} {count}x — awaiting your approval",
                "file_path": file_path,
                "issues": issues,
                "shown": False,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }, f)
    except Exception:
        pass

    try:
        from askr.state.config import get_state_dir
        log_path = os.path.join(get_state_dir(), "guard_log.md")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        lines = [
            f"\n## {ts} — Escape hatch [PENDING APPROVAL]",
            f"**File:** `{file_path}`",
            f"Blocked {count}x — Claude did not self-correct. Write held, not allowed through.",
            "**Outcome:** Awaiting `askr guard approve` or `askr guard discard`",
            "",
        ]
        header = ""
        if not os.path.exists(log_path):
            header = "# Guard Log\n\nAppend-only log of architectural warnings raised during implementation.\n"
        with open(log_path, "a") as f:
            if header:
                f.write(header)
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


if __name__ == "__main__":
    main()
