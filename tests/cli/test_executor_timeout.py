"""Tests for executor timeout integration with TimeoutController."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, suppress
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ductor_bot.cli import executor, gemini_provider
from ductor_bot.cli.base import CLIConfig
from ductor_bot.cli.claude_provider import ClaudeCodeCLI
from ductor_bot.cli.executor import (
    SubprocessSpec,
    _stream_with_controller,
    _stream_with_timeout,
    run_streaming_subprocess,
)
from ductor_bot.cli.process_registry import ProcessRegistry
from ductor_bot.cli.service import CLIService, CLIServiceConfig
from ductor_bot.cli.stream_events import AssistantTextDelta, ResultEvent, StreamEvent
from ductor_bot.cli.timeout_controller import (
    TimeoutConfig,
    TimeoutController,
    TimeoutWarning,
)
from ductor_bot.cli.types import AgentRequest
from ductor_bot.config import ModelRegistry
from ductor_bot.infra.process_tree import force_kill_process_tree


def _make_stdout(lines: list[bytes], delay: float = 0.0) -> AsyncMock:
    """Create a mock StreamReader that yields *lines* then EOF."""
    reader = AsyncMock()
    call_count = 0

    async def readline() -> bytes:
        nonlocal call_count
        if call_count >= len(lines):
            return b""
        if delay > 0:
            await asyncio.sleep(delay)
        result = lines[call_count]
        call_count += 1
        return result

    reader.readline = readline
    return reader


def _make_process(
    lines: list[bytes],
    delay: float = 0.0,
) -> MagicMock:
    """Create a mock process with stdout producing *lines*."""
    process = MagicMock()
    process.stdout = _make_stdout(lines, delay=delay)
    process.stderr = AsyncMock()
    process.stderr.read = AsyncMock(return_value=b"")
    process.pid = 12345
    process.returncode = 0
    return process


async def _line_handler(line: str) -> AsyncGenerator[StreamEvent, None]:
    yield StreamEvent(type="test", subtype=line)


class TestStreamWithTimeoutPlainFallback:
    """When no controller is set, plain asyncio.timeout is used."""

    async def test_reads_all_lines(self) -> None:
        process = _make_process([b"line1\n", b"line2\n"])
        spec = SubprocessSpec(
            exec_cmd=["echo"],
            use_cwd=None,
            prompt="",
            timeout_seconds=5.0,
        )

        events = [event async for event in _stream_with_timeout(process, spec, _line_handler)]

        assert len(events) == 2
        assert events[0].subtype == "line1"
        assert events[1].subtype == "line2"

    async def test_timeout_fires_without_controller(self) -> None:
        process = _make_process([b"line1\n"], delay=0.5)
        spec = SubprocessSpec(
            exec_cmd=["echo"],
            use_cwd=None,
            prompt="",
            timeout_seconds=0.1,
        )

        with pytest.raises(TimeoutError):
            async for _ in _stream_with_timeout(process, spec, _line_handler):
                pass


class TestStreamWithController:
    """Controller-managed streaming with activity extension."""

    async def test_reads_all_lines_with_controller(self) -> None:
        tc = TimeoutController(
            TimeoutConfig(
                timeout_seconds=5.0,
                warning_intervals=[],
                extend_on_activity=False,
                activity_extension=0,
                max_extensions=0,
            ),
        )
        process = _make_process([b"hello\n", b"world\n"])

        events = [event async for event in _stream_with_controller(process, tc, _line_handler)]

        assert len(events) == 2

    async def test_timeout_fires_with_controller(self) -> None:
        tc = TimeoutController(
            TimeoutConfig(
                timeout_seconds=0.1,
                warning_intervals=[],
                extend_on_activity=False,
                activity_extension=0,
                max_extensions=0,
            ),
        )
        process = _make_process([b"line\n"], delay=0.5)

        with pytest.raises(TimeoutError):
            async for _ in _stream_with_controller(process, tc, _line_handler):
                pass

    async def test_activity_extends_timeout(self) -> None:
        """Lines arriving before deadline should trigger extension."""
        tc = TimeoutController(
            TimeoutConfig(
                timeout_seconds=0.25,
                warning_intervals=[],
                extend_on_activity=True,
                activity_extension=0.5,
                max_extensions=3,
            ),
        )
        # Each line arrives at ~0.1s intervals. Initial timeout at 0.25s fires
        # after 2 lines, then extension (+0.5s) covers the remaining lines.
        process = _make_process(
            [b"a\n", b"b\n", b"c\n", b"d\n"],
            delay=0.1,
        )

        events = [event async for event in _stream_with_controller(process, tc, _line_handler)]

        assert len(events) == 4

    async def test_extension_limit_respected(self) -> None:
        """After max_extensions, timeout fires even with activity."""
        tc = TimeoutController(
            TimeoutConfig(
                timeout_seconds=0.15,
                warning_intervals=[],
                extend_on_activity=True,
                activity_extension=0.15,
                max_extensions=1,
            ),
        )
        # Many lines with delays -- should eventually timeout.
        process = _make_process(
            [b"a\n"] * 10,
            delay=0.1,
        )

        with pytest.raises(TimeoutError):
            async for _ in _stream_with_controller(process, tc, _line_handler):
                pass

    async def test_warning_callback_fires(self) -> None:
        warnings: list[TimeoutWarning] = []

        async def on_warning(w: TimeoutWarning) -> None:
            warnings.append(w)

        tc = TimeoutController(
            TimeoutConfig(
                timeout_seconds=0.5,
                warning_intervals=[0.3],
                extend_on_activity=False,
                activity_extension=0,
                max_extensions=0,
            ),
            on_warning=on_warning,
        )
        # Lines arrive fast, task completes before timeout.
        process = _make_process([b"a\n", b"b\n"], delay=0.15)

        events = [event async for event in _stream_with_controller(process, tc, _line_handler)]

        assert len(events) == 2
        assert len(warnings) >= 1


class TestOneshotWithController:
    """One-shot subprocess with controller timeout."""

    async def test_oneshot_uses_controller(self) -> None:
        """Verify run_oneshot_subprocess delegates to controller."""
        tc = TimeoutController(
            TimeoutConfig(
                timeout_seconds=0.1,
                warning_intervals=[],
                extend_on_activity=False,
                activity_extension=0,
                max_extensions=0,
            ),
        )

        async def slow_communicate(_input: bytes | None = None) -> tuple[bytes, bytes]:
            await asyncio.sleep(0.5)
            return b"out", b""

        with pytest.raises(TimeoutError):
            await tc.run_with_timeout(slow_communicate())


class TestBackwardCompat:
    """Backward compatibility: timeout_controller=None uses old path."""

    async def test_spec_defaults_to_no_controller(self) -> None:
        spec = SubprocessSpec(
            exec_cmd=["echo"],
            use_cwd=None,
            prompt="test",
        )
        assert spec.timeout_controller is None
        assert spec.timeout_seconds is None


def test_effective_limit_includes_the_controllers_extensions() -> None:
    from ductor_bot.cli.executor import SubprocessSpec, _effective_limit

    controller = TimeoutController(
        TimeoutConfig(timeout_seconds=600.0, activity_extension=120.0, max_extensions=3)
    )
    no_extension = TimeoutController(
        TimeoutConfig(timeout_seconds=600.0, extend_on_activity=False, max_extensions=3)
    )

    plain = SubprocessSpec(exec_cmd=["x"], use_cwd=None, prompt="", timeout_seconds=3600.0)
    managed = SubprocessSpec(
        exec_cmd=["x"], use_cwd=None, prompt="", timeout_seconds=1.0, timeout_controller=controller
    )
    fixed = SubprocessSpec(exec_cmd=["x"], use_cwd=None, prompt="", timeout_controller=no_extension)
    assert _effective_limit(plain) == 3600.0
    assert _effective_limit(managed) == 600.0 + 3 * 120.0
    assert _effective_limit(fixed) == 600.0


@pytest.fixture
async def expire_during_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], Awaitable[None]]:
    loop = asyncio.get_running_loop()
    real_time = loop.time
    now = real_time()
    watchdog = now + 5
    # Keep phases deterministic, with a real-time escape for stalled tests.
    monkeypatch.setattr(loop, "time", lambda: now + max(0.0, real_time() - watchdog))

    async def expire() -> None:
        nonlocal now
        resumed = asyncio.Event()
        loop.call_later(1, resumed.set)
        now += 2
        await resumed.wait()

    return expire


@pytest.fixture
async def stream_children(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[list[asyncio.subprocess.Process], None]:
    children: list[asyncio.subprocess.Process] = []
    create_subprocess = asyncio.create_subprocess_exec

    async def track_child(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await create_subprocess(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track_child)
    monkeypatch.setattr(executor, "force_kill_process_tree", force_kill_process_tree)
    try:
        yield children
    finally:
        await _reap_stream_children(children)


async def _reap_stream_children(children: list[asyncio.subprocess.Process]) -> None:
    for child in children:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
        # A paused stdout pipe needs draining before asyncio can reap the child.
        if child.stdout is not None:
            await child.stdout.read()
        await child.wait()


@pytest.mark.parametrize("managed", [False, True], ids=["plain", "controller"])
@pytest.mark.parametrize("terminate_on_close", [False, True], ids=["no-group", "group"])
async def test_stream_timeout_during_event_handling(
    tmp_path: Path,
    stream_children: list[asyncio.subprocess.Process],
    expire_during_callback: Callable[[], Awaitable[None]],
    managed: bool,
    terminate_on_close: bool,
) -> None:
    registry = ProcessRegistry()
    config = CLIConfig(ductor_home=tmp_path, chat_id=1, process_registry=registry)
    controller = (
        TimeoutController(TimeoutConfig(timeout_seconds=1, extend_on_activity=False))
        if managed
        else None
    )
    spec = SubprocessSpec(
        exec_cmd=[
            sys.executable,
            "-c",
            "import threading; print('first', flush=True); threading.Event().wait()",
        ],
        use_cwd=None,
        prompt="",
        timeout_seconds=None if managed else 1,
        timeout_controller=controller,
        terminate_on_close=terminate_on_close,
    )

    async with (
        asyncio.timeout(5),
        aclosing(run_streaming_subprocess(config, spec, _line_handler)) as stream,
    ):
        first = await anext(stream)
        assert first.subtype == "first"
        assert registry.has_active(1)
        await expire_during_callback()
        events = [event async for event in stream]

    (result,) = events
    assert isinstance(result, ResultEvent)
    assert result.is_error
    assert result.result == (
        "__TIMEOUT__0" if managed and not terminate_on_close else "__TIMEOUT__1"
    )
    (process,) = stream_children
    assert process.returncode is not None
    assert 1 not in registry._processes


async def test_stream_extends_timeout_during_event_handling(
    expire_during_callback: Callable[[], Awaitable[None]],
) -> None:
    controller = TimeoutController(
        TimeoutConfig(timeout_seconds=1, activity_extension=10, max_extensions=1)
    )
    process = _make_process([b"first\n", b"second\n", b"third\n"])
    process.returncode = None

    with patch.object(controller, "try_extend", wraps=controller.try_extend) as try_extend:
        async with (
            asyncio.timeout(5),
            aclosing(_stream_with_controller(process, controller, _line_handler)) as stream,
        ):
            first = await anext(stream)
            await expire_during_callback()
            remaining = [event.subtype async for event in stream]

    assert first.subtype == "first"
    assert remaining == ["second", "third"]
    try_extend.assert_called_once_with()
    assert controller._extensions_used == 1


async def test_cli_service_timeout_during_text_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream_children: list[asyncio.subprocess.Process],
    expire_during_callback: Callable[[], Awaitable[None]],
) -> None:
    fake_cli = tmp_path / "fake-claude"
    text_line = json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}}
    )
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        f"import threading; print({text_line!r}, flush=True); threading.Event().wait()\n"
    )
    fake_cli.chmod(0o700)
    monkeypatch.setattr(ClaudeCodeCLI, "_find_cli", staticmethod(lambda: str(fake_cli)))
    registry = ProcessRegistry()
    service = CLIService(
        config=CLIServiceConfig(
            working_dir=str(tmp_path),
            ductor_home=str(tmp_path),
            provider="claude",
            default_model="opus",
            max_turns=None,
            max_budget_usd=None,
            permission_mode="bypassPermissions",
        ),
        models=ModelRegistry(),
        available_providers=frozenset({"claude"}),
        process_registry=registry,
    )
    seen: list[str] = []

    async def on_text_delta(text: str) -> None:
        assert registry.has_active(1)
        await expire_during_callback()
        seen.append(text)

    async with asyncio.timeout(5):
        response = await service.execute_streaming(
            AgentRequest(prompt="test", chat_id=1, timeout_seconds=1),
            on_text_delta=on_text_delta,
        )

    assert seen == ["first"]
    assert response.timed_out
    assert response.is_error
    assert not registry.has_active(1)
    (process,) = stream_children
    assert process.returncode is not None


@pytest.mark.parametrize("managed", [False, True], ids=["plain", "controller"])
async def test_gemini_timeout_during_event_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expire_during_callback: Callable[[], Awaitable[None]],
    managed: bool,
) -> None:
    line = json.dumps(
        {
            "type": "message",
            "role": "model",
            "content": [
                {"type": "text", "text": "first"},
                {"type": "text", "text": "second"},
            ],
        },
    )
    process = _make_process([line.encode() + b"\n"])
    read_line = process.stdout.readline

    async def wait_for_more_output() -> bytes:
        if process.stdout.readline.await_count > 1:
            await asyncio.Event().wait()
        return await read_line()

    process.stdout.readline = AsyncMock(side_effect=wait_for_more_output)
    process.stdin = None
    process.wait = AsyncMock()
    registry = ProcessRegistry()
    monkeypatch.setattr(gemini_provider, "find_gemini_cli", lambda: "fake-gemini")
    monkeypatch.setattr(gemini_provider, "find_gemini_cli_js", lambda: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    cli = gemini_provider.GeminiCLI(
        CLIConfig(provider="gemini", ductor_home=tmp_path, chat_id=1, process_registry=registry)
    )
    controller = (
        TimeoutController(TimeoutConfig(timeout_seconds=1, extend_on_activity=False))
        if managed
        else None
    )

    async with (
        asyncio.timeout(5),
        aclosing(
            cli.send_streaming("test", timeout_seconds=1, timeout_controller=controller)
        ) as stream,
    ):
        first = await anext(stream)
        assert isinstance(first, AssistantTextDelta)
        assert first.text == "first"
        await expire_during_callback()
        events = [event async for event in stream]

    second, result = events
    assert isinstance(second, AssistantTextDelta)
    assert second.text == "second"
    assert isinstance(result, ResultEvent)
    assert result.result == "Timeout"
    assert result.is_error
    process.wait.assert_awaited_once()
    assert 1 not in registry._processes


@pytest.mark.parametrize(
    ("provider", "managed", "terminate_on_close", "endless"),
    [
        pytest.param("executor", False, False, False, id="t5-executor-plain"),
        pytest.param("executor", True, False, False, id="t5-executor-controller"),
        pytest.param("gemini", False, False, False, id="t5-gemini-plain"),
        pytest.param("gemini", True, False, False, id="t5-gemini-controller"),
        pytest.param("executor", False, False, True, id="t8-executor-plain"),
        pytest.param("executor", False, True, True, id="t8-executor-plain-group"),
        pytest.param("executor", True, False, True, id="t8-executor-controller"),
        pytest.param("gemini", False, False, True, id="t8-gemini-plain"),
        pytest.param("gemini", True, False, True, id="t8-gemini-controller"),
    ],
)
async def test_stream_timeout_with_buffered_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream_children: list[asyncio.subprocess.Process],
    expire_during_callback: Callable[[], Awaitable[None]],
    *,
    provider: str,
    managed: bool,
    terminate_on_close: bool,
    endless: bool,
) -> None:
    registry = ProcessRegistry()
    config = CLIConfig(
        ductor_home=tmp_path, working_dir=tmp_path, chat_id=1, process_registry=registry
    )
    max_extensions = 2 if endless and managed else 0
    controller = (
        TimeoutController(
            TimeoutConfig(
                timeout_seconds=1,
                extend_on_activity=endless,
                activity_extension=1,
                max_extensions=max_extensions,
            )
        )
        if managed
        else None
    )
    gate = tmp_path / "release-stdout"
    os.mkfifo(gate)
    exec_cmd = [
        sys.executable,
        "-c",
        (
            "import sys, threading\n"
            "gate, provider, endless = sys.argv[1:4]\n"
            "stdout = sys.stdout.buffer\n"
            """if provider == 'gemini':\n"""
            """    prefix = b'{"type":"message","role":"model","content":"'\n"""
            """    suffix = b'"}\\n'\n"""
            "else:\n"
            "    prefix, suffix = b'', b'\\n'\n"
            "stdout.write(prefix + b'first' + suffix)\n"
            "stdout.flush()\n"
            "with open(gate, 'rb', buffering=0) as pipe: pipe.read(1)\n"
            "line = prefix + b'x' * (65536 - len(prefix) - len(suffix)) + suffix\n"
            "for _ in range(128): stdout.write(line)\n"
            "stdout.write(prefix + b'last' + suffix)\n"
            "stdout.flush()\n"
            "if endless == 'True':\n"
            "    while True: stdout.write(line)\n"
            "else: threading.Event().wait()\n"
        ),
        str(gate),
        provider,
        str(endless),
        "stream-timeout-test-producer",
    ]
    if provider == "gemini":
        monkeypatch.setattr(gemini_provider, "find_gemini_cli", lambda: "fake-gemini")
        monkeypatch.setattr(gemini_provider, "find_gemini_cli_js", lambda: None)
        monkeypatch.setattr(
            gemini_provider.GeminiCLI, "_resolve_exec", lambda *_: (exec_cmd, str(tmp_path), None)
        )
        monkeypatch.setattr(gemini_provider, "force_kill_process_tree", force_kill_process_tree)
        cli = gemini_provider.GeminiCLI(config)
        stream = cli.send_streaming("test", timeout_seconds=1, timeout_controller=controller)
        expected_result = "Timeout"
    else:
        spec = SubprocessSpec(
            exec_cmd=exec_cmd,
            use_cwd=None,
            prompt="",
            timeout_seconds=1,
            timeout_controller=controller,
            terminate_on_close=terminate_on_close,
        )
        stream = run_streaming_subprocess(config, spec, _line_handler)
        expected_result = "__TIMEOUT__1"

    gate_fd = os.open(gate, os.O_RDWR)
    try:
        async with asyncio.timeout(9 if endless else 3):
            first = await anext(stream)
            if isinstance(first, AssistantTextDelta):
                assert first.text == "first"
            else:
                assert first.subtype == "first"
            (process,) = stream_children
            stdout = process.stdout
            assert stdout is not None
            transport = stdout._transport
            paused = asyncio.Event()
            pause_reading = transport.pause_reading

            def observe_pause() -> None:
                pause_reading()
                paused.set()

            monkeypatch.setattr(transport, "pause_reading", observe_pause)
            os.write(gate_fd, b"x")
            await paused.wait()
            assert stdout._paused
            assert stdout._buffer.count(b"\n") >= 128
            await expire_during_callback()

            lines = 0
            results: list[ResultEvent] = []
            async for event in stream:
                if isinstance(event, ResultEvent):
                    results.append(event)
                else:
                    lines += 1
                    if endless:
                        await expire_during_callback()

        assert lines == max_extensions
        if controller is not None:
            assert controller._extensions_used == max_extensions
        (result,) = results
        assert result.result == expected_result
        assert result.is_error
        assert process.returncode is not None
        assert 1 not in registry._processes
    finally:
        os.close(gate_fd)
        # On failure, drain the pipe before closing a generator suspended at yield.
        await _reap_stream_children(stream_children)
        await stream.aclose()


@pytest.mark.parametrize("managed", [False, True], ids=["plain", "controller"])
async def test_stream_reaches_eof_after_callback_deadline_without_killing(
    tmp_path: Path,
    stream_children: list[asyncio.subprocess.Process],
    expire_during_callback: Callable[[], Awaitable[None]],
    managed: bool,
) -> None:
    registry = ProcessRegistry()
    config = CLIConfig(ductor_home=tmp_path, chat_id=1, process_registry=registry)
    controller = (
        TimeoutController(TimeoutConfig(timeout_seconds=1, extend_on_activity=False))
        if managed
        else None
    )
    spec = SubprocessSpec(
        exec_cmd=[sys.executable, "-c", "print('first\\nsecond', flush=True)"],
        use_cwd=None,
        prompt="",
        timeout_seconds=1,
        timeout_controller=controller,
    )

    with patch.object(executor, "force_kill_process_tree") as kill:
        async with (
            asyncio.timeout(5),
            aclosing(run_streaming_subprocess(config, spec, _line_handler)) as stream,
        ):
            assert (await anext(stream)).subtype == "first"
            (process,) = stream_children
            assert await process.wait() == 0
            await expire_during_callback()
            events = [event async for event in stream]

    kill.assert_not_called()
    assert [event.subtype for event in events] == ["second"]
    assert 1 not in registry._processes


@pytest.mark.parametrize("mode", ["plain", "controller", "extend"])
async def test_gemini_stream_abort_takes_precedence_over_callback_deadline(
    caplog: pytest.LogCaptureFixture,
    expire_during_callback: Callable[[], Awaitable[None]],
    mode: str,
) -> None:
    process = _make_process([b'{"type":"message","role":"model","content":"first"}\n'])
    process.returncode = None
    state = gemini_provider._GeminiStreamState(last_session_id=None)
    aborted = asyncio.Event()
    controller = TimeoutController(
        TimeoutConfig(timeout_seconds=1, extend_on_activity=mode == "extend")
    )
    stream = (
        gemini_provider._stream_events_plain(
            process, state, timeout_seconds=1, is_aborted=aborted.is_set
        )
        if mode == "plain"
        else gemini_provider._stream_events_with_controller(
            process, state, timeout_controller=controller, is_aborted=aborted.is_set
        )
    )

    with (
        patch.object(controller, "try_extend", wraps=controller.try_extend) as try_extend,
        caplog.at_level(logging.INFO, logger=gemini_provider.__name__),
    ):
        async with aclosing(stream):
            first = await anext(stream)
            assert isinstance(first, AssistantTextDelta)
            assert first.text == "first"
            aborted.set()
            await expire_during_callback()
            events = [event async for event in stream]

    try_extend.assert_not_called()
    assert events == []
    assert "Gemini streaming aborted by user" in caplog.messages
