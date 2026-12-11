"""Tests for Codex JSONL event parsing."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from ductor_bot.cli.base import CLIConfig
from ductor_bot.cli.codex_events import parse_codex_jsonl, parse_codex_stream_event
from ductor_bot.cli.codex_provider import CodexCLI
from ductor_bot.cli.executor import SubprocessResult
from ductor_bot.cli.stream_events import (
    AssistantTextDelta,
    ResultEvent,
    SystemInitEvent,
    ThinkingEvent,
    ToolUseEvent,
)

# -- parse_codex_jsonl (batch) --


def test_parse_empty_returns_empty() -> None:
    text, tid, saw_usage = parse_codex_jsonl("")
    assert text == ""
    assert tid is None
    assert saw_usage is False


def test_parse_thread_started() -> None:
    line = json.dumps({"type": "thread.started", "thread_id": "th-123"})
    _, tid, _ = parse_codex_jsonl(line)
    assert tid == "th-123"


def test_parse_agent_message_text() -> None:
    line = json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Hello!"},
        }
    )
    text, _, _ = parse_codex_jsonl(line)
    assert text == "Hello!"


def test_parse_reports_that_usage_was_seen() -> None:
    line = json.dumps(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 100, "output_tokens": 50},
        }
    )
    _, _, saw_usage = parse_codex_jsonl(line)
    assert saw_usage is True


def test_parse_multiple_lines() -> None:
    lines = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Part 1"},
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Part 2"},
                }
            ),
        ]
    )
    text, tid, _ = parse_codex_jsonl(lines)
    assert tid == "th-1"
    assert "Part 1" in text
    assert "Part 2" in text


def test_unparseable_lines_skipped() -> None:
    raw = "not json\n" + json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "OK"},
        }
    )
    text, _, _ = parse_codex_jsonl(raw)
    assert text == "OK"


_TOOL_START = {"type": "item.started", "item": {"type": "command_execution", "id": "tool"}}
_TOOL_END = {"type": "item.completed", "item": {"type": "command_execution", "id": "tool"}}


@pytest.mark.parametrize("streaming", [False, True], ids=["jsonl", "stream"])
@pytest.mark.parametrize(
    ("records", "expected_jsonl", "expected_stream"),
    [
        pytest.param([{"type": "turn.started"}, "Answer"], ["Answer"], ["Answer"], id="single"),
        pytest.param(
            [{"type": "turn.started"}, "Checking.", "Answer", "Answer"],
            ["Checking.", "Answer"],
            ["Checking.", "Answer"],
            id="duplicate-new-id",
        ),
        pytest.param(["Answer", "Answer"], ["Answer"], ["Answer"], id="duplicate-no-start"),
        pytest.param(
            [
                {"type": "turn.started"},
                "Answer",
                {"type": "turn.completed"},
                {"type": "turn.started"},
                "Answer",
            ],
            ["Answer", "Answer"],
            ["Answer", "Answer"],
            id="different-turns",
        ),
        pytest.param(
            [{"type": "turn.started"}, "Checking.", "Answer"],
            ["Checking.", "Answer"],
            ["Checking.", "Answer"],
            id="different-texts",
        ),
        pytest.param(
            ["Answer ", "Answer"],
            ["Answer ", "Answer"],
            ["Answer ", "Answer"],
            id="exact-match-only",
        ),
        pytest.param(
            ["Answer", _TOOL_START, "Answer"],
            ["Answer"],
            ["Answer", "Answer"],
            id="same-text-across-tool-start",
        ),
        pytest.param(
            [{"type": "turn.started"}, "A", _TOOL_START, _TOOL_END, "A"],
            ["A"],
            ["A", "A"],
            id="same-text-after-tool",
        ),
        pytest.param(
            [{"type": "turn.started"}, "A", _TOOL_START, _TOOL_END, "B", "A"],
            ["B", "A"],
            ["A", "B", "A"],
            id="different-texts-after-tool",
        ),
        pytest.param(
            [{"type": "turn.started"}, "A", "B", _TOOL_START, _TOOL_END, "A"],
            ["A"],
            ["A", "B", "A"],
            id="different-texts-before-tool",
        ),
        pytest.param(
            [{"type": "turn.started"}, "Checking.", _TOOL_START, _TOOL_END, "Answer", "Answer"],
            ["Answer"],
            ["Checking.", "Answer"],
            id="duplicate-after-tool",
        ),
        pytest.param(
            [
                {"type": "turn.started"},
                "Answer",
                {"type": "item.started", "item": {"type": "tool_call", "id": "call"}},
                "Answer",
            ],
            ["Answer"],
            ["Answer"],
            id="recovered-after-unknown-tool-start",
        ),
    ],
)
async def test_completed_agent_message_deduplication(
    monkeypatch: pytest.MonkeyPatch,
    records: list[str | dict[str, object]],
    expected_jsonl: list[str],
    expected_stream: list[str],
    streaming: bool,
) -> None:
    lines = [json.dumps({"type": "thread.started", "thread_id": "th-1"})]
    for index, record in enumerate(records):
        data = record
        if isinstance(record, str):
            data = {
                "type": "item.completed",
                "item": {"type": "agent_message", "id": f"item_{index}", "text": record},
            }
        lines.append(json.dumps(data))
    lines.append(json.dumps({"type": "turn.completed", "usage": {"output_tokens": 10}}))

    async def stream(*, line_handler, post_handler, **_kwargs):
        for line in lines:
            async for event in line_handler(line):
                yield event
        async for event in post_handler(SubprocessResult(MagicMock(returncode=0), b"")):
            yield event

    monkeypatch.setattr("ductor_bot.cli.codex_provider.run_streaming_subprocess", stream)
    cli = CodexCLI(CLIConfig(provider="codex"))
    # Repeat with the same session to ensure state never leaks across calls.
    for _ in range(2):
        if streaming:
            events = [event async for event in cli.send_streaming("hello", resume_session="th-1")]
            assert [
                event.text for event in events if isinstance(event, AssistantTextDelta)
            ] == expected_stream
            assert events[-1] == ResultEvent(
                type="result", result="\n".join(expected_stream), session_id="th-1", returncode=0
            )
        else:
            assert parse_codex_jsonl("\n".join(lines)) == ("\n".join(expected_jsonl), "th-1", True)


# -- parse_codex_stream_event (single line) --


def test_stream_empty_line() -> None:
    assert parse_codex_stream_event("") == []
    assert parse_codex_stream_event("   ") == []


def test_stream_invalid_json() -> None:
    assert parse_codex_stream_event("not json") == []


def test_stream_thread_started() -> None:
    line = json.dumps({"type": "thread.started", "thread_id": "th-abc"})
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], SystemInitEvent)
    assert events[0].session_id == "th-abc"


def test_stream_turn_completed() -> None:
    line = json.dumps(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 200},
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], ResultEvent)
    assert events[0].result == ""
    assert events[0].is_error is False
    assert not hasattr(events[0], "usage")


def test_stream_turn_failed() -> None:
    line = json.dumps(
        {
            "type": "turn.failed",
            "error": {"message": "Rate limited"},
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], ResultEvent)
    assert events[0].is_error is True
    assert events[0].result == "Rate limited"


def test_stream_agent_message() -> None:
    line = json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Hello"},
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], AssistantTextDelta)
    assert events[0].text == "Hello"


def test_stream_reasoning() -> None:
    line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "reasoning", "text": "Thinking..."},
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], ThinkingEvent)


def test_stream_command_execution() -> None:
    line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "command_execution"},
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].tool_name == "Bash"
    assert events[0].kind == "shell"


def test_stream_file_change() -> None:
    line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "file_change"},
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].tool_name == "Edit"
    assert events[0].kind == "file"


def test_stream_web_search_reads_string_query() -> None:
    item = {"type": "web_search", "query": "search example"}
    events = parse_codex_stream_event(json.dumps({"type": "item.started", "item": item}))
    assert len(events) == 1
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].tool_name == "WebSearch"
    assert events[0].kind == "web"
    assert events[0].parameters == {"query": "search example"}

    item["query"] = ["search example"]
    events = parse_codex_stream_event(json.dumps({"type": "item.started", "item": item}))
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].kind == "web"
    assert events[0].parameters is None


def test_stream_web_search_keeps_nested_parameters_with_top_level_query() -> None:
    item = {"type": "web_search", "query": "search example", "parameters": {"mode": "default"}}
    events = parse_codex_stream_event(json.dumps({"type": "item.started", "item": item}))
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].parameters == {"mode": "default", "query": "search example"}


def test_stream_todo_list_has_no_tool_kind() -> None:
    events = parse_codex_stream_event('{"type":"item.started","item":{"type":"todo_list"}}')
    assert len(events) == 1
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].kind is None


def test_stream_unknown_item_returns_empty() -> None:
    assert parse_codex_stream_event('{"type":"item.started","item":{"type":"unknown"}}') == []


def test_stream_mcp_tool_call() -> None:
    line = json.dumps(
        {
            "type": "item.started",
            "item": {
                "type": "mcp_tool_call",
                "name": "search_docs",
                "id": "mcp-1",
                "arguments": {"query": "slack plan block"},
            },
        }
    )
    events = parse_codex_stream_event(line)
    assert len(events) == 1
    assert isinstance(events[0], ToolUseEvent)
    assert events[0].tool_name == "search_docs"
    assert events[0].kind is None
    assert events[0].tool_id == "mcp-1"
    assert events[0].parameters == {"query": "slack plan block"}


def test_stream_unknown_type_returns_empty() -> None:
    line = json.dumps({"type": "something.else"})
    assert parse_codex_stream_event(line) == []
