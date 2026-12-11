"""JSONL output parser for the OpenAI Codex CLI."""

from __future__ import annotations

import json
import logging
from typing import Any

from ductor_bot.cli.stream_events import (
    AssistantTextDelta,
    ResultEvent,
    StreamEvent,
    SystemInitEvent,
    ThinkingEvent,
    ToolKind,
    ToolUseEvent,
)

logger = logging.getLogger(__name__)


def _tool_parameters(item: dict[str, Any]) -> dict[str, Any] | None:
    query = item.get("query") if item.get("type") == "web_search" else None
    for key in ("arguments", "parameters", "input"):
        value = item.get(key)
        if isinstance(value, dict):
            return {**value, "query": query} if isinstance(query, str) else value
    if isinstance(query, str):
        return {"query": query}
    if isinstance(item.get("command"), str):
        return {"command": item["command"]}
    if isinstance(item.get("path"), str):
        return {"path": item["path"]}
    return None


def parse_codex_jsonl(raw: str, *, private_output: bool = False) -> tuple[str, str | None, bool]:
    """Parse Codex JSONL output into (result_text, thread_id, saw_usage).

    ``saw_usage`` only tells that a usage object was present, i.e. that the output was
    understood as Codex protocol; its numbers are not read.
    """
    lines = raw.strip().splitlines()
    result_parts: list[str] = []
    seen_agent_messages: set[str] = set()
    thread_id: str | None = None
    saw_usage = False

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue

        data = _try_parse_json(stripped, private_output=private_output)
        if data is None:
            continue

        thread_id = _extract_thread_id(data, thread_id)
        saw_usage = saw_usage or isinstance(data.get("usage"), dict)
        # Only clear pre-tool "thinking" text on item.started; clearing on
        # item.updated / item.completed would discard the final agent response
        # if the model emits it before calling a tool.
        if _is_tool_item(data) and data.get("type") == "item.started":
            result_parts.clear()
        if _is_duplicate_agent_message(data, seen_agent_messages):
            continue
        _extract_text(data, result_parts)

    return "\n".join(result_parts).strip(), thread_id, saw_usage


def codex_turn_completed(raw: str) -> bool:
    """Return whether the last turn-ending event reports completion."""
    completed = False
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("type") == "turn.completed":
            completed = True
        elif data.get("type") == "turn.failed":
            completed = False
    return completed


def _try_parse_json(line: str, *, private_output: bool = False) -> dict[str, Any] | None:
    """Try to parse a line as JSON dict, return None on failure."""
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        logger.debug(
            "Codex: skipping unparseable JSONL line: %.200s",
            f"private chars={len(line)}" if private_output else line,
        )
        return None
    return data if isinstance(data, dict) else None


def _extract_thread_id(data: dict[str, Any], current: str | None) -> str | None:
    """Extract thread_id from thread.started event or top-level field."""
    if current is not None:
        return current
    if data.get("type") == "thread.started" and isinstance(data.get("thread_id"), str):
        tid: str = data["thread_id"]
        return tid.strip()
    if isinstance(data.get("thread_id"), str):
        fallback_tid: str = data["thread_id"]
        return fallback_tid.strip()
    return current


def _is_tool_item(data: dict[str, Any]) -> bool:
    """Return True if the event represents a tool invocation."""
    item = data.get("item")
    if not isinstance(item, dict):
        return False
    item_type = item.get("type", "")
    return item_type in _CODEX_ITEM_TOOL_MAP or item_type == "mcp_tool_call"


def _is_duplicate_agent_message(data: dict[str, Any], seen: set[str]) -> bool:
    """Ignore exact repeats within a turn, resetting at tool starts."""
    event_type = data.get("type")
    if event_type == "turn.started" or (event_type == "item.started" and _is_tool_item(data)):
        seen.clear()
    if event_type != "item.completed":
        return False

    item = data.get("item")
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return False
    text = item.get("text")
    if not isinstance(text, str) or not text:
        return False
    if text in seen:
        return True
    seen.add(text)
    return False


def _extract_text(data: dict[str, Any], parts: list[str]) -> None:
    """Extract assistant text from Codex events.

    Only ``item.completed`` events are used for ``agent_message`` items to
    avoid triple-duplication across started/updated/completed.
    """
    event_type = data.get("type", "")

    if event_type in ("item.started", "item.updated", "item.completed"):
        _extract_item_text(data, parts, event_type)
        return

    if event_type == "message" and data.get("role") == "assistant":
        _extract_message_blocks(data, parts)
        return

    _extract_fallback_text(data, parts)


def _extract_item_text(data: dict[str, Any], parts: list[str], event_type: str) -> None:
    """Extract text from item events (only ``item.completed`` for agent messages)."""
    item = data.get("item")
    if (
        isinstance(item, dict)
        and item.get("type") == "agent_message"
        and event_type == "item.completed"
    ):
        text = item.get("text", "")
        if text:
            parts.append(text)


def _extract_message_blocks(data: dict[str, Any], parts: list[str]) -> None:
    """Extract text blocks from a ``message`` event."""
    for block in data.get("content", []):
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text", "")
            if text:
                parts.append(text)


def _extract_fallback_text(data: dict[str, Any], parts: list[str]) -> None:
    """Fallback: extract text from items with no explicit event type."""
    item = data.get("item")
    if isinstance(item, dict) and isinstance(item.get("text"), str):
        item_type = str(item.get("type", "")).lower()
        if item_type in ("", "agent_message"):
            parts.append(item["text"])


# -- Normalised single-line parser --

_CODEX_ITEM_TOOL_MAP: dict[str, str] = {
    "command_execution": "Bash",
    "file_change": "Edit",
    "web_search": "WebSearch",
    "todo_list": "TodoWrite",
}


_CODEX_TOOL_KINDS: dict[str, ToolKind] = {
    "command_execution": "shell",
    "file_change": "file",
    "web_search": "web",
}


def parse_codex_stream_event(
    line: str, *, seen_agent_messages: set[str] | None = None
) -> list[StreamEvent]:
    """Parse one JSONL line, optionally deduplicating with per-stream state."""
    stripped = line.strip()
    if not stripped:
        return []

    data = _try_parse_json(stripped)
    if data is None:
        logger.warning("Codex line unparseable: %s", stripped[:100])
        return []

    if seen_agent_messages is not None and _is_duplicate_agent_message(data, seen_agent_messages):
        return []
    return _dispatch_codex_event(data)


def _dispatch_codex_event(data: dict[str, Any]) -> list[StreamEvent]:
    """Route a parsed Codex event to the appropriate handler."""
    event_type = data.get("type", "")

    if event_type == "thread.started":
        logger.debug("Codex event parsed type=%s", event_type)
        tid = data.get("thread_id")
        return [
            SystemInitEvent(
                type="system",
                subtype="init",
                session_id=tid if isinstance(tid, str) else None,
            ),
        ]

    if event_type == "turn.completed":
        logger.debug("Codex event parsed type=%s", event_type)
        return [ResultEvent(type="result")]

    if event_type == "turn.failed":
        logger.debug("Codex event parsed type=%s", event_type)
        error = data.get("error", {})
        msg = error.get("message", "") if isinstance(error, dict) else ""
        return [ResultEvent(type="result", result=msg, is_error=True)]

    if event_type in ("item.started", "item.updated", "item.completed"):
        return _parse_codex_item(data)

    return []


def _parse_codex_item(data: dict[str, Any]) -> list[StreamEvent]:
    """Convert a Codex item event into normalised stream events.

    ``agent_message`` text is only emitted from ``item.completed`` to avoid
    triple-duplication.  Tool indicators are emitted from ``item.started``
    so they appear immediately.
    """
    item = data.get("item")
    if not isinstance(item, dict):
        return []

    event_type = data.get("type", "")
    item_type = item.get("type", "")

    if item_type == "agent_message":
        if event_type != "item.completed":
            return []
        text = item.get("text", "")
        return [AssistantTextDelta(type="assistant", text=text)] if text else []

    if item_type == "reasoning":
        return [ThinkingEvent(type="assistant", text=item.get("text", ""))]

    return _parse_tool_item(item, item_type, event_type)


def _parse_tool_item(item: dict[str, Any], item_type: str, event_type: str) -> list[StreamEvent]:
    """Extract tool indicator from a Codex item (``item.started`` only)."""
    if event_type != "item.started":
        return []
    if item_type == "mcp_tool_call":
        name = item.get("name") or item.get("tool_name") or "MCP"
        return [
            ToolUseEvent(
                type="assistant",
                tool_name=str(name),
                tool_id=item.get("id"),
                parameters=_tool_parameters(item),
            )
        ]
    tool_name = _CODEX_ITEM_TOOL_MAP.get(item_type)
    return (
        [
            ToolUseEvent(
                type="assistant",
                tool_name=tool_name,
                tool_id=item.get("id"),
                parameters=_tool_parameters(item),
                kind=_CODEX_TOOL_KINDS.get(item_type),
            )
        ]
        if tool_name
        else []
    )


class CodexThinkingFilter:
    """Suppress intermediate agent text that precedes tool calls.

    Buffers ``AssistantTextDelta`` events.  When a ``ToolUseEvent`` arrives the
    buffered text is discarded (it was the model "thinking aloud" before a tool
    call).  When any other non-thinking event arrives the buffer is flushed
    first so final response text is preserved.
    """

    def __init__(self) -> None:
        self._buffered: list[StreamEvent] = []

    def process(self, event: StreamEvent) -> list[StreamEvent]:
        """Process one event, returning zero or more events to emit."""
        if isinstance(event, AssistantTextDelta):
            self._buffered.append(event)
            return []

        if isinstance(event, ToolUseEvent):
            self._buffered.clear()
            return [event]

        if isinstance(event, ThinkingEvent):
            return [event]

        result = list(self._buffered)
        self._buffered.clear()
        result.append(event)
        return result

    def flush(self) -> list[StreamEvent]:
        """Flush remaining buffered events (call at stream end)."""
        events = list(self._buffered)
        self._buffered.clear()
        return events
