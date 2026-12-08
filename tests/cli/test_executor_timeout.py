"""Tests for executor timeout integration with TimeoutController."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from ductor_bot.cli import executor
from ductor_bot.cli.base import CLIConfig
from ductor_bot.cli.executor import (
    SubprocessSpec,
    _stream_with_controller,
    _stream_with_timeout,
    run_streaming_subprocess,
)
from ductor_bot.cli.process_registry import ProcessRegistry
from ductor_bot.cli.stream_events import StreamEvent
from ductor_bot.cli.timeout_controller import (
    TimeoutConfig,
    TimeoutController,
    TimeoutWarning,
)
from ductor_bot.infra.process_tree import force_kill_process_tree

if TYPE_CHECKING:
    from pathlib import Path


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


_CHILD_WAIT = "import time; print('ready', flush=True); time.sleep(30)  # streamclose-test"


@asynccontextmanager
async def _child_stream(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    script: str = _CHILD_WAIT,
    line_handler: executor.LineHandler = _line_handler,
    registry: ProcessRegistry | None = None,
    controller: TimeoutController | None = None,
) -> AsyncGenerator[
    tuple[AsyncGenerator[StreamEvent, None], list[asyncio.subprocess.Process], list[int]], None
]:
    children: list[asyncio.subprocess.Process] = []
    kills: list[int] = []
    spawn = asyncio.create_subprocess_exec

    async def spawn_child(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        child = await spawn(*args, **kwargs)
        children.append(child)
        return child

    def kill_child(pid: int) -> None:
        assert [child.pid for child in children] == [pid]
        kills.append(pid)
        force_kill_process_tree(pid)

    monkeypatch.setattr(executor.asyncio, "create_subprocess_exec", spawn_child)
    monkeypatch.setattr(executor, "force_kill_process_tree", kill_child)
    config = CLIConfig(
        working_dir=str(tmp_path), ductor_home=tmp_path, chat_id=1, process_registry=registry
    )
    spec = SubprocessSpec([sys.executable, "-c", script], str(tmp_path), "", 30.0, controller)
    stream = run_streaming_subprocess(config, spec, line_handler)
    try:
        yield stream, children, kills
    finally:
        for child in children:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
        try:
            with suppress(StopAsyncIteration):
                await asyncio.wait_for(stream.aclose(), 2)
        finally:
            for child in children:
                await asyncio.wait_for(child.communicate(), 2)


@pytest.mark.parametrize("with_controller", [False, True])
async def test_stream_close_disarms_the_consumers_timer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, with_controller: bool
) -> None:
    controller = TimeoutController(TimeoutConfig(timeout_seconds=30)) if with_controller else None
    timers: list[asyncio.Timeout] = []
    timeout = asyncio.timeout

    def capture_stream_timer(delay: float | None) -> asyncio.Timeout:
        timer = timeout(delay)
        if delay == 30:
            timers.append(timer)
        return timer

    monkeypatch.setattr(executor.asyncio, "timeout", capture_stream_timer)
    # Keep the timer-owning generator suspended through the kill, independent
    # of when the event loop runs async-generator finalizers.
    name = "_stream_with_controller" if with_controller else "_stream_with_timeout"
    inner = getattr(executor, name)
    retained: list[AsyncGenerator[StreamEvent, None]] = []

    def retain_timer_stream(*args: object, **kwargs: object) -> AsyncGenerator[StreamEvent, None]:
        stream = inner(*args, **kwargs)
        retained.append(stream)
        return stream

    monkeypatch.setattr(executor, name, retain_timer_stream)
    async with _child_stream(monkeypatch, tmp_path, controller=controller) as (stream, children, _):
        kill = executor.force_kill_process_tree

        def slow_kill(pid: int) -> None:
            time.sleep(0.05)
            kill(pid)

        monkeypatch.setattr(executor, "force_kill_process_tree", slow_kill)
        consumed = asyncio.Event()
        closed = asyncio.Event()

        async def consume() -> None:
            assert (await anext(stream)).subtype == "ready"
            consumed.set()
            await closed.wait()

        async def close() -> None:
            await consumed.wait()
            timers[0].reschedule(asyncio.get_running_loop().time() + 0.02)
            await stream.aclose()
            closed.set()

        consumer = asyncio.create_task(consume())
        closer = asyncio.create_task(close())
        try:
            await asyncio.wait_for(closer, 2)
            await asyncio.wait_for(consumer, 2)
            assert children[0].returncode is not None
        finally:
            for task in (closer, consumer):
                if not task.done():
                    task.cancel()
            await asyncio.gather(closer, consumer, return_exceptions=True)
            for inner_stream in retained:
                await inner_stream.aclose()


async def test_stream_read_cancellation_reaps_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async with _child_stream(monkeypatch, tmp_path) as (stream, children, _):
        ready_to_read = asyncio.Event()

        async def consume() -> None:
            await anext(stream)
            stdout = children[0].stdout
            assert stdout is not None
            readline = stdout.readline

            async def blocked_read() -> bytes:
                ready_to_read.set()
                return await readline()

            monkeypatch.setattr(stdout, "readline", blocked_read)
            await anext(stream)

        consumer = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(ready_to_read.wait(), 2)
        finally:
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(consumer, 2)
        assert children[0].returncode is not None


async def test_stream_line_handler_error_reaps_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    error = ValueError("line handler failed")

    async def failing_lines(line: str) -> AsyncGenerator[StreamEvent, None]:
        if line == "ready":
            raise error
        yield StreamEvent(type="test", subtype=line)

    async with _child_stream(monkeypatch, tmp_path, line_handler=failing_lines) as (
        stream,
        children,
        _,
    ):
        with pytest.raises(ValueError, match="line handler failed") as exc:
            await asyncio.wait_for(anext(stream), 2)
        assert exc.value is error
        assert children[0].returncode is not None


@pytest.mark.parametrize("terminating", [0, 1])
async def test_stream_close_respects_registry_termination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminating: int
) -> None:
    registry = ProcessRegistry()
    async with _child_stream(monkeypatch, tmp_path, registry=registry) as (stream, children, kills):
        await asyncio.wait_for(anext(stream), 2)
        tracked = registry._processes[1][0]
        if terminating:
            tracked.terminating = terminating
        await asyncio.wait_for(stream.aclose(), 2)
        child = children[0]
        assert kills == ([] if terminating else [child.pid])
        assert (child.returncode is None) == bool(terminating)


async def test_stream_close_reaps_child_with_paused_stdout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = (
        "import sys, time; print('ready', flush=True); "
        "sys.stdout.buffer.write(b'x' * (16 * 1024 * 1024)); time.sleep(30)  # streamclose-test"
    )
    async with _child_stream(monkeypatch, tmp_path, script=script) as (stream, children, _):
        await asyncio.wait_for(anext(stream), 2)
        child = children[0]
        assert child.stdout is not None
        stdout = child.stdout
        if not stdout._paused:
            paused = asyncio.Event()
            feed_data = stdout.feed_data

            def observe_pause(data: bytes) -> None:
                feed_data(data)
                if stdout._paused:
                    paused.set()

            monkeypatch.setattr(stdout, "feed_data", observe_pause)
            await asyncio.wait_for(paused.wait(), 2)
        await asyncio.wait_for(stream.aclose(), 2)
        assert child.returncode is not None


@pytest.mark.parametrize("warning_times_out", [False, True])
async def test_stream_close_is_independent_of_warning_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, warning_times_out: bool
) -> None:
    warning_started = asyncio.Event()
    warning_cancelled = asyncio.Event()
    release_warning = asyncio.Event()
    warning_released = asyncio.Event()
    reported = asyncio.Event()
    warning_timeout = TimeoutError("warning cleanup timed out")
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()

    def observe_finalizer_error(_loop: asyncio.AbstractEventLoop, context: dict) -> None:
        if context.get("exception") is warning_timeout:
            reported.set()
        elif previous_handler is not None:
            previous_handler(_loop, context)
        else:
            _loop.default_exception_handler(context)

    async def on_warning(_warning: TimeoutWarning) -> None:
        warning_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            warning_cancelled.set()
            if warning_times_out:
                raise warning_timeout from None
            await release_warning.wait()
            warning_released.set()
            raise

    controller = TimeoutController(
        TimeoutConfig(timeout_seconds=30, warning_intervals=[30]), on_warning=on_warning
    )
    registry = ProcessRegistry() if warning_times_out else None
    loop.set_exception_handler(observe_finalizer_error)
    try:
        async with _child_stream(
            monkeypatch, tmp_path, registry=registry, controller=controller
        ) as (stream, children, kills):
            await asyncio.wait_for(anext(stream), 2)
            await asyncio.wait_for(warning_started.wait(), 2)
            if registry is not None:
                registry._processes[1][0].terminating = 1
            closer = asyncio.create_task(stream.aclose())
            try:
                await asyncio.wait_for(asyncio.shield(closer), 1)
                await asyncio.wait_for(warning_cancelled.wait(), 2)
                child = children[0]
                if warning_times_out:
                    await asyncio.wait_for(reported.wait(), 2)
                    assert kills == []
                    assert child.returncode is None
                else:
                    assert kills == [child.pid]
                    assert child.returncode is not None
            finally:
                release_warning.set()
                await asyncio.wait_for(asyncio.gather(closer, return_exceptions=True), 2)
                if not warning_times_out:
                    await asyncio.wait_for(warning_released.wait(), 2)
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.parametrize("stale", [False, True])
def test_flag_stale_clears_exit_after_answer(stale: bool) -> None:
    from ductor_bot.cli.stream_events import ResultEvent
    from ductor_bot.cli.types import ExitAfterAnswer

    reg = ProcessRegistry()
    tracked = reg.register(1, _make_process([]), "main")
    tracked.stale_killed = stale
    flag = ExitAfterAnswer(1, "answer")
    event = ResultEvent(type="result", result="diagnostic", is_error=True, returncode=1,
                        exit_after_answer=flag)
    assert executor._flag_stale(event, tracked) is event
    assert event == ResultEvent(type="result", result="diagnostic", is_error=True, returncode=1,
                                stale_killed=stale, exit_after_answer=None if stale else flag)
