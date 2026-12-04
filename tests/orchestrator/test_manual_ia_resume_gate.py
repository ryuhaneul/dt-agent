"""Manual ``@ia.…`` resumes: shared FIFO gate, latest session id, storage boundary, session end."""

from __future__ import annotations

import asyncio
import errno
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ductor_bot.background import BackgroundResult
from ductor_bot.cli.types import AgentResponse
from ductor_bot.config import AgentConfig
from ductor_bot.i18n import t
from ductor_bot.messenger.telegram.sender import SendRichOpts
from ductor_bot.messenger.telegram.transport import TelegramTransport
from ductor_bot.multiagent.session_gate import GateCancelled, SessionGateRegistry
from ductor_bot.multiagent.stack import AgentStack
from ductor_bot.orchestrator import lifecycle
from ductor_bot.orchestrator.core import NamedSessionRequest, Orchestrator
from ductor_bot.orchestrator.flows import named_session_flow, named_session_streaming
from ductor_bot.orchestrator.injection import _get_or_create_interagent_session
from ductor_bot.orchestrator.observers import ObserverManager
from ductor_bot.orchestrator.providers import ProviderManager
from ductor_bot.session.key import SessionKey
from ductor_bot.session.named import (
    MAX_INTERAGENT_SESSIONS_PER_CHAT,
    NamedSession,
    interagent_session_name,
)
from ductor_bot.workspace.init import init_workspace
from ductor_bot.workspace.paths import DuctorPaths
from tests.orchestrator.conftest import setup_framework

CHAT = 12345


class Cli:
    """Synthetic CLI: records every call (prompt, resume id) and can block per prompt."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.running = 0
        self.max_running = 0
        self.gates: dict[str, asyncio.Event] = {}

    def gate(self, prompt: str) -> asyncio.Event:
        return self.gates.setdefault(prompt, asyncio.Event())

    async def execute(self, request: object) -> AgentResponse:
        prompt = request.prompt.split("\n")[0]  # type: ignore[attr-defined]
        self.calls.append((prompt, request.resume_session))  # type: ignore[attr-defined]
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if prompt in self.gates:
                await self.gates[prompt].wait()
        finally:
            self.running -= 1
        return AgentResponse(result=f"done {prompt}", session_id=f"sid-{prompt}")

    async def execute_streaming(self, request: object, **_callbacks: object) -> AgentResponse:
        return await self.execute(request)


@pytest.fixture
def orch(tmp_path: Path) -> Orchestrator:
    fw_root = tmp_path / "fw"
    setup_framework(fw_root)
    paths = DuctorPaths(
        ductor_home=tmp_path / "home", home_defaults=fw_root / "workspace", framework_root=fw_root
    )
    init_workspace(paths)
    config = AgentConfig()
    config.allowed_user_ids = [CHAT]
    o = Orchestrator(config, paths, agent_name="worker")
    cli = Cli()
    mock = MagicMock()
    mock._config = MagicMock()
    mock._config.agent_name = "worker"
    mock.execute = cli.execute
    mock.execute_streaming = cli.execute_streaming
    object.__setattr__(o, "_cli_service", mock)
    o.test_cli = cli  # type: ignore[attr-defined]
    o._observers.init_task_observers(
        cron_manager=MagicMock(),
        webhook_manager=MagicMock(),
        cli_service=mock,
        codex_cache=MagicMock(),
    )
    return o


@pytest.fixture
def mock_orchestrator_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "inject_runtime_environment", MagicMock())
    monkeypatch.setattr("ductor_bot.cli.auth.check_all_auth", dict)
    monkeypatch.setattr(ProviderManager, "init_gemini_state", MagicMock())
    monkeypatch.setattr(ObserverManager, "init_model_caches", AsyncMock(return_value=None))
    monkeypatch.setattr(ObserverManager, "init_task_observers", MagicMock())
    monkeypatch.setattr(ObserverManager, "start_all", AsyncMock())
    monkeypatch.setattr(lifecycle, "register_restart_hook", MagicMock())


@pytest.mark.usefixtures("mock_orchestrator_startup")
@pytest.mark.parametrize("registered", [True, False])
async def test_session_gates_are_connected_when_api_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    config = AgentConfig(ductor_home=str(tmp_path))
    config.api.enabled = True
    agent_name = "worker"
    session_name = "ia.main"
    gates = SessionGateRegistry(4) if registered else None
    if gates is not None:
        lifecycle.register_session_gates(tmp_path, gates)

    async def check_gates(orch: Orchestrator, _config: AgentConfig, _paths: DuctorPaths) -> None:
        assert orch._session_gates is gates
        is_protected = orch._named_sessions.is_protected
        if gates is None:
            assert is_protected is None
        else:
            assert is_protected is not None
            assert not is_protected(CHAT, session_name)
            reservation = gates.reserve(agent_name, CHAT, session_name)
            try:
                assert is_protected(CHAT, session_name)
            finally:
                reservation.release()

    start_api = AsyncMock(side_effect=check_gates)
    monkeypatch.setattr(lifecycle, "start_api_server", start_api)
    try:
        await lifecycle.create_orchestrator(config, agent_name=agent_name)
        start_api.assert_awaited_once()
    finally:
        if gates is not None:
            lifecycle.unregister_session_gates(gates)


async def test_stack_session_gates_survive_orchestrator_shutdown_until_unregistered(
    orch: Orchestrator, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = orch.paths.ductor_home
    other_bus_home = home / "other-bus"
    same_bus_home = home / "same-bus"
    config = AgentConfig(ductor_home=str(home))
    gates = SessionGateRegistry(4)
    other_gates = SessionGateRegistry(4)

    def create_bot(_config: AgentConfig, **_kwargs: str) -> MagicMock:
        assert lifecycle._session_gates_by_home[home] is gates
        return MagicMock()

    monkeypatch.setattr("ductor_bot.multiagent.stack.init_workspace", MagicMock())
    monkeypatch.setattr("ductor_bot.messenger.registry.create_bot", create_bot)
    monkeypatch.setattr(lifecycle, "_session_gates_by_home", {})
    monkeypatch.setattr(lifecycle, "cleanup_ductor_links", MagicMock())
    monkeypatch.setattr(orch._observers, "stop_all", AsyncMock())

    await AgentStack.create("worker", config, session_gates=gates)
    lifecycle.register_session_gates(same_bus_home, gates)
    lifecycle.register_session_gates(other_bus_home, other_gates)
    await orch.shutdown()
    assert lifecycle._session_gates_by_home[home] is gates

    lifecycle.unregister_session_gates(gates)
    assert home not in lifecycle._session_gates_by_home
    assert same_bus_home not in lifecycle._session_gates_by_home
    assert lifecycle._session_gates_by_home[other_bus_home] is other_gates


@pytest.mark.usefixtures("mock_orchestrator_startup")
async def test_recreated_orchestrator_connects_session_gates_before_api_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AgentConfig(ductor_home=str(tmp_path))
    config.api.enabled = True
    gates = SessionGateRegistry(4)
    monkeypatch.setattr(lifecycle, "_session_gates_by_home", {})
    lifecycle.register_session_gates(tmp_path, gates)

    async def check_gates(orch: Orchestrator, _config: AgentConfig, _paths: DuctorPaths) -> None:
        assert orch._session_gates is gates
        assert orch._named_sessions.is_protected is not None

    start_api = AsyncMock(side_effect=check_gates)
    monkeypatch.setattr(lifecycle, "start_api_server", start_api)
    monkeypatch.setattr(lifecycle, "cleanup_ductor_links", MagicMock())
    monkeypatch.setattr(ObserverManager, "stop_all", AsyncMock())

    first = await lifecycle.create_orchestrator(config, agent_name="worker")
    await first.shutdown()
    second = await lifecycle.create_orchestrator(config, agent_name="worker")
    await second.shutdown()
    assert start_api.await_count == 2


def _gates(orch: Orchestrator) -> SessionGateRegistry:
    gates = SessionGateRegistry(4)
    orch.set_session_gates(gates)
    return gates


def _session(orch: Orchestrator, lane: str = "x", sid: str = "sid-0") -> NamedSession:
    ns, _new, _notice = _get_or_create_interagent_session(
        orch, "main", source_chat_id=7, source_topic_id=1, lane=lane
    )
    ns.session_id = sid
    ns.status = "idle"
    return ns


KEY = SessionKey.telegram(CHAT)


async def _settle(times: int = 30) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


async def _until(predicate, timeout: float = 5.0) -> None:  # noqa: ASYNC109
    """Wait for a condition that needs real threads (workspace file reads) to complete."""
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _clean(gates: SessionGateRegistry) -> bool:
    return gates.stats("worker") == (0, 0, 0) and not gates._queues


# -- foreground and streaming: the same FIFO as inter-agent requests ------------------------


@pytest.mark.parametrize("streaming", [False, True])
async def test_manual_resume_waits_behind_a_running_inter_agent_request(
    orch: Orchestrator, streaming: bool
) -> None:
    gates = _gates(orch)
    ns = _session(orch)
    running = gates.reserve("worker", CHAT, ns.name)  # an inter-agent request is executing
    await running.admit()
    flow = named_session_streaming if streaming else named_session_flow
    task = asyncio.create_task(flow(orch, KEY, ns.name, "manual"))
    await _settle()
    assert orch.test_cli.calls == []  # waiting, and not rejected as "still running"
    assert not task.done()
    running.release()
    result = await asyncio.wait_for(task, 2)
    assert "done manual" in result.text
    assert orch.test_cli.calls == [("manual", "sid-0")]
    assert _clean(gates)


async def test_inter_agent_request_waits_behind_a_manual_resume(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = _session(orch)
    orch.test_cli.gate("manual")
    first = asyncio.create_task(named_session_flow(orch, KEY, ns.name, "manual"))
    await _until(lambda: orch.test_cli.calls)
    later = gates.reserve("worker", CHAT, ns.name)  # an inter-agent request arrives afterwards
    waiter = asyncio.create_task(later.admit())
    await _settle()
    assert not waiter.done()
    assert orch.test_cli.max_running == 1
    orch.test_cli.gate("manual").set()
    await first
    await asyncio.wait_for(waiter, 2)
    later.release()
    assert _clean(gates)


async def test_two_manual_resumes_run_one_after_the_other(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = _session(orch)
    orch.test_cli.gate("m1")
    t1 = asyncio.create_task(named_session_flow(orch, KEY, ns.name, "m1"))
    t2 = asyncio.create_task(named_session_flow(orch, KEY, ns.name, "m2"))
    await _until(lambda: [c[0] for c in orch.test_cli.calls] == ["m1"])
    orch.test_cli.gate("m1").set()
    await asyncio.gather(t1, t2)
    # the second one resumed with the session id the first one stored
    assert orch.test_cli.calls == [("m1", "sid-0"), ("m2", "sid-m1")]
    assert orch.test_cli.max_running == 1
    assert _clean(gates)


async def test_the_session_id_is_read_after_admission(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = _session(orch, sid="old")
    running = gates.reserve("worker", CHAT, ns.name)
    await running.admit()
    task = asyncio.create_task(named_session_flow(orch, KEY, ns.name, "manual"))
    await _settle()
    assert orch.test_cli.calls == []
    orch._named_sessions.update_after_response(CHAT, ns.name, "new")  # the request stored its id
    running.release()
    await asyncio.wait_for(task, 2)
    assert orch.test_cli.calls == [("manual", "new")]  # not the "old" id read before the wait


async def test_user_named_sessions_are_still_rejected_while_running(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = orch._named_sessions.create(CHAT, "claude", "opus", "prompt")  # a user session
    assert ns.status == "running"
    reply = await named_session_flow(orch, KEY, ns.name, "again")
    assert reply.text == t("session.still_running", name=ns.name)  # rejected, no CLI call
    assert orch.test_cli.calls == []
    ns.status = "idle"
    ok = await named_session_flow(orch, KEY, ns.name, "again")
    assert "done again" in ok.text
    assert gates.stats("worker") == (0, 0, 0)  # user sessions never touch the gates


async def test_without_gates_an_inter_agent_session_keeps_the_old_rejection(
    orch: Orchestrator,
) -> None:
    ns = _session(orch)
    ns.status = "running"
    reply = await named_session_flow(orch, KEY, ns.name, "manual")
    assert orch.test_cli.calls == []
    assert reply.text == t("session.still_running", name=ns.name)


@pytest.mark.parametrize("streaming", [False, True])
async def test_foreground_named_turns_recheck_running_after_auth(
    orch: Orchestrator, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    ns = orch._named_sessions.create(CHAT, "claude", "opus", "initial")
    orch._named_sessions.update_after_response(CHAT, ns.name, "initial-id")
    both_checking_auth = asyncio.Event()
    release_auth = asyncio.Event()
    auth_calls = 0

    async def check_auth(_orch: Orchestrator, _provider: str) -> None:
        nonlocal auth_calls
        auth_calls += 1
        if auth_calls == 2:
            both_checking_auth.set()
        await release_auth.wait()

    monkeypatch.setattr("ductor_bot.orchestrator.flows._user_auth_warning", check_auth)
    first_cli = orch.test_cli.gate("first")
    second_cli = orch.test_cli.gate("second")
    flow = named_session_streaming if streaming else named_session_flow
    first = asyncio.create_task(flow(orch, SessionKey.telegram(CHAT, 1), ns.name, "first"))
    second = asyncio.create_task(flow(orch, SessionKey.telegram(CHAT, 2), ns.name, "second"))
    try:
        await asyncio.wait_for(both_checking_auth.wait(), 5)
        release_auth.set()
        await _until(lambda: first.done() or second.done() or len(orch.test_cli.calls) == 2)
    finally:
        release_auth.set()
        first_cli.set()
        second_cli.set()
        replies = await asyncio.gather(first, second)

    assert len(orch.test_cli.calls) == 1
    assert sum(reply.text == t("session.still_running", name=ns.name) for reply in replies) == 1


async def test_gated_foreground_named_turn_accepts_running_status(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = _session(orch)
    orch._named_sessions.mark_running(CHAT, ns.name, "queued background follow-up")

    reply = await named_session_flow(orch, KEY, ns.name, "manual")

    assert "done manual" in reply.text
    assert orch.test_cli.calls == [("manual", "sid-0")]
    assert _clean(gates)


# -- background resumes -------------------------------------------------------------------


def _bg(orch: Orchestrator) -> tuple[object, list[BackgroundResult], list[dict]]:
    gates_view: list[dict] = []
    results: list[BackgroundResult] = []
    bg = orch._observers.background
    assert bg is not None

    async def handler(result: BackgroundResult) -> None:
        gates = orch._session_gates
        sessions = orch._named_sessions
        ns = sessions.get(result.chat_id, result.session_name)
        gates_view.append(
            {
                "pending": gates.pending("worker", result.chat_id, result.session_name)
                if gates
                else -1,
                "sid": ns.session_id if ns else None,
                "status": ns.status if ns else None,
            }
        )
        results.append(result)

    bg.set_result_handler(handler)
    return bg, results, gates_view


async def _drain(bg) -> None:
    tasks = [t.asyncio_task for t in bg._tasks.values() if t.asyncio_task]
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
    await _settle()


def _named_session_states(
    orch: Orchestrator, session: NamedSession
) -> tuple[tuple[str, str, int], tuple[str, str, int]]:
    [stored] = json.loads(orch.paths.named_sessions_path.read_text())["sessions"]
    return (
        (session.status, session.session_id, session.message_count),
        (stored["status"], stored["session_id"], stored["message_count"]),
    )


@pytest.mark.parametrize("delivery", ["handled", "missing", "raises"])
async def test_ungated_background_named_session_stores_before_delivery(
    orch: Orchestrator, delivery: str
) -> None:
    bg = orch._observers.background
    assert bg is not None
    assert orch._session_gates is None
    snapshots = []

    async def on_result(_result: BackgroundResult) -> None:
        snapshots.append(_named_session_states(orch, session))
        if delivery == "raises":
            msg = "delivery failed"
            raise RuntimeError(msg)

    if delivery != "missing":
        bg.set_result_handler(on_result)

    _, name = orch.submit_named_session(
        CHAT, "background", NamedSessionRequest(message_id=1, thread_id=5, transport="mx")
    )
    session = orch.named_sessions.get(CHAT, name)
    assert session is not None
    await _drain(bg)

    expected = ("idle", "sid-background", 1)
    assert snapshots == ([] if delivery == "missing" else [(expected, expected)])
    assert _named_session_states(orch, session) == (expected, expected)


async def test_background_named_session_stores_once_when_delivery_is_cancelled(
    orch: Orchestrator,
) -> None:
    session = orch.named_sessions.create(
        CHAT, "claude", "opus", "initial", key=SessionKey.for_transport("mx", CHAT, 5)
    )
    orch.named_sessions.update_after_response(CHAT, session.name, "initial-id")
    bg = orch._observers.background
    assert bg is not None
    delivery_started = asyncio.Event()
    hold_delivery = asyncio.Event()

    async def on_result(result: BackgroundResult) -> None:
        if result.status == "ok":
            delivery_started.set()
            await hold_delivery.wait()

    bg.set_result_handler(on_result)
    orch.submit_named_followup_bg(CHAT, session.name, "background", 1, None)
    expected = ("idle", "sid-background", 2)
    try:
        await asyncio.wait_for(delivery_started.wait(), 5)
        assert _named_session_states(orch, session) == (expected, expected)
    finally:
        await bg.cancel_all(CHAT)

    assert _named_session_states(orch, session) == (expected, expected)


async def test_background_named_session_delivers_success_when_storage_fails(
    orch: Orchestrator,
) -> None:
    session = orch.named_sessions.create(
        CHAT, "claude", "opus", "initial", key=SessionKey.for_transport("mx", CHAT, 5)
    )
    orch.named_sessions.update_after_response(CHAT, session.name, "initial-id")
    bg = orch._observers.background
    assert bg is not None
    handler = AsyncMock()
    bg.set_result_handler(handler)
    orch.submit_named_followup_bg(CHAT, session.name, "background", 1, None)

    with patch(
        "ductor_bot.session.named.atomic_json_save",
        side_effect=OSError(errno.ENOSPC, "No space left on device"),
    ) as save:
        await _drain(bg)

    save.assert_called_once()
    assert session.message_count == 2
    handler.assert_awaited_once()
    result = handler.await_args.args[0]
    assert result.status == "ok"
    assert result.result_text == "done background"


@pytest.mark.parametrize("outcome", ["aborted", "error:cli"])
async def test_ungated_background_named_session_stores_terminal_failure(
    orch: Orchestrator, outcome: str
) -> None:
    session = orch.named_sessions.create(
        CHAT, "claude", "opus", "initial", key=SessionKey.for_transport("sl", CHAT, 5)
    )
    orch.named_sessions.update_after_response(CHAT, session.name, "initial-id")
    bg = orch._observers.background
    assert bg is not None
    handler = AsyncMock()
    bg.set_result_handler(handler)
    if outcome == "aborted":
        orch.test_cli.gate("background")
    else:
        orch._cli_service.execute = AsyncMock(
            return_value=AgentResponse(result="CLI failed", is_error=True)
        )

    orch.submit_named_followup_bg(CHAT, session.name, "background", 1, None)
    if outcome == "aborted":
        try:
            await _until(lambda: orch.test_cli.running == 1)
        finally:
            await bg.cancel_all(CHAT)
    await _drain(bg)

    handler.assert_awaited_once()
    assert handler.await_args.args[0].status == outcome
    expected = ("idle", "initial-id", 2)
    assert _named_session_states(orch, session) == (expected, expected)


async def test_foreground_named_turn_yields_to_background_submitted_during_auth(
    orch: Orchestrator, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns = orch._named_sessions.create(CHAT, "claude", "opus", "initial")
    orch._named_sessions.update_after_response(CHAT, ns.name, "initial-id")
    checking_auth = asyncio.Event()
    release_auth = asyncio.Event()

    async def check_auth(_orch: Orchestrator, _provider: str) -> None:
        checking_auth.set()
        await release_auth.wait()

    monkeypatch.setattr("ductor_bot.orchestrator.flows._user_auth_warning", check_auth)
    bg, _results, _view = _bg(orch)
    finish_background = orch.test_cli.gate("background")
    foreground = asyncio.create_task(named_session_flow(orch, KEY, ns.name, "foreground"))
    try:
        await asyncio.wait_for(checking_auth.wait(), 5)
        orch.submit_named_followup_bg(CHAT, ns.name, "background", 1, None)
        await _until(lambda: orch.test_cli.calls == [("background", "initial-id")])
        release_auth.set()

        reply = await asyncio.wait_for(foreground, 5)
        assert reply.text == t("session.still_running", name=ns.name)
        assert orch.test_cli.calls == [("background", "initial-id")]
        assert ns.last_prompt == "background"
    finally:
        release_auth.set()
        finish_background.set()
        await asyncio.gather(foreground, return_exceptions=True)
        await _drain(bg)


async def test_background_resume_queues_and_stores_before_the_place_is_returned(
    orch: Orchestrator,
) -> None:
    gates = _gates(orch)
    ns = _session(orch, sid="old")
    bg, results, view = _bg(orch)
    running = gates.reserve("worker", CHAT, ns.name)
    await running.admit()
    ns.status = "running"
    orch.submit_named_followup_bg(CHAT, ns.name, "bgmsg", 1, None)  # not rejected as "processing"
    await _settle()
    assert orch.test_cli.calls == []
    orch._named_sessions.update_after_response(CHAT, ns.name, "new")
    running.release()
    await _drain(bg)
    assert orch.test_cli.calls == [("bgmsg", "new")]  # the latest id, read after the wait
    assert results[0].status == "ok"
    # At delivery time the response was stored and the place was already returned.
    assert view == [{"pending": 0, "sid": "sid-bgmsg", "status": "idle"}]
    assert _clean(gates)


async def test_background_resume_takes_the_latest_provider_with_the_latest_session_id(
    orch: Orchestrator,
) -> None:
    gates = _gates(orch)
    ns = _session(orch, sid="claude-sid")
    seen: list[tuple[str | None, str | None, str | None, str | None]] = []
    inner = orch._cli_service.execute

    async def spy(request):
        seen.append(
            (
                request.provider_override,
                request.model_override,
                request.effort_override,
                request.resume_session,
            )
        )
        return await inner(request)

    orch._cli_service.execute = spy
    bg, _results, _view = _bg(orch)
    running = gates.reserve("worker", CHAT, ns.name)
    await running.admit()
    ns.status = "running"
    orch.submit_named_followup_bg(CHAT, ns.name, "bgmsg", 1, None)
    await _until(lambda: gates.pending("worker", CHAT, ns.name) == 2)
    # While it waited, the same session was recreated for another provider.
    ns.provider, ns.model, ns.reasoning_effort, ns.session_id = (
        "codex",
        "gpt-5.2-codex",
        "high",
        "codex-sid",
    )
    running.release()
    await _drain(bg)

    assert seen == [("codex", "gpt-5.2-codex", "high", "codex-sid")]


async def test_background_resume_keeps_the_submitted_target_when_nothing_changed(
    orch: Orchestrator,
) -> None:
    gates = _gates(orch)
    ns = _session(orch, sid="claude-sid")
    seen: list[tuple[str | None, str | None]] = []
    inner = orch._cli_service.execute

    async def spy(request):
        seen.append((request.provider_override, request.model_override))
        return await inner(request)

    orch._cli_service.execute = spy
    bg, _results, _view = _bg(orch)
    running = gates.reserve("worker", CHAT, ns.name)
    await running.admit()
    ns.status = "running"
    orch.submit_named_followup_bg(CHAT, ns.name, "bgmsg", 1, None)
    await _until(lambda: gates.pending("worker", CHAT, ns.name) == 2)
    running.release()
    await _drain(bg)

    assert seen == [(ns.provider, ns.model)]


async def test_background_resumes_of_one_session_never_overlap(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = _session(orch)
    bg, results, _view = _bg(orch)
    orch.test_cli.gate("a")
    orch.submit_named_followup_bg(CHAT, ns.name, "a", 1, None)
    orch.submit_named_followup_bg(CHAT, ns.name, "b", 2, None)
    await _until(lambda: [c[0] for c in orch.test_cli.calls] == ["a"])
    await _settle()
    assert [c[0] for c in orch.test_cli.calls] == ["a"]  # "b" waits
    orch.test_cli.gate("a").set()
    await _drain(bg)
    assert orch.test_cli.calls == [("a", "sid-0"), ("b", "sid-a")]
    assert orch.test_cli.max_running == 1
    assert len(results) == 2
    assert _clean(gates)


async def test_background_user_session_is_still_rejected_while_running(orch: Orchestrator) -> None:
    _gates(orch)
    ns = orch._named_sessions.create(CHAT, "claude", "opus", "prompt")
    with pytest.raises(ValueError, match="still processing"):
        orch.submit_named_followup_bg(CHAT, ns.name, "again", 1, None)


async def test_cancelling_a_background_task_frees_its_place(orch: Orchestrator) -> None:
    gates = _gates(orch)
    ns = _session(orch)
    bg, _results, _view = _bg(orch)
    orch.test_cli.gate("a")
    orch.submit_named_followup_bg(CHAT, ns.name, "a", 1, None)
    orch.submit_named_followup_bg(CHAT, ns.name, "b", 2, None)
    await _until(lambda: len(orch.test_cli.calls) == 1)  # "a" runs, "b" waits behind it
    for task in list(bg._tasks.values()):
        task.asyncio_task.cancel()
    await _drain(bg)
    assert _clean(gates)


# -- storage boundary in the transports -------------------------------------------------


async def test_telegram_transport_leaves_storing_inter_agent_responses_to_the_observer() -> None:
    bot = MagicMock()
    named = bot._orch.named_sessions
    transport = TelegramTransport(bot)
    ia_env = SimpleNamespace(
        chat_id=5,
        session_name=interagent_session_name("main", 7, 1, "x"),
        session_id="s1",
        elapsed_seconds=1,
        status="ok",
        result_text="r",
        prompt_preview="p",
        topic_id=None,
        thread_id=None,
        reply_to_message_id=None,
        provider="claude",
        model="opus",
    )
    user_env = SimpleNamespace(**{**vars(ia_env), "session_name": "redowl", "session_id": "s2"})
    with (
        patch("ductor_bot.messenger.telegram.transport.send_rich", AsyncMock()),
        patch.object(TelegramTransport, "_format_named_session", return_value="text"),
        patch.object(TelegramTransport, "_opts", return_value=SendRichOpts(reply_markup=None)),
    ):
        await transport._deliver_background(ia_env)  # type: ignore[arg-type]
        named.update_after_response.assert_not_called()
        await transport._deliver_background(user_env)  # type: ignore[arg-type]
    named.update_after_response.assert_not_called()


# -- eviction protection and the end of a session ----------------------------------------


async def test_sessions_with_gate_places_are_not_evicted(orch: Orchestrator) -> None:
    gates = _gates(orch)
    protected = _session(orch, lane="keep")
    reservation = gates.reserve("worker", CHAT, protected.name)  # waiting or running
    protected.created_at = 0.0  # the oldest one: the first eviction candidate
    protected.status = "idle"
    for i in range(MAX_INTERAGENT_SESSIONS_PER_CHAT + 4):
        _session(orch, lane=f"l{i}")
    assert orch._named_sessions.get(CHAT, protected.name) is not None
    reservation.release()
    assert orch._named_sessions.is_protected is not None
    assert not orch._named_sessions.is_protected(CHAT, protected.name)


async def test_ending_a_session_cancels_waiting_requests_only_for_that_session(
    orch: Orchestrator,
) -> None:
    gates = _gates(orch)
    a, b = _session(orch, lane="a"), _session(orch, lane="b")
    running_a = gates.reserve("worker", CHAT, a.name)
    await running_a.admit()
    waiting_a = gates.reserve("worker", CHAT, a.name)
    wait_task = asyncio.create_task(waiting_a.admit())
    manual = asyncio.create_task(named_session_flow(orch, KEY, a.name, "manual-a"))
    other = asyncio.create_task(named_session_flow(orch, KEY, b.name, "manual-b"))
    await _until(lambda: gates.pending("worker", CHAT, a.name) == 3)  # running + both waiting
    assert await orch.end_named_session(CHAT, a.name) is True
    with pytest.raises(GateCancelled):
        await wait_task
    reply = await asyncio.wait_for(manual, 2)
    assert "done" not in reply.text  # the waiting manual resume gave up
    assert "done manual-b" in (await asyncio.wait_for(other, 2)).text  # the other lane ran
    assert [c[0] for c in orch.test_cli.calls] == ["manual-b"]
    running_a.release()
    assert _clean(gates)


async def test_a_late_response_does_not_revive_an_ended_session(orch: Orchestrator) -> None:
    _gates(orch)
    ns = _session(orch, sid="old")
    await orch.end_named_session(CHAT, ns.name)
    orch._named_sessions.update_after_response(CHAT, ns.name, "late", status="idle")
    assert ns.status == "ended"
    assert ns.session_id == "old"
    # a request that arrives after the end starts a fresh session (by design), not the old one
    fresh, is_new, _ = _get_or_create_interagent_session(
        orch, "main", source_chat_id=7, source_topic_id=1, lane="x"
    )
    assert is_new
    assert fresh.session_id == ""


@pytest.mark.parametrize("streaming", [False, True])
async def test_ending_named_session_during_auth_keeps_it_ended(
    orch: Orchestrator, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    sessions = orch._named_sessions
    ns = sessions.create(CHAT, "claude", "opus", "initial prompt")
    sessions.update_after_response(CHAT, ns.name, "sid-initial")
    checking_auth = asyncio.Event()
    auth_complete = asyncio.Event()

    async def check_auth(_orch: Orchestrator, _provider: str) -> None:
        checking_auth.set()
        await auth_complete.wait()

    monkeypatch.setattr("ductor_bot.orchestrator.flows._user_auth_warning", check_auth)
    flow = named_session_streaming if streaming else named_session_flow
    task = asyncio.create_task(flow(orch, KEY, ns.name, "follow-up"))
    try:
        await asyncio.wait_for(checking_auth.wait(), 5)
        assert await orch.end_named_session(CHAT, ns.name)
    finally:
        auth_complete.set()
        reply = await asyncio.wait_for(task, 5)

    assert "done follow-up" in reply.text
    assert ns.status == "ended"
    assert ns not in sessions.list_active(CHAT)
    stored = json.loads(orch.paths.named_sessions_path.read_text())["sessions"]
    assert ns.name not in {entry["name"] for entry in stored}


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("outcome", ["error", "interrupted"])
async def test_ending_named_session_during_cli_keeps_it_ended(
    orch: Orchestrator, monkeypatch: pytest.MonkeyPatch, streaming: bool, outcome: str
) -> None:
    sessions = orch._named_sessions
    ns = sessions.create(CHAT, "claude", "opus", "initial prompt")
    sessions.update_after_response(CHAT, ns.name, "sid-initial")
    cli_running = asyncio.Event()
    cli_complete = asyncio.Event()

    async def execute(_request: object, **_callbacks: object) -> AgentResponse:
        cli_running.set()
        await cli_complete.wait()
        return AgentResponse(result="CLI failed", is_error=outcome == "error")

    method = "execute_streaming" if streaming else "execute"
    monkeypatch.setattr(orch._cli_service, method, execute)
    flow = named_session_streaming if streaming else named_session_flow
    task = asyncio.create_task(flow(orch, KEY, ns.name, "follow-up"))
    try:
        await asyncio.wait_for(cli_running.wait(), 5)
        assert await orch.end_named_session(CHAT, ns.name)
        if outcome == "interrupted":
            orch._process_registry._interrupted.add(CHAT)
    finally:
        cli_complete.set()
        reply = await asyncio.wait_for(task, 5)

    if outcome == "interrupted":
        assert reply.text == ""
        assert not orch._process_registry.was_interrupted(CHAT)
    else:
        assert "CLI failed" in reply.text
    assert ns.status == "ended"
    assert ns not in sessions.list_active(CHAT)


async def test_ending_a_session_stops_both_process_labels(orch: Orchestrator) -> None:
    _gates(orch)
    ns = _session(orch)
    killed: list[str] = []

    async def kill(_chat: int, label: str) -> int:
        killed.append(label)
        return 0

    orch._process_registry.kill_by_label = kill  # type: ignore[method-assign]
    await orch.end_named_session(CHAT, ns.name)
    assert killed == [f"ns:{ns.name}", f"interagent:{ns.name}"]


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize(
    ("duration", "blocked", "prior", "expected"),
    [
        (0.005, False, None, ""),
        (0.0001, True, None, "[Waited: 0s]"),
        (1.5, False, 5, "[Waited: 5s]"),
    ],
)
async def test_named_admission_receipt_waited(
    orch: Orchestrator,
    monkeypatch: pytest.MonkeyPatch,
    background: bool,
    duration: float,
    blocked: bool,
    prior: float | None,
    expected: str,
) -> None:
    import time

    from ductor_bot.background import observer
    from ductor_bot.infra.input_context import received_at
    from ductor_bot.multiagent.session_gate import Reservation
    from ductor_bot.orchestrator import flows

    gates = _gates(orch)
    ns = _session(orch)
    holder = None
    if blocked:
        holder = gates.reserve("worker", CHAT, ns.name)
        await holder.admit()
    now = 10.0
    original = Reservation.admit

    async def admit(self):
        nonlocal now
        if holder is not None:
            asyncio.get_running_loop().call_soon(holder.release)
        await original(self)
        now += duration

    monkeypatch.setattr(Reservation, "admit", admit)
    module = observer if background else flows
    monkeypatch.setattr(module, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    contexts = []
    inner = orch._cli_service.execute

    async def execute(request):
        contexts.append(request.received_context)
        return await inner(request)

    monkeypatch.setattr(orch._cli_service, "execute", execute)
    try:
        with received_at(100, waited_seconds=prior):
            if background:
                bg, results, _ = _bg(orch)
                orch.submit_named_followup_bg(CHAT, ns.name, "message", 1, None)
                await _drain(bg)
                assert results[0].status == "ok"
            else:
                reply = await named_session_flow(orch, KEY, ns.name, "message")
                assert "done message" in reply.text
        assert len(contexts) == 1
        assert contexts[0] is not None
        if expected:
            assert contexts[0].endswith(expected)
        else:
            assert "[Waited" not in contexts[0]
    finally:
        if holder is not None:
            holder.release()
