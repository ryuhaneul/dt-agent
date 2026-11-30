"""A direct Named turn persists its end state for the next startup."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ductor_bot.cli.types import AgentResponse
from ductor_bot.i18n import t
from ductor_bot.infra.recovery import RecoveryPlanner
from ductor_bot.orchestrator import flows
from ductor_bot.orchestrator.lifecycle import begin_shutdown
from ductor_bot.session.key import SessionKey
from ductor_bot.session.named import NamedSession, NamedSessionRegistry

KEY = SessionKey.telegram(1, 2)
PROMPT = "Continue the work"
ERROR = "CLI failed"


class GatedCli:
    """Register a fake process and let the test decide when its result arrives."""

    def __init__(self, registry):
        self.registry = registry
        self.process = SimpleNamespace(pid=4242, returncode=None, stdin=None)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, request, **_callbacks):
        tracked = self.registry.register(
            request.chat_id, self.process, request.process_label, topic_id=request.topic_id
        )
        try:
            self.started.set()
            await self.release.wait()
            return AgentResponse(result=ERROR, is_error=True, session_id="unused-response-id")
        finally:
            self.registry.unregister(tracked)

    def signal(self, pid):
        assert pid == self.process.pid
        self.process.returncode = -15


@pytest.fixture
def session(orch):
    session = NamedSession(
        name="calm-fox",
        chat_id=KEY.chat_id,
        provider="claude",
        model="opus",
        session_id="previous-id",
        prompt_preview="Original prompt",
        status="idle",
        created_at=time.time(),
        message_count=3,
        last_prompt="Original prompt",
        topic_id=KEY.topic_id,
    )
    orch.named_sessions.add(session)
    return session


@pytest.fixture
def cli(orch, monkeypatch):
    cli = GatedCli(orch._process_registry)
    orch._cli_service.execute.side_effect = cli.execute
    orch._cli_service.execute_streaming.side_effect = cli.execute
    monkeypatch.setattr("ductor_bot.cli.process_registry.terminate_process_tree", cli.signal)
    monkeypatch.setattr("ductor_bot.cli.process_registry.interrupt_process", cli.signal)
    monkeypatch.setattr("ductor_bot.cli.process_registry._SIGTERM_GRACE_SECONDS", 0)
    return cli


@pytest.fixture(
    params=[flows.named_session_flow, flows.named_session_streaming],
    ids=["nonstreaming", "streaming"],
)
async def start_turn(request, orch, session, monkeypatch):
    monkeypatch.setattr(flows, "_user_auth_warning", AsyncMock(return_value=None))
    tasks = []

    async def start(entered=None, *, key=KEY, prompt=PROMPT):
        task = asyncio.create_task(request.param(orch, key, session.name, prompt))
        tasks.append(task)
        if entered is not None:
            await asyncio.wait_for(entered.wait(), 5)
        return task

    yield start
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _assert_end_state(
    orch,
    session,
    *,
    memory,
    saved,
    recoveries,
    prompt=PROMPT,
    message_count=3,
    session_id="previous-id",
):
    path = orch.paths.named_sessions_path
    entries = {entry["name"]: entry for entry in json.loads(path.read_text())["sessions"]}
    reloaded = NamedSessionRegistry(path)
    actions = RecoveryPlanner(
        inflight=orch.inflight_tracker,
        named_sessions=reloaded.pop_recovered_running(),
        max_age_seconds=3600,
    ).plan()
    assert (
        session.status,
        entries.get(session.name, {}).get("status"),
        sum(action.kind == "named_session" for action in actions),
    ) == (memory, saved, recoveries)
    assert (session.message_count, session.session_id) == (message_count, session_id)
    if saved is None:
        assert session.name not in entries
    else:
        entry = entries[session.name]
        assert (entry["message_count"], entry["session_id"]) == (message_count, session_id)
        assert entry["last_prompt"] == session.last_prompt == prompt


def _assert_idle(orch, session):
    _assert_end_state(orch, session, memory="idle", saved="idle", recoveries=0)


async def test_mark_running_save_failure_allows_retry(orch, session, cli, start_turn, monkeypatch):
    path = orch.paths.named_sessions_path
    saved = path.read_bytes()
    saved_prompt = session.last_prompt
    error = OSError("Could not save running state")
    fail_save = Mock(side_effect=[error, OSError("Could not save idle state")])

    with monkeypatch.context() as patch:
        patch.setattr("ductor_bot.session.named.atomic_json_save", fail_save)
        task = await start_turn(prompt=saved_prompt)
        with pytest.raises(OSError, match="Could not save running state") as caught:
            await task

    assert caught.value is error
    assert not cli.started.is_set()
    assert path.read_bytes() == saved
    _assert_end_state(orch, session, memory="idle", saved="idle", recoveries=0, prompt=saved_prompt)

    retry = await start_turn(cli.started)
    cli.release.set()
    assert ERROR in (await retry).text
    _assert_idle(orch, session)


async def test_error_response(orch, session, cli, start_turn):
    task = await start_turn(cli.started)
    cli.release.set()
    assert ERROR in (await task).text
    _assert_idle(orch, session)


async def test_chat_kill(orch, session, cli, start_turn):
    task = await start_turn(cli.started)
    assert await orch.abort_all() == 1
    cli.release.set()
    assert (await task).text == ""
    _assert_idle(orch, session)


async def test_chat_interrupt(orch, session, cli, start_turn):
    task = await start_turn(cli.started)
    assert orch.interrupt(KEY.chat_id) == 1
    cli.release.set()
    assert (await task).text == ""
    _assert_idle(orch, session)


async def test_cli_task_cancel(orch, session, cli, start_turn):
    task = await start_turn(cli.started)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_idle(orch, session)


@pytest.fixture
def preparation(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def prepare(*_args, **_kwargs):
        entered.set()
        await release.wait()
        msg = "Preparation failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(flows, "build_append_prompt", prepare)
    return entered, release


@pytest.mark.parametrize("ending", ["error", "cancel"])
async def test_preparation_failure(orch, session, cli, start_turn, *, preparation, ending):
    entered, release = preparation
    task = await start_turn(entered)
    if ending == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        release.set()
        with pytest.raises(RuntimeError, match="Preparation failed"):
            await task
    assert not cli.started.is_set()
    _assert_idle(orch, session)


@pytest.mark.parametrize(
    "shutdown_started", [False, True], ids=["before-shutdown", "during-shutdown"]
)
async def test_end_session(orch, session, cli, start_turn, shutdown_started):
    task = await start_turn(cli.started)
    if shutdown_started:
        begin_shutdown(orch)
    assert await orch.end_named_session(KEY.chat_id, session.name)
    cli.release.set()
    assert ERROR in (await task).text
    _assert_end_state(orch, session, memory="ended", saved=None, recoveries=0)


async def test_named_shutdown_alone_preserves_cancelled_turn(orch, session, cli, start_turn):
    from ductor_bot.orchestrator.lifecycle import begin_named_shutdown

    task = await start_turn(cli.started)
    begin_named_shutdown(orch)
    assert not orch.inflight_tracker.shutting_down

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_end_state(orch, session, memory="running", saved="running", recoveries=1)


async def test_shutdown_marks_named_turns_before_reading_inflight_scopes(
    orch, cli, start_turn, monkeypatch
):
    task = await start_turn(cli.started)
    marks = []
    active_scopes = orch.inflight_tracker.active_scopes

    def observe_scopes():
        marks.append(getattr(orch.named_sessions, "shutdown_began", False))
        return active_scopes()

    monkeypatch.setattr(orch.inflight_tracker, "active_scopes", observe_scopes)
    begin_shutdown(orch)
    cli.release.set()
    await task

    assert marks == [True]


async def test_shutdown_kill_survives_second_mark_and_later_save(orch, session, cli, start_turn):
    task = await start_turn(cli.started)
    begin_shutdown(orch)
    assert await orch._process_registry.kill_all_active() == 1
    begin_shutdown(orch)
    cli.release.set()
    assert (await task).text == ""
    _assert_end_state(orch, session, memory="running", saved="running", recoveries=1)

    orch.named_sessions.add(replace(session, name="blue-owl", status="idle"))
    _assert_end_state(orch, session, memory="running", saved="running", recoveries=1)


@pytest.mark.parametrize("start_after_mark", [False, True], ids=["before-mark", "after-mark"])
async def test_error_with_shutdown_mark(orch, session, cli, start_turn, start_after_mark):
    if start_after_mark:
        begin_shutdown(orch)
    task = await start_turn(cli.started)
    if not start_after_mark:
        begin_shutdown(orch)
    cli.release.set()
    assert ERROR in (await task).text
    _assert_end_state(orch, session, memory="running", saved="running", recoveries=1)


@pytest.mark.parametrize("stop", ["kill", "interrupt"])
async def test_chat_stop_then_shutdown(orch, session, cli, start_turn, stop):
    task = await start_turn(cli.started)
    if stop == "kill":
        assert await orch.abort_all() == 1
    else:
        assert orch.interrupt(KEY.chat_id) == 1
    begin_shutdown(orch)
    cli.release.set()
    assert (await task).text == ""
    _assert_idle(orch, session)


async def test_chat_kill_then_other_topic_input_then_shutdown(orch, session, cli, start_turn):
    other = replace(session, name="blue-owl", topic_id=3)
    orch.named_sessions.add(other)
    assert orch.named_sessions.end_session(KEY.chat_id, other.name)

    task = await start_turn(cli.started)
    assert await orch.abort_all() == 1
    assert orch._process_registry.was_aborted(KEY.chat_id)
    result = await orch.handle_message(SessionKey.telegram(KEY.chat_id, 3), f"@{other.name} Hello")
    assert result.text == t("session.ended", name=other.name)
    assert not orch._process_registry.was_aborted(KEY.chat_id)

    begin_shutdown(orch)
    cli.release.set()
    assert ERROR in (await task).text
    _assert_idle(orch, session)


async def test_other_process_stopped_during_preparation(
    orch, session, cli, start_turn, preparation
):
    entered, release = preparation
    task = await start_turn(entered)
    orch._process_registry.register(KEY.chat_id, cli.process, "other", topic_id=3)
    assert await orch.abort_all() == 1
    begin_shutdown(orch)
    release.set()
    with pytest.raises(RuntimeError, match="Preparation failed"):
        await task
    assert not cli.started.is_set()
    _assert_idle(orch, session)


async def test_cancel_requested_before_shutdown(orch, session, cli, start_turn):
    task = await start_turn(cli.started)
    task.cancel()
    begin_shutdown(orch)
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_idle(orch, session)


async def test_replaced_during_auth(orch, session, cli, start_turn, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def auth(*_args):
        entered.set()
        await release.wait()

    monkeypatch.setattr(flows, "_user_auth_warning", auth)
    task = await start_turn(entered)
    assert await orch.end_named_session(KEY.chat_id, session.name)
    replacement = replace(session, status="idle", last_prompt="Replacement prompt")
    orch.named_sessions.add(replacement)
    release.set()
    cli.release.set()

    result = await task
    _assert_end_state(
        orch, replacement, memory="idle", saved="idle", recoveries=0, prompt="Replacement prompt"
    )
    assert result.text == t("session.ended", name=session.name)
    assert not cli.started.is_set()
    assert session.status == "ended"
    assert replacement.prompt_preview == "Original prompt"


async def test_superseded_turn_preserves_newer_turn_recovery(orch, session, cli, start_turn):
    older = await start_turn(cli.started)
    orch.named_sessions.update_after_response(KEY.chat_id, session.name, "late-id")

    newer_cli = GatedCli(orch._process_registry)
    orch._cli_service.execute.side_effect = newer_cli.execute
    orch._cli_service.execute_streaming.side_effect = newer_cli.execute
    prompt = "Continue in the other topic"
    newer = await start_turn(
        newer_cli.started, key=SessionKey.telegram(KEY.chat_id, 3), prompt=prompt
    )

    cli.release.set()
    assert ERROR in (await older).text
    assert not newer.done()
    _assert_end_state(
        orch,
        session,
        memory="running",
        saved="running",
        recoveries=1,
        prompt=prompt,
        message_count=4,
        session_id="late-id",
    )

    begin_shutdown(orch)
    newer_cli.release.set()
    assert ERROR in (await newer).text
    _assert_end_state(
        orch,
        session,
        memory="running",
        saved="running",
        recoveries=1,
        prompt=prompt,
        message_count=4,
        session_id="late-id",
    )


@pytest.mark.parametrize("save_error", [OSError, ValueError], ids=["os-error", "value-error"])
@pytest.mark.parametrize("ending", ["response", "cancel"])
async def test_end_save_failure_preserves_original_outcome(
    orch, session, cli, start_turn, monkeypatch, *, caplog, ending, save_error
):
    task = await start_turn(cli.started)

    def fail_save(*_args):
        msg = "Could not save the Named session"
        raise save_error(msg)

    monkeypatch.setattr("ductor_bot.session.named.atomic_json_save", fail_save)
    if ending == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        cli.release.set()
        assert ERROR in (await task).text
    assert "Named session end state not saved" in caplog.text
    _assert_end_state(orch, session, memory="idle", saved="running", recoveries=1)
