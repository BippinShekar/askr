"""Every askr OAuth call must lead with Claude Code's identity block (else the
API 429s every model but Haiku 4.5) and must be valid for 5.x models."""
import json
from unittest.mock import patch

from askr.clients import claude

ID = {"type": "text", "text": claude.CLAUDE_CODE_IDENTITY}


def test_string_system_becomes_identity_then_original():
    b = claude._prepare_body({"model": "claude-haiku-5-5", "system": "Summarise."}, "x")
    assert b["system"] == [ID, {"type": "text", "text": "Summarise."}]


def test_block_system_kept_after_identity_and_identity_not_doubled():
    sys_ = [ID, {"type": "text", "text": "A", "cache_control": {"type": "ephemeral"}}]
    b = claude._prepare_body({"model": "claude-sonnet-5-6", "system": sys_}, "x")
    assert b["system"] == sys_


def test_missing_system_still_gets_identity():
    assert claude._prepare_body({"model": "claude-haiku-5-5"}, "x")["system"] == [ID]


def test_5x_drops_sampling_params_and_sets_effort():
    b = claude._prepare_body({"model": "claude-haiku-5-5", "temperature": 0.2, "top_p": 1}, "guard")
    assert "temperature" not in b and "top_p" not in b
    assert b["output_config"] == {"effort": "low"}
    assert claude._prepare_body({"model": "claude-haiku-5-5"}, "checkpoint")["output_config"] == {"effort": "medium"}


def test_caller_effort_wins():
    b = claude._prepare_body({"model": "claude-sonnet-5-6", "output_config": {"effort": "high"}}, "x")
    assert b["output_config"] == {"effort": "high"}


def test_legacy_model_keeps_temperature_and_no_effort():
    b = claude._prepare_body({"model": "claude-haiku-4-5-20251001", "temperature": 0.2}, "x")
    assert b["temperature"] == 0.2 and "output_config" not in b


def test_caller_dict_not_mutated():
    body = {"model": "claude-haiku-5-5", "system": "S", "temperature": 0.2}
    claude._prepare_body(body, "x")
    assert body == {"model": "claude-haiku-5-5", "system": "S", "temperature": 0.2}


def test_response_text_skips_leading_thinking_block():
    data = {"content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "Paris"}]}
    assert claude.response_text(data) == "Paris"


def test_call_claude_sends_prepared_body_and_reads_text_after_thinking():
    sent = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return json.dumps({"content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "ok"}],
                               "usage": {}, "stop_reason": "end_turn"}).encode()

    def fake_urlopen(req, timeout):
        sent.update(json.loads(req.data))
        return Resp()

    with patch.object(claude, "_get_oauth_token", return_value="t"), \
         patch.object(claude.urllib.request, "urlopen", fake_urlopen):
        assert claude.call_claude("Be brief.", "hi", mode="guard") == "ok"
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["system"][0] == ID and "temperature" not in sent
