"""Duplicate detection for the append-only askr_state/*.jsonl logs.

The writers used to check `text.lower() in raw_file_text`. The file holds
json.dumps output, which escapes non-ASCII ("–" -> "\\u2013"), quotes and
newlines, so any decision containing one never matched and was re-appended
on every checkpoint (grid: 11,986 rows, 5,393 unique). Compare parsed values
instead, normalised so whitespace/markdown/case noise doesn't defeat it.
"""
import json
import os
import re

_WS_RE = re.compile(r"\s+")
_MD_RE = re.compile(r"[*_`]+")

# Fields that identify an entry, per file. A rejection is keyed on what was
# proposed plus the user's words: realtime rows can share a placeholder
# proposal ("(see session transcript)") while being different vetoes.
KEY_FIELDS = {
    "decisions.jsonl": ("decision",),
    "rejected_decisions.jsonl": ("what_was_proposed", "user_signal"),
}


def norm(text: str) -> str:
    text = _MD_RE.sub("", text or "")
    return _WS_RE.sub(" ", text).strip().casefold()


def existing_keys(path: str, field: str) -> set:
    keys = set()
    if not os.path.exists(path):
        return keys
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                v = json.loads(line).get(field, "")
            except Exception:
                continue
            if isinstance(v, str) and v.strip():
                keys.add(norm(v))
    return keys


def _row_key(row: dict, fields: tuple) -> str:
    parts = [row.get(f, "") for f in fields]
    if not all(isinstance(p, str) for p in parts) or not norm(parts[0]):
        return ""
    return "\x1f".join(norm(p) for p in parts)


def compact(path: str, fields: tuple) -> tuple[int, int]:
    """Rewrite `path` keeping the first row for each key. Unparseable lines
    and rows without the key are kept as-is. Returns (before, after)."""
    if not os.path.exists(path):
        return 0, 0
    from askr.state.writer import file_lock

    with file_lock(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [l for l in f if l.strip()]
        seen, out = set(), []
        for line in lines:
            try:
                row = json.loads(line)
                k = _row_key(row, fields) if isinstance(row, dict) else ""
            except Exception:
                out.append(line)
                continue
            if k:
                if k in seen:
                    continue
                seen.add(k)
            out.append(line)
        if len(out) != len(lines):
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(l if l.endswith("\n") else l + "\n" for l in out)
            os.replace(tmp, path)
    return len(lines), len(out)
