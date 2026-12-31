"""Stream event models and NDJSON parser for --output-format stream-json."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from pydantic import BaseModel

from ductor_bot.cli.types import ExitAfterAnswer, ModelFallback

logger = logging.getLogger(__name__)


ToolKind = Literal["shell", "file", "search", "web"]

_CLAUDE_TOOL_KINDS: dict[str, ToolKind] = {
    "Bash": "shell",
    "Read": "file",
    "Write": "file",
    "Edit": "file",
    "NotebookEdit": "file",
    "Grep": "search",
    "Glob": "search",
    "WebFetch": "web",
    "WebSearch": "web",
}


def _as_dict(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


class StreamEvent(BaseModel):
    """Base event from the Claude CLI stream-json output."""

    type: str
    subtype: str | None = None


class AssistantTextDelta(StreamEvent):
    """Text from an assistant turn."""

    text: str = ""


class SystemInitEvent(StreamEvent):
    """First event of a stream -- contains session_id and tool list."""

    session_id: str | None = None


class ResultEvent(StreamEvent):
    """Final event with the result and session_id."""

    session_id: str | None = None
    result: str = ""
    is_error: bool = False
    returncode: int | None = None
    duration_ms: float | None = None
    duration_api_ms: float | None = None
    num_turns: int | None = None
    stale_killed: bool = False  # the stale cleanup killed the process
    exit_after_answer: ExitAfterAnswer | None = None
    model_fallback: ModelFallback | None = None


class ModelFallbackEvent(StreamEvent):
    """The CLI retries the turn on another model after a refusal."""

    model_fallback: ModelFallback


class ToolUseEvent(StreamEvent):
    """Tool invocation detected during streaming."""

    tool_name: str = ""
    tool_id: str | None = None
    parameters: dict[str, Any] | None = None
    kind: ToolKind | None = None


class ThinkingEvent(StreamEvent):
    """Extended thinking/reasoning block."""

    text: str = ""


class SystemStatusEvent(StreamEvent):
    """System status update (e.g. ``compacting``)."""

    status: str | None = None


class CompactBoundaryEvent(StreamEvent):
    """Marks a context compaction boundary."""

    trigger: str = ""
    pre_tokens: int = 0


def parse_stream_line(line: str, *, include_partial_messages: bool = False) -> list[StreamEvent]:
    """Parse a single NDJSON line into normalized stream events."""
    stripped = line.strip()
    if not stripped:
        return []

    try:
        data: dict[str, Any] = json.loads(stripped)
    except json.JSONDecodeError:
        logger.debug("Unparseable stream line: %.200s", stripped)
        return []

    event_type = data.get("type", "")

    if event_type == "result":
        logger.debug("Stream event parsed type=%s", event_type)
        return [
            ResultEvent(
                type=event_type,
                subtype=data.get("subtype"),
                session_id=data.get("session_id"),
                result=data.get("result", ""),
                is_error=data.get("is_error", False),
                duration_ms=data.get("duration_ms"),
                duration_api_ms=data.get("duration_api_ms"),
                returncode=data.get("returncode"),
                num_turns=data.get("num_turns"),
            ),
        ]

    if event_type == "assistant" or (event_type == "stream_event" and include_partial_messages):
        return (
            _parse_partial_content(data)
            if include_partial_messages
            else _parse_assistant_content(data)
        )

    if event_type == "system":
        logger.debug("Stream event parsed type=%s subtype=%s", event_type, data.get("subtype"))
        return _parse_system_event(data)

    return []


def parse_model_fallback(data: dict[str, Any]) -> ModelFallback | None:
    """Read a ``model_refusal_fallback`` system event; ``None`` for anything else."""
    if data.get("type") != "system" or data.get("subtype") != "model_refusal_fallback":
        return None
    original = data.get("original_model")
    fallback = data.get("fallback_model")
    if isinstance(original, str) and original and isinstance(fallback, str) and fallback:
        return ModelFallback(original, fallback)
    return None


def _parse_system_event(data: dict[str, Any]) -> list[StreamEvent]:
    """Route system events by subtype."""
    subtype = data.get("subtype", "")

    if subtype == "init":
        return [
            SystemInitEvent(
                type="system",
                subtype="init",
                session_id=data.get("session_id"),
            ),
        ]

    if subtype == "status":
        return [
            SystemStatusEvent(
                type="system",
                subtype="status",
                status=data.get("status"),
            ),
        ]

    if subtype == "compact_boundary":
        meta = data.get("compact_metadata", {})
        return [
            CompactBoundaryEvent(
                type="system",
                subtype="compact_boundary",
                trigger=meta.get("trigger", ""),
                pre_tokens=meta.get("pre_tokens", 0),
            ),
        ]

    if model_fallback := parse_model_fallback(data):
        return [ModelFallbackEvent(type="system", subtype=subtype, model_fallback=model_fallback)]

    return []


def _parse_assistant_content(data: dict[str, Any]) -> list[StreamEvent]:
    """Extract all content blocks from an assistant message."""
    message = data.get("message", {})
    content = message.get("content", [])
    events: list[StreamEvent] = []

    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type", "")

        if block_type == "text":
            text = block.get("text", "")
            if text:
                events.append(AssistantTextDelta(type="assistant", text=text))

        elif block_type == "tool_use":
            name = block.get("name", "")
            if name:
                events.append(
                    ToolUseEvent(
                        type="assistant",
                        tool_name=name,
                        tool_id=block.get("id"),
                        parameters=_as_dict(block.get("input") or block.get("parameters")),
                        kind=_CLAUDE_TOOL_KINDS.get(name) if isinstance(name, str) else None,
                    )
                )

        elif block_type == "thinking":
            events.append(
                ThinkingEvent(type="assistant", text=block.get("text", "")),
            )

    return events


def _parse_partial_content(data: dict[str, Any]) -> list[StreamEvent]:
    """Use partial text while retaining completed tool and thinking events."""
    if data.get("type") == "assistant":
        return [
            event
            for event in _parse_assistant_content(data)
            if not isinstance(event, AssistantTextDelta)
        ]
    event = data.get("event", {})
    delta = event.get("delta", {})
    if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
        return [AssistantTextDelta(type="assistant", text=delta.get("text", ""))]
    return []
