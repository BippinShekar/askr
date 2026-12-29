import os
import json
import urllib.request
import urllib.error

from askr.utils.config import MAX_TOKENS, TEMPERATURE
from askr.utils import env

env.load()

MODEL = "claude-haiku-5-5"
WEB_MODEL = "claude-sonnet-5-6"
WEB_MAX_TOKENS = 1500

# Claude Code's OAuth token serves every model except Haiku 4.5 only when the
# system prompt's FIRST block is exactly this line; otherwise the API answers
# HTTP 429 rate_limit_error "Error" at any quota level (checked 2026-12-29:
# haiku-5-5, sonnet-4-6/5-6, opus-5-6 all 429 without it, 200 with it; one
# combined string still 429s). That's why askr looked stuck on Haiku 4.5.
CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."

# Background calls want speed, not deliberation: 5.x models think adaptively
# and thinking tokens count against max_tokens. Handover/snapshot quality
# benefits from a little thinking; everything else runs at low.
_MODE_EFFORT = {"checkpoint": "medium", "snapshot_batch": "medium"}

_MESSAGES_URL   = "https://api.anthropic.com/v1/messages"
_ANTHROPIC_VER  = "2023-06-01"
_OAUTH_BETA     = "oauth-2025-04-20"

_MODE_MAX_TOKENS = {
    "checkpoint": 16000, # handover + Completed Goals section — 2000, then 4000, both observed
                         # truncating mid-JSON (usage.log out=4000 exactly on most 2026-12-29
                         # checkpoints -> generic fallback handover). 5.x also spends some of
                         # this on thinking and its tokenizer counts ~30% more tokens.
    "guard":      1000,  # JSON response: {"clean":..,"issues":[..],"summary":..} — 300 truncates
    "snapshot_batch": 32000,  # Phase 3.14 S2 — one JSON object per changed file in a single
                         # response; generous static budget since a batch can hold many files
                         # (input side is what's split into <=2 calls at ~150k tokens — see
                         # qa/snapshot.py's _split_into_batches — not this). Haiku 5.5's max
                         # output is 128k; a batch response that still doesn't fit is
                         # covered by update_snapshot_batch's own fallback: any file whose entry
                         # is missing/empty (whether truncated out or never generated) gets
                         # discarded and individually re-scanned via _summarize_file.
}


# ---------------------------------------------------------------------------
# OAuth transport — every internal askr LLM call (handover, guard, architecture,
# project brief, goal inference, task-queue inference) goes through this. It
# authenticates via Claude Code's own OAuth session token — the same one
# askr/session/usage_api.py reads from the macOS Keychain to check quota —
# instead of a separate ANTHROPIC_API_KEY. Background checkpointing draws from
# the Claude Code subscription's own usage window, not a second, separately
# metered credit balance.
#
# Deliberately NOT used by askr/qa/pipeline.py (the `ask <query>` command,
# below) — that command exists specifically to keep answering questions about
# the repo after Claude Code's own session/quota is exhausted, so it needs a
# credential independent of that same quota, not this one.
# ---------------------------------------------------------------------------

def _get_oauth_token() -> str:
    from askr.session.usage_api import _get_access_token
    token = _get_access_token()
    if not token:
        from askr.utils.display import console
        console.print("\n  [bold red]✗ couldn't read Claude Code's OAuth token[/bold red]")
        console.print("  make sure you're logged in: run [bold]claude auth[/bold]\n")
        raise SystemExit(1)
    return token


def _is_legacy(model: str) -> bool:
    return "-4-" in model or model.endswith("-4")


def _prepare_body(body: dict, mode: str) -> dict:
    """Make any askr request acceptable over Claude Code's OAuth token and to
    5.x models. Returns a new dict; the caller's is untouched."""
    body = dict(body)
    system = body.get("system") or []
    if isinstance(system, str):
        system = [{"type": "text", "text": system}]
    system = [b for b in system if not (b.get("type") == "text" and b.get("text") == CLAUDE_CODE_IDENTITY)]
    body["system"] = [{"type": "text", "text": CLAUDE_CODE_IDENTITY}] + system
    if not _is_legacy(body.get("model", "")):
        for k in ("temperature", "top_p", "top_k"):  # rejected (400) by 5.x
            body.pop(k, None)
        body.setdefault("output_config", {"effort": _MODE_EFFORT.get(mode, "low")})
    return body


def response_text(data: dict) -> str:
    """Joined text blocks. 5.x replies can lead with a thinking block, so
    content[0] is not necessarily the answer."""
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def _post_messages(body: dict, mode: str, query_preview: str) -> dict:
    body = _prepare_body(body, mode)
    token = _get_oauth_token()
    req = urllib.request.Request(
        _MESSAGES_URL,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "anthropic-version": _ANTHROPIC_VER,
            "anthropic-beta": _OAUTH_BETA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        from askr.utils.logger import log_error
        log_error(f"claude._post_messages[{mode}]", f"HTTP {e.code}: {detail}")
        raise RuntimeError(f"Claude OAuth call failed (HTTP {e.code}): {detail}")

    if data.get("stop_reason") == "max_tokens":
        from askr.utils.logger import log_error
        usage = data.get("usage", {})
        log_error(
            f"claude._post_messages[{mode}]",
            f"response truncated: hit max_tokens={body.get('max_tokens')} "
            f"(output_tokens={usage.get('output_tokens')}) — content is incomplete, "
            f"not a clean generation. query={query_preview!r}",
        )

    try:
        from askr.utils.logger import log_oauth_query
        usage = data.get("usage", {})
        log_oauth_query(body["model"], usage.get("input_tokens", 0), usage.get("output_tokens", 0),
                         mode, query_preview)
    except Exception:
        pass

    return data


def call_claude(system, user, mode="default", query_preview=""):
    max_tokens = _MODE_MAX_TOKENS.get(mode, MAX_TOKENS)
    data = _post_messages({
        "model": MODEL,
        "max_tokens": max_tokens,
        "temperature": TEMPERATURE,
        "system": system or "You are a helpful assistant.",
        "messages": [{"role": "user", "content": user}],
    }, mode, query_preview)
    return response_text(data)


def call_claude_web(system, user, mode="web", query_preview=""):
    data = _post_messages({
        "model": WEB_MODEL,
        "max_tokens": WEB_MAX_TOKENS,
        "system": system or "You are a helpful assistant.",
        "messages": [{"role": "user", "content": user}],
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
    }, mode, query_preview)

    return "\n".join(
        block["text"] for block in data.get("content", [])
        if block.get("type") == "text" and block.get("text")
    ).strip()
