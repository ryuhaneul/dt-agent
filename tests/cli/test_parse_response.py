"""Tests for CLI response parsing -- the critical output->CLIResponse conversion."""

from __future__ import annotations

import json
from typing import Any

from ductor_bot.cli.claude_provider import _parse_response
from ductor_bot.cli.codex_events import parse_codex_jsonl

# -- Claude _parse_response --


def test_parse_empty_stdout() -> None:
    resp = _parse_response(b"", b"", 0)
    assert resp.is_error is True
    assert resp.result == ""


def test_parse_empty_stdout_uses_stderr_detail() -> None:
    resp = _parse_response(
        b"",
        b"No conversation found with session ID: stale-id\n",
        1,
    )
    assert resp.is_error is True
    assert resp.result == "No conversation found with session ID: stale-id"


def test_parse_valid_json_response() -> None:
    data = {
        "session_id": "sess-abc",
        "result": "Hello world!",
        "is_error": False,
        "duration_ms": 1500.0,
        "duration_api_ms": 1200.0,
        "total_cost_usd": 0.05,
        "num_turns": 3,
        "usage": {"input_tokens": 500, "output_tokens": 200},
        "modelUsage": {"claude-opus-4-20250514": {"input_tokens": 500}},
    }
    resp = _parse_response(json.dumps(data).encode(), b"", 0)
    assert resp.is_error is False
    assert resp.result == "Hello world!"
    assert resp.session_id == "sess-abc"
    assert resp.num_turns == 3
    assert resp.duration_ms == 1500.0
    # Figures in the CLI output are not read.
    assert not hasattr(resp, "total_cost_usd")
    assert not hasattr(resp, "usage")


def test_parse_error_response() -> None:
    data = {"result": "Rate limit exceeded", "is_error": True}
    resp = _parse_response(json.dumps(data).encode(), b"", 1)
    assert resp.is_error is True
    assert resp.result == "Rate limit exceeded"


def test_parse_invalid_json_stdout() -> None:
    resp = _parse_response(b"This is not JSON at all", b"", 1)
    assert resp.is_error is True
    assert "This is not JSON" in resp.result


def test_parse_stderr_captured() -> None:
    data = {"result": "OK", "is_error": False}
    resp = _parse_response(json.dumps(data).encode(), b"some warning text", 0)
    assert resp.is_error is False
    assert resp.result == "OK"


def test_parse_missing_fields_use_defaults() -> None:
    data: dict[str, Any] = {}
    resp = _parse_response(json.dumps(data).encode(), b"", 0)
    assert resp.result == ""
    assert resp.is_error is False
    assert resp.session_id is None


def test_parse_returncode_captured() -> None:
    data = {"result": "done", "is_error": False}
    resp = _parse_response(json.dumps(data).encode(), b"", 42)
    assert resp.returncode == 42


# -- Codex parse_codex_jsonl --


def test_codex_parse_legacy_message_format() -> None:
    """The message/assistant/content[] format used by openclaw-compat."""
    line = json.dumps(
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Legacy output"}],
        }
    )
    text, _, _ = parse_codex_jsonl(line)
    assert text == "Legacy output"


def test_codex_parse_fallback_item_text() -> None:
    """Top-level item.text with empty type should be extracted."""
    line = json.dumps({"item": {"type": "", "text": "Fallback text"}})
    text, _, _ = parse_codex_jsonl(line)
    assert text == "Fallback text"


def test_codex_parse_thread_id_fallback() -> None:
    """thread_id at top level (not in thread.started event)."""
    line = json.dumps({"thread_id": "fallback-tid"})
    _, tid, _ = parse_codex_jsonl(line)
    assert tid == "fallback-tid"


def test_codex_parse_usage_fallback() -> None:
    """usage at top level (not in turn.completed event)."""
    line = json.dumps({"usage": {"total_tokens": 999}})
    _, _, saw_usage = parse_codex_jsonl(line)
    assert saw_usage is True


def test_claude_exit_after_answer() -> None:
    from ductor_bot.cli.types import ExitAfterAnswer

    for answer in ("", "a" * 2500):
        final = {"type": "result", "result": answer}
        for payload in (final, [{"type": "assistant"}, final]):
            raw = json.dumps(payload).encode()
            response = _parse_response(raw, b"warning", 1)
            assert response.exit_after_answer == ExitAfterAnswer(1, answer)
            assert response.model_dump(exclude={"exit_after_answer", "returncode"}) == (
                _parse_response(raw, b"warning", 0).model_dump(
                    exclude={"exit_after_answer", "returncode"}
                )
            )
            for code in (0, -1, None, True):
                assert _parse_response(raw, b"", code).exit_after_answer is None

    for raw in (
        b"",
        b"broken",
        b"[]",
        b'{"type":"assistant","result":"text"}',
        b'{"type":"result","is_error":true,"result":"error"}',
        b'[{"type":"result","result":"ok"},{"type":"result","is_error":true}]',
    ):
        assert _parse_response(raw, b"", 1).exit_after_answer is None
