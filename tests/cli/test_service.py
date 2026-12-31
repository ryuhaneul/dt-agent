"""Tests for CLIService gateway."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ductor_bot.cli import executor
from ductor_bot.cli.process_registry import ProcessRegistry
from ductor_bot.cli.service import CLIService, CLIServiceConfig
from ductor_bot.cli.stream_events import StreamEvent, ToolUseEvent
from ductor_bot.cli.timeout_controller import TimeoutConfig, TimeoutController
from ductor_bot.cli.types import AgentRequest, AgentResponse, CLIResponse
from ductor_bot.config import ModelRegistry
from ductor_bot.infra.process_tree import force_kill_process_tree, terminate_process_tree

if TYPE_CHECKING:
    from pathlib import Path

    from ductor_bot.cli.base import CLIConfig


def _make_service(**overrides: Any) -> CLIService:
    config = CLIServiceConfig(
        working_dir=overrides.pop("working_dir", "/tmp"),
        default_model=overrides.pop("default_model", "opus"),
        provider=overrides.pop("provider", "claude"),
        max_turns=overrides.pop("max_turns", None),
        max_budget_usd=overrides.pop("max_budget_usd", None),
        permission_mode=overrides.pop("permission_mode", "bypassPermissions"),
    )
    models = ModelRegistry()

    return CLIService(
        config=config,
        models=models,
        available_providers=frozenset({"claude"}),
        process_registry=ProcessRegistry(),
    )


async def test_execute_returns_agent_response() -> None:
    svc = _make_service()
    mock_response = CLIResponse(
        result="Hello!",
        session_id="sess-1",
    )
    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = AsyncMock()
        mock_cli.send.return_value = mock_response
        mock_create.return_value = mock_cli

        resp = await svc.execute(AgentRequest(prompt="hello", chat_id=1))

    assert resp.result == "Hello!"
    assert resp.session_id == "sess-1"
    assert resp.is_error is False


async def test_execute_error_response() -> None:
    svc = _make_service()
    mock_response = CLIResponse(result="Error occurred", is_error=True)
    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = AsyncMock()
        mock_cli.send.return_value = mock_response
        mock_create.return_value = mock_cli

        resp = await svc.execute(AgentRequest(prompt="fail", chat_id=1))

    assert resp.is_error is True
    assert resp.result == "Error occurred"


async def test_execute_streaming_success() -> None:
    svc = _make_service()

    from ductor_bot.cli.stream_events import AssistantTextDelta, ResultEvent, ThinkingEvent

    async def fake_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        yield ThinkingEvent(type="assistant", text="considering")
        yield AssistantTextDelta(type="assistant", text="Hello ")
        yield AssistantTextDelta(type="assistant", text="world!")
        yield ResultEvent(
            type="result",
            session_id="sess-1",
            result="Hello world!",
        )

    deltas: list[str] = []
    thinking: list[str] = []

    async def on_delta(text: str) -> None:
        deltas.append(text)

    async def on_thinking(text: str) -> None:
        thinking.append(text)

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = MagicMock()
        mock_cli.send_streaming = fake_stream
        mock_create.return_value = mock_cli

        resp = await svc.execute_streaming(
            AgentRequest(prompt="hello", chat_id=1),
            on_text_delta=on_delta,
            on_thinking_delta=on_thinking,
        )

    assert resp.result == "Hello world!"
    assert resp.session_id == "sess-1"
    assert thinking == ["considering"]
    assert deltas == ["Hello ", "world!"]


async def test_execute_streaming_fallback_on_error() -> None:
    svc = _make_service()

    mock_response = CLIResponse(result="Fallback result", session_id="sess-2")
    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = MagicMock()
        mock_cli.send_streaming = MagicMock(side_effect=RuntimeError("Stream broken"))
        mock_cli.send = AsyncMock(return_value=mock_response)
        mock_create.return_value = mock_cli

        resp = await svc.execute_streaming(AgentRequest(prompt="hello", chat_id=1))

    assert resp.stream_fallback is True
    assert resp.result == "Fallback result"


def test_update_default_model() -> None:
    svc = _make_service()
    svc.update_default_model("sonnet")
    assert svc._config.default_model == "sonnet"


def test_update_available_providers() -> None:
    svc = _make_service()
    svc.update_available_providers(frozenset({"claude", "codex"}))
    assert svc._available_providers == frozenset({"claude", "codex"})


async def test_stream_callbacks_dispatches_compact_boundary() -> None:
    """CompactBoundaryEvent fires on_compact_boundary and on_status(None), in order."""
    from ductor_bot.cli.service import _StreamCallbacks
    from ductor_bot.cli.stream_events import CompactBoundaryEvent

    order: list[str] = []

    async def on_boundary() -> None:
        order.append("boundary")

    async def on_status(status: str | None) -> None:
        order.append(f"status:{status}")

    cbs = _StreamCallbacks(
        on_text=None,
        on_thinking=None,
        on_tool=None,
        on_status=on_status,
        on_compact_boundary=on_boundary,
    )
    event = CompactBoundaryEvent(
        type="system", subtype="compact_boundary", trigger="auto", pre_tokens=12345
    )
    text, result = await cbs.dispatch(event)

    assert text == ""
    assert result is None
    assert order == ["boundary", "status:None"]


async def test_stream_callbacks_dispatches_thinking_text() -> None:
    from ductor_bot.cli.service import _StreamCallbacks
    from ductor_bot.cli.stream_events import ThinkingEvent

    seen: list[str] = []
    statuses: list[str | None] = []

    async def on_thinking(text: str) -> None:
        seen.append(text)

    async def on_status(status: str | None) -> None:
        statuses.append(status)

    cbs = _StreamCallbacks(
        on_text=None,
        on_thinking=on_thinking,
        on_tool=None,
        on_status=on_status,
    )
    text, result = await cbs.dispatch(ThinkingEvent(type="assistant", text="step 1"))

    assert text == ""
    assert result is None
    assert seen == ["step 1"]
    assert statuses == ["thinking"]


async def test_stream_callbacks_dispatch_tool_event() -> None:
    from ductor_bot.cli.service import _StreamCallbacks

    seen: list[ToolUseEvent] = []

    async def on_tool(event: ToolUseEvent) -> None:
        seen.append(event)

    cbs = _StreamCallbacks(
        on_text=None,
        on_thinking=None,
        on_tool=on_tool,
        on_status=None,
    )
    event = ToolUseEvent(
        type="assistant",
        tool_name="WebFetch",
        parameters={"url": "https://slack.dev/slack-thinking-steps-ai-agents/"},
    )
    text, result = await cbs.dispatch(event)

    assert text == ""
    assert result is None
    assert seen == [event]


def test_make_cli_uses_working_dir_resolver() -> None:
    svc = _make_service(working_dir="/default/workspace")
    svc.set_working_dir_resolver(lambda _req: "/projects/alpha")

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        svc._make_cli(AgentRequest(prompt="hi", chat_id=1, topic_id=5))

    cli_config = mock_create.call_args.args[0]
    assert cli_config.working_dir == "/projects/alpha"


def test_make_cli_resolver_none_keeps_default_working_dir() -> None:
    svc = _make_service(working_dir="/default/workspace")
    svc.set_working_dir_resolver(lambda _req: None)

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        svc._make_cli(AgentRequest(prompt="hi", chat_id=1, topic_id=5))

    cli_config = mock_create.call_args.args[0]
    assert cli_config.working_dir == "/default/workspace"


def test_make_cli_no_resolver_keeps_default_working_dir() -> None:
    svc = _make_service(working_dir="/default/workspace")

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        svc._make_cli(AgentRequest(prompt="hi", chat_id=1))

    cli_config = mock_create.call_args.args[0]
    assert cli_config.working_dir == "/default/workspace"


def test_make_cli_override_appends_absolute_memory_note() -> None:
    """With a cwd override the agent is told the absolute bot-memory path."""
    svc = _make_service(working_dir="/default/workspace")
    svc.set_working_dir_resolver(lambda _req: "/projects/alpha")

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        svc._make_cli(
            AgentRequest(prompt="hi", chat_id=1, topic_id=5, append_system_prompt="MEMORY DUMP")
        )

    cli_config = mock_create.call_args.args[0]
    assert cli_config.working_dir == "/projects/alpha"
    assert cli_config.append_system_prompt.startswith("MEMORY DUMP")
    assert "/default/workspace/memory_system/MAINMEMORY.md" in cli_config.append_system_prompt


def test_make_cli_memory_flush_in_project_root_keeps_workspace_memory_path() -> None:
    """Maintenance resumes in the project directory while bot memory stays in the workspace."""
    svc = _make_service(working_dir="/default/workspace")
    svc.set_working_dir_resolver(lambda _req: "/projects/alpha")

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        svc._make_cli(
            AgentRequest(prompt="flush", chat_id=1, topic_id=5, process_label="memory_flush")
        )

    cli_config = mock_create.call_args.args[0]
    assert "/default/workspace/memory_system/MAINMEMORY.md" in cli_config.append_system_prompt


def test_make_cli_no_override_leaves_append_prompt_untouched() -> None:
    svc = _make_service(working_dir="/default/workspace")
    svc.set_working_dir_resolver(lambda _req: None)

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        svc._make_cli(AgentRequest(prompt="hi", chat_id=1, append_system_prompt="MEMORY DUMP"))

    cli_config = mock_create.call_args.args[0]
    assert cli_config.append_system_prompt == "MEMORY DUMP"


async def test_interagent_turn_flag_reaches_cli_config() -> None:
    svc = _make_service()
    with patch("ductor_bot.cli.service.create_cli") as create:
        mock_cli = AsyncMock()
        mock_cli.send.return_value = CLIResponse(result="ok")
        create.return_value = mock_cli
        await svc.execute(AgentRequest(prompt="task", interagent_turn=True))
    assert create.call_args.args[0].interagent_turn is True


async def test_streaming_stale_kill_reaches_the_agent_response() -> None:
    from ductor_bot.cli.stream_events import ResultEvent

    svc = _make_service()

    async def events(**_kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        yield ResultEvent(type="result", is_error=True, returncode=143, stale_killed=True)

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = MagicMock()
        mock_cli.send_streaming = events
        mock_create.return_value = mock_cli

        resp = await svc.execute_streaming(AgentRequest(prompt="hello", chat_id=1))

    assert resp.stale_killed is True
    assert resp.returncode == 143


async def test_a_normal_response_is_not_marked_stale() -> None:
    svc = _make_service()
    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = AsyncMock()
        mock_cli.send.return_value = CLIResponse(result="ok")
        mock_create.return_value = mock_cli

        resp = await svc.execute(AgentRequest(prompt="hello", chat_id=1))

    assert resp.stale_killed is False


# -- a stale kill reaches the response whichever provider built it ---------------------------------


def _stale_registry_with_process(label: str) -> tuple[ProcessRegistry, Any]:
    reg = ProcessRegistry()
    proc = MagicMock()
    proc.pid = 77
    proc.returncode = None
    proc.wait = AsyncMock(return_value=None)
    tracked = reg.register(chat_id=1, process=proc, label=label)
    tracked.registered_at = 0.0  # as old as can be
    return reg, tracked


async def _kill_stale(reg: ProcessRegistry) -> None:
    with (
        patch("ductor_bot.cli.process_registry.asyncio.sleep", new_callable=AsyncMock),
        patch("ductor_bot.cli.process_registry.terminate_process_tree"),
        patch("ductor_bot.cli.process_registry.force_kill_process_tree"),
    ):
        await reg.kill_stale(60)


async def test_stale_kill_marks_a_response_the_provider_built_itself() -> None:
    svc = _make_service()
    reg, _tracked = _stale_registry_with_process("task:ab")
    svc._process_registry = reg

    async def send(**_kwargs: Any) -> CLIResponse:
        await _kill_stale(reg)  # the cleanup kills the run while the provider waits
        return CLIResponse(result="", is_error=True, returncode=143)  # no mark of its own

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_create.return_value = MagicMock(send=send)
        killed = await svc.execute(AgentRequest(prompt="x", chat_id=1, process_label="task:ab"))

    assert killed.stale_killed is True


async def test_stale_kill_marks_a_streamed_response_the_provider_built_itself() -> None:
    from ductor_bot.cli.stream_events import ResultEvent

    svc = _make_service()
    reg, _tracked = _stale_registry_with_process("task:ab")
    svc._process_registry = reg

    async def events(**_kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        await _kill_stale(reg)
        yield ResultEvent(type="result", is_error=True, returncode=143)  # no mark of its own

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_create.return_value = MagicMock(send_streaming=events)
        killed = await svc.execute_streaming(
            AgentRequest(prompt="x", chat_id=1, process_label="task:ab")
        )

    assert killed.stale_killed is True


async def test_the_next_run_of_the_same_label_starts_unmarked() -> None:
    svc = _make_service()
    reg, _tracked = _stale_registry_with_process("task:ab")
    svc._process_registry = reg
    await _kill_stale(reg)  # an earlier run was killed and nobody read the mark

    with patch("ductor_bot.cli.service.create_cli") as mock_create:
        mock_cli = AsyncMock()
        mock_cli.send.return_value = CLIResponse(result="fine")
        mock_create.return_value = mock_cli
        resp = await svc.execute(AgentRequest(prompt="x", chat_id=1, process_label="task:ab"))

    assert resp.stale_killed is False


def test_call_log_has_label_status_and_duration_but_no_figures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    svc = _make_service()
    with caplog.at_level("INFO", logger="ductor_bot.cli.service"):
        svc._log_call(AgentRequest(prompt="hi", chat_id=1), AgentResponse(result="r"), 1500.0)
    assert "CLI main [ok] duration_ms=1500" in caplog.text
    assert "cost" not in caplog.text
    assert "tokens" not in caplog.text


def test_make_cli_partial_messages_flag_is_explicit_and_defaults_off() -> None:
    svc = _make_service()
    with patch("ductor_bot.cli.service.create_cli") as create:
        svc._make_cli(AgentRequest(prompt="hello"))
        assert create.call_args.args[0].include_partial_messages is False
        svc._make_cli(AgentRequest(prompt="hello", include_partial_messages=True))
        assert create.call_args.args[0].include_partial_messages is True


@pytest.mark.parametrize(
    ("exit_mode", "close_error"),
    [
        ("callback_error", None),
        ("callback_cancelled", None),
        ("break", RuntimeError),
        ("break", asyncio.CancelledError),
    ],
)
async def test_service_closes_abandoned_stream_without_waiting(
    caplog: pytest.LogCaptureFixture, exit_mode: str, close_error: type[BaseException] | None
) -> None:
    from ductor_bot.cli.stream_events import AssistantTextDelta

    svc = _make_service()
    callback_started = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()

    async def on_text(_text: str) -> None:
        callback_started.set()
        if exit_mode == "callback_error":
            msg = "callback failed"
            raise ValueError(msg)
        await asyncio.Future()

    async def events() -> AsyncGenerator[StreamEvent, None]:
        try:
            yield AssistantTextDelta(type="assistant", text="first")
        finally:
            close_started.set()
            await release_close.wait()
            if close_error is not None:
                msg = "close failed"
                raise close_error(msg)

    stream = events()
    cli = MagicMock(
        send_streaming=MagicMock(return_value=stream),
        send=AsyncMock(return_value=CLIResponse(result="fallback")),
    )
    if exit_mode == "break":
        await svc._process_registry.kill_all(1)

    with patch("ductor_bot.cli.service.create_cli", return_value=cli):
        consumer = asyncio.create_task(
            svc.execute_streaming(AgentRequest(prompt="hello", chat_id=1), on_text_delta=on_text)
        )
        try:
            if exit_mode == "callback_cancelled":
                await asyncio.wait_for(callback_started.wait(), 2)
                consumer.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(consumer, 2)
            else:
                response = await asyncio.wait_for(consumer, 2)
                if exit_mode == "break":
                    assert response.result == ""
                    assert not response.stream_fallback
                else:
                    assert response.result == "fallback"
                    assert response.stream_fallback
            assert cli.send.await_count == int(exit_mode == "callback_error")

            await asyncio.wait_for(close_started.wait(), 1)
            (closer,) = svc._stream_close_tasks
            assert not closer.done()
            release_close.set()
            await asyncio.wait_for(asyncio.gather(closer, return_exceptions=True), 2)
            assert not svc._stream_close_tasks
            warnings = [
                record
                for record in caplog.records
                if record.name == "ductor_bot.cli.service"
                and record.getMessage() == "Failed to close CLI stream"
            ]
            assert len(warnings) == int(close_error is RuntimeError)
        finally:
            release_close.set()
            if not consumer.done():
                consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await asyncio.gather(*getattr(svc, "_stream_close_tasks", ()), return_exceptions=True)
            with suppress(RuntimeError, asyncio.CancelledError):
                await stream.aclose()


async def _fake_cli_events(line: str) -> AsyncGenerator[StreamEvent, None]:
    from ductor_bot.cli.stream_events import AssistantTextDelta, ResultEvent, SystemInitEvent

    if line == "init":
        yield SystemInitEvent(type="system", session_id="fake-session")
    elif line == "result":
        yield ResultEvent(type="result", session_id="fake-session", result="answer")
    else:
        yield AssistantTextDelta(type="assistant", text=line)


@asynccontextmanager
async def _fake_streaming_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    terminate_on_close: bool = False,
) -> AsyncGenerator[tuple[MagicMock, list[asyncio.subprocess.Process]], None]:
    script = tmp_path / "fake_cli.py"
    script.write_text(
        "import sys, time\n"
        "print('init')\n"
        "print('hello')\n"
        "if sys.argv[1] == 'finish':\n"
        "    print('result')\n"
        "else:\n"
        "    print('more text')\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    children: list[asyncio.subprocess.Process] = []
    streams: list[AsyncGenerator[StreamEvent, None]] = []
    spawn = asyncio.create_subprocess_exec

    async def spawn_child(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        assert list(args[:3]) == [sys.executable, "-u", str(script)]
        child = await spawn(*args, **kwargs)
        children.append(child)
        return child

    def kill_child(pid: int) -> None:
        assert any(child.pid == pid for child in children)
        force_kill_process_tree(pid)

    def terminate_child(pid: int) -> None:
        assert any(child.pid == pid for child in children)
        terminate_process_tree(pid)

    cli = MagicMock()

    def make_cli(config: CLIConfig) -> MagicMock:
        def send_streaming(
            *,
            prompt: str,
            resume_session: str | None,
            timeout_seconds: float | None,
            timeout_controller: TimeoutController | None,
            **_kwargs: Any,
        ) -> AsyncGenerator[StreamEvent, None]:
            spec = executor.SubprocessSpec(
                [sys.executable, "-u", str(script), "finish" if resume_session else "wait"],
                str(tmp_path),
                prompt,
                timeout_seconds,
                timeout_controller,
                terminate_on_close=terminate_on_close,
            )
            stream = executor.run_streaming_subprocess(config, spec, _fake_cli_events)
            streams.append(stream)
            return stream

        cli.send_streaming.side_effect = send_streaming
        return cli

    with monkeypatch.context() as patches:
        patches.setattr(executor.asyncio, "create_subprocess_exec", spawn_child)
        patches.setattr(executor, "force_kill_process_tree", kill_child)
        patches.setattr("ductor_bot.cli.process_registry.force_kill_process_tree", kill_child)
        patches.setattr("ductor_bot.cli.process_registry.terminate_process_tree", terminate_child)
        patches.setattr("ductor_bot.cli.service.create_cli", make_cli)
        try:
            yield cli, children
        finally:
            try:
                for stream in streams:
                    await stream.aclose()
            finally:
                for child in children:
                    if child.returncode is None:
                        with suppress(ProcessLookupError):
                            child.kill()
                    await asyncio.wait_for(child.communicate(), 2)


@pytest.mark.parametrize("terminate_on_close", [False, True])
@pytest.mark.parametrize("timer", ["plain", "controller", "extend"])
async def test_stream_timeout_during_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timer: str, terminate_on_close: bool
) -> None:
    svc = _make_service(working_dir=str(tmp_path))
    controller = (
        None
        if timer == "plain"
        else TimeoutController(
            TimeoutConfig(timeout_seconds=1, extend_on_activity=timer == "extend")
        )
    )
    request = AgentRequest(
        prompt="hello", chat_id=1, timeout_seconds=1, timeout_controller=controller
    )

    seen_text: list[str] = []

    async def on_text(text: str) -> None:
        seen_text.append(text)
        await asyncio.Future()

    async with _fake_streaming_cli(
        monkeypatch, tmp_path, terminate_on_close=terminate_on_close
    ) as (_, children):
        consumer = asyncio.create_task(svc.execute_streaming(request, on_text_delta=on_text))
        try:
            response = await asyncio.wait_for(consumer, 5)
            assert seen_text == ["hello"]
            assert response.result == ""
            assert response.is_error
            assert response.timed_out
            assert response.session_id == "fake-session"
            assert children[0].returncode is not None
            assert not svc._process_registry.has_active(1)
            assert consumer.cancelling() == 0
            if controller is not None:
                assert controller._extensions_used == 0
        finally:
            await asyncio.gather(*svc._stream_close_tasks, return_exceptions=True)


@pytest.mark.parametrize("cancel_mode", ["external", "overlap", "stop_chat", "stop_topic"])
async def test_stream_event_preserves_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cancel_mode: str
) -> None:
    svc = _make_service(working_dir=str(tmp_path))
    request = AgentRequest(prompt="hello", chat_id=1, topic_id=7, timeout_seconds=1)
    callback_started = asyncio.Event()
    timer_slot: list[asyncio.Timeout] = []
    with_timeout = executor._stream_with_timeout

    def capture_timer(*args: Any, **kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        nonlocal timer_slot
        timer_slot = kwargs["timer_slot"]
        return with_timeout(*args, **kwargs)

    monkeypatch.setattr(executor, "_stream_with_timeout", capture_timer)

    async def on_text(_text: str) -> None:
        callback_started.set()
        await asyncio.Future()

    async with _fake_streaming_cli(monkeypatch, tmp_path):
        consumer = asyncio.create_task(svc.execute_streaming(request, on_text_delta=on_text))
        stop_task = None
        try:
            await asyncio.wait_for(callback_started.wait(), 2)
            if cancel_mode == "external":
                consumer.cancel()
            elif cancel_mode == "overlap":
                deadline = timer_slot[0].when()
                assert deadline is not None
                asyncio.get_running_loop().call_at(deadline, consumer.cancel)
            elif cancel_mode == "stop_chat":
                stop_task = asyncio.create_task(svc._process_registry.kill_all(1))
            else:
                stop_task = asyncio.create_task(svc._process_registry.kill_by_chat_topic(1, 7))

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(consumer, 5)
        finally:
            if not consumer.done():
                consumer.cancel()
            await asyncio.gather(consumer, *svc._stream_close_tasks, return_exceptions=True)
            if stop_task is not None:
                await stop_task


@pytest.mark.parametrize("path", ["execute", "stream", "fallback"])
@pytest.mark.parametrize("clear", ["none", "timeout", "stale", "registry"])
async def test_exit_after_answer_service_paths(path: str, clear: str) -> None:
    from ductor_bot.cli.stream_events import ResultEvent
    from ductor_bot.cli.types import ExitAfterAnswer

    svc = _make_service()
    flag = ExitAfterAnswer(1, "answer")
    response = CLIResponse(
        result="diagnostic",
        returncode=1,
        is_error=True,
        timed_out=clear == "timeout",
        stale_killed=clear == "stale",
        exit_after_answer=flag,
    )

    async def fake_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        yield ResultEvent(type="result", result="earlier", exit_after_answer=ExitAfterAnswer(2, "earlier"))
        yield ResultEvent(
            type="result",
            result="__TIMEOUT__" if clear == "timeout" else "diagnostic",
            returncode=1,
            is_error=True,
            stale_killed=clear == "stale",
            exit_after_answer=flag,
        )

    mock_cli = MagicMock()
    mock_cli.send = AsyncMock(return_value=response)
    mock_cli.send_streaming = (
        MagicMock(side_effect=RuntimeError("Stream broken")) if path == "fallback" else fake_stream
    )
    with (
        patch("ductor_bot.cli.service.create_cli", return_value=mock_cli),
        patch.object(svc._process_registry, "pop_stale_killed", return_value=clear == "registry"),
    ):
        request = AgentRequest(prompt="hello", chat_id=1)
        result = (
            await svc.execute(request) if path == "execute" else await svc.execute_streaming(request)
        )
    assert result.exit_after_answer == (flag if clear == "none" else None)
    assert result.stream_fallback is (path == "fallback")
    assert result.timed_out is (clear == "timeout")


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("tool_count", [1, 2])
async def test_streaming_text_before_result_claude(partial, tool_count):
    from ductor_bot.cli.stream_events import AssistantTextDelta, ResultEvent

    svc = _make_service(provider="codex", default_model="gpt-5")
    before = "Before <file:A> [button:Old]"

    async def fake_stream(**_kwargs):
        for chunk in ("Before ", "<file:A> [button:Old]") if partial else (before,):
            yield AssistantTextDelta(type="assistant", text=chunk)
        for _ in range(tool_count):
            yield ToolUseEvent(type="assistant", tool_name="Read")
        for chunk in ("Fin", "al.") if partial else ("Final.",):
            yield AssistantTextDelta(type="assistant", text=chunk)
        yield ResultEvent(type="result", result="Final.", session_id="sess-1")

    with patch(
        "ductor_bot.cli.service.create_cli", return_value=MagicMock(send_streaming=fake_stream)
    ):
        response = await svc.execute_streaming(
            AgentRequest(
                prompt="hello",
                chat_id=1,
                provider_override="claude",
                include_partial_messages=partial,
            )
        )
    assert response.result == "Final."
    assert response.session_id == "sess-1"
    assert response.text_before_result == before


@pytest.mark.parametrize(
    "mode",
    [
        "no_tool",
        "mismatch",
        "error",
        "timeout",
        "fallback",
        "break",
        "stale",
        "registry",
        "exit",
        "codex",
        "nonstream",
        "empty_final",
    ],
)
async def test_streaming_text_before_result_excluded_paths(mode):
    from ductor_bot.cli.stream_events import AssistantTextDelta, ResultEvent
    from ductor_bot.cli.types import ExitAfterAnswer

    svc = _make_service()
    before = "Before <file:A> [button:Old]"
    flag = ExitAfterAnswer(7, "Final.") if mode == "exit" else None
    final = {
        "mismatch": "Different.",
        "timeout": "__TIMEOUT__",
        "empty_final": "",
    }.get(mode, "Final.")

    async def fake_stream(**_kwargs):
        yield AssistantTextDelta(type="assistant", text=before)
        if mode != "no_tool":
            yield ToolUseEvent(type="assistant", tool_name="Read")
        if mode != "empty_final":
            yield AssistantTextDelta(type="assistant", text="Final.")
        yield ResultEvent(
            type="result",
            result=final,
            is_error=mode in {"error", "timeout"},
            stale_killed=mode == "stale",
            exit_after_answer=flag,
            session_id="sess-1",
        )
        if mode == "fallback":
            raise RuntimeError("Stream broken")
        if mode == "break":
            await svc._process_registry.kill_all(1)
            yield AssistantTextDelta(type="assistant", text="Unconsumed")

    cli = MagicMock(
        send_streaming=fake_stream,
        send=AsyncMock(return_value=CLIResponse(result="Final.", session_id="sess-1")),
    )
    request = AgentRequest(
        prompt="hello",
        chat_id=1,
        model_override="gpt-5" if mode == "codex" else None,
    )
    with (
        patch("ductor_bot.cli.service.create_cli", return_value=cli),
        patch("ductor_bot.cli.service.codex_usage.schedule_codex_usage_refresh"),
        patch.object(svc._process_registry, "pop_stale_killed", return_value=mode == "registry"),
    ):
        if mode == "nonstream":
            response = await svc.execute(request)
        else:
            response = await svc.execute_streaming(request)
        await asyncio.gather(*svc._stream_close_tasks)
    assert response.result == {"timeout": "", "empty_final": before}.get(mode, final)
    assert response.session_id == "sess-1"
    assert response.stream_fallback is (mode == "fallback")
    assert response.is_error is (mode in {"error", "timeout"})
    assert response.timed_out is (mode == "timeout")
    assert response.stale_killed is (mode in {"stale", "registry"})
    assert response.exit_after_answer == flag
    assert getattr(response, "text_before_result", "") == ""


@pytest.mark.parametrize(
    ("fragments", "expected"),
    [
        pytest.param(("\n\n",), "", id="whitespace-only"),
        pytest.param(("[button:Old]",), "", id="button-only"),
        pytest.param(("A", "\n"), "A\n\nB", id="whitespace-between-tools"),
    ],
)
async def test_streaming_text_before_result_skips_invisible_fragments(fragments, expected):
    from ductor_bot.cli.stream_events import AssistantTextDelta, ResultEvent
    from ductor_bot.orchestrator.flows import _finish_normal

    svc = _make_service()

    async def fake_stream(**_kwargs):
        for fragment in fragments:
            yield AssistantTextDelta(type="assistant", text=fragment)
            yield ToolUseEvent(type="assistant", tool_name="Read")
        yield AssistantTextDelta(type="assistant", text="B")
        yield ResultEvent(type="result", result="B", session_id="sess-1")

    with patch(
        "ductor_bot.cli.service.create_cli", return_value=MagicMock(send_streaming=fake_stream)
    ):
        response = await svc.execute_streaming(AgentRequest(prompt="hello", chat_id=1))
    assert response.result == "B"
    result = _finish_normal(response)
    assert result.text == "B"
    assert result.full_text == expected


@pytest.mark.parametrize("path", ["execute", "stream", "fallback"])
async def test_model_fallback_service_paths(path: str) -> None:
    from ductor_bot.cli.stream_events import ResultEvent
    from ductor_bot.cli.types import ModelFallback

    svc = _make_service()
    fallback = ModelFallback("model-a", "model-b")

    async def fake_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        yield ResultEvent(type="result", result="answer", model_fallback=fallback)

    mock_cli = MagicMock()
    mock_cli.send = AsyncMock(return_value=CLIResponse(result="answer", model_fallback=fallback))
    mock_cli.send_streaming = (
        MagicMock(side_effect=RuntimeError("Stream broken")) if path == "fallback" else fake_stream
    )
    with patch("ductor_bot.cli.service.create_cli", return_value=mock_cli):
        request = AgentRequest(prompt="hello", chat_id=1)
        result = (
            await svc.execute(request) if path == "execute" else await svc.execute_streaming(request)
        )
    assert (result.result, result.model_fallback) == ("answer", fallback)
    assert result.stream_fallback is (path == "fallback")
