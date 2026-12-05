"""Admission through the bus: parallel lanes, FIFO, limits, cancellation and the time contract."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest  # noqa: TC002 -- annotations only
from aiohttp.test_utils import TestClient, TestServer

import ductor_bot.multiagent.bus as bus_module
from ductor_bot.cli.types import AgentResponse
from ductor_bot.config import AgentConfig
from ductor_bot.multiagent.bus import AsyncSendOptions, InterAgentBus
from ductor_bot.multiagent.delegation import DelegationContext
from ductor_bot.multiagent.internal_api import InternalAgentAPI
from ductor_bot.multiagent.session_gate import Reservation
from ductor_bot.orchestrator import injection
from ductor_bot.orchestrator.core import Orchestrator
from ductor_bot.session.named import interagent_session_name
from ductor_bot.workspace.paths import DuctorPaths


class Recorder:
    """Synthetic CLI: records start/end per request and blocks until released."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.running = 0
        self.max_running = 0
        self.per_session: dict[str, int] = {}
        self.max_per_session: dict[str, int] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.delay = 0.0
        self.calls = 0

    def gate(self, text: str) -> asyncio.Event:
        return self.gates.setdefault(text, asyncio.Event())

    async def execute(self, request: object) -> AgentResponse:
        text = request.prompt.split("[INTER-AGENT MESSAGE", 1)[1].split("\n")[2]  # type: ignore[attr-defined]
        session = request.session_name  # type: ignore[attr-defined]
        self.calls += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.per_session[session] = self.per_session.get(session, 0) + 1
        self.max_per_session[session] = max(
            self.max_per_session.get(session, 0), self.per_session[session]
        )
        self.events.append(f"start:{text}")
        try:
            if text in self.gates:
                await self.gates[text].wait()
            elif self.delay:
                await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
            self.per_session[session] -= 1
            self.events.append(f"end:{text}")
        return AgentResponse(result=f"done {text}", session_id=f"sid-{text}")


def _make(tmp_path: Path, *, max_parallel: int = 4, queue_wait: float = 3600.0):
    bus = InterAgentBus(max_parallel_sessions=max_parallel, max_queue_wait_seconds=queue_wait)
    rec = Recorder()
    orchs = {}
    for name in ("main", "worker"):
        home = tmp_path / name
        home.mkdir()
        config = AgentConfig(
            allowed_user_ids=[12345],
            model="sonnet",
            interagent={
                "max_parallel_sessions": max_parallel,
                "max_queue_wait_seconds": queue_wait,
            },
        )
        orch = Orchestrator(config, DuctorPaths(home), agent_name=name)
        orch._cli_service.execute = rec.execute
        stack = MagicMock()
        stack.bot.orchestrator = orch
        stack.config = config
        stack.bot.notification_service.notify = AsyncMock()
        stack.bot.notification_service.notify_all = AsyncMock()
        bus.register(name, stack)
        orchs[name] = orch
    results: list = []

    async def handler(result):
        results.append(result)
        from ductor_bot.bus.envelope import DeliveryOutcome

        return DeliveryOutcome(ok=True, injected=True, delivered=True)

    bus.set_async_result_handler("main", handler)
    return bus, rec, orchs, results


def _send(bus: InterAgentBus, text: str, lane: str = "", chat: int = 0, topic: int | None = None):
    return bus.send_async(
        "main",
        "worker",
        f"\n{text}\n",
        opts=AsyncSendOptions(lane=lane, chat_id=chat, topic_id=topic, silent=True),
    )


async def _settle(times: int = 20) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


async def _until(predicate, timeout: float = 5.0, *, strict: bool = True) -> None:  # noqa: ASYNC109
    """Poll until *predicate* holds (a real condition, not a number of event-loop yields)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            assert not strict, "timed out waiting for the condition"
            return
        await asyncio.sleep(0.01)


def _clean(bus: InterAgentBus) -> bool:
    return bus._gates.stats("worker") == (0, 0, 0) and not bus._gates._queues


async def _all_done(bus: InterAgentBus) -> None:
    tasks = [t.asyncio_task for t in bus._async_tasks.values() if t.asyncio_task]
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
    await _until(lambda: _clean(bus), timeout=2, strict=False)


# -- parallel lanes, FIFO and limits (blocking conditions) ---------------------------------


async def test_two_lanes_run_in_parallel(tmp_path: Path) -> None:
    bus, rec, _, results = _make(tmp_path)
    for text in ("a", "b"):
        rec.gate(text)
    _send(bus, "a", lane="one")
    _send(bus, "b", lane="two")
    await _until(lambda: len(rec.events) >= 2)
    assert sorted(rec.events) == ["start:a", "start:b"]  # both started before either finished
    rec.gate("a").set()
    rec.gate("b").set()
    await _all_done(bus)
    assert sorted(r.result_text for r in results) == ["done a", "done b"]
    assert _clean(bus)


async def test_same_lane_runs_in_acceptance_order_without_overlap(tmp_path: Path) -> None:
    bus, rec, _, results = _make(tmp_path)
    for text in ("1", "2", "3"):
        rec.gate(text)
    ids = [_send(bus, text, lane="x") for text in ("1", "2", "3")]  # one tick, three requests
    await _until(lambda: rec.events == ["start:1"])
    await _settle()  # nothing else starts
    assert rec.events == ["start:1"]
    assert [bus.admission_info(i) for i in ids] == [(False, 0), (True, 1), (True, 2)]
    for text in ("1", "2", "3"):
        rec.gate(text).set()
        await _until(lambda text=text: f"end:{text}" in rec.events)
    await _all_done(bus)
    assert rec.events == ["start:1", "end:1", "start:2", "end:2", "start:3", "end:3"]
    assert max(rec.max_per_session.values()) == 1
    assert [r.result_text for r in results] == ["done 1", "done 2", "done 3"]
    assert _clean(bus)


async def test_unlaned_overlapping_requests_of_one_sender_are_serialized(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path)
    for text in ("1", "2"):
        rec.gate(text)
    _send(bus, "1", chat=77, topic=3)
    _send(bus, "2", chat=77, topic=3)
    await _until(lambda: rec.events == ["start:1"])
    await _settle()  # nothing else starts
    assert rec.events == ["start:1"]
    rec.gate("1").set()
    rec.gate("2").set()
    await _all_done(bus)
    assert max(rec.max_per_session.values()) == 1


async def test_other_topics_still_run_in_parallel(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path)
    for text in ("1", "2"):
        rec.gate(text)
    _send(bus, "1", chat=77, topic=3)
    _send(bus, "2", chat=77, topic=4)
    await _until(lambda: len(rec.events) >= 2)  # both CLIs started (not a fixed number of yields)
    assert sorted(rec.events) == ["start:1", "start:2"]
    rec.gate("1").set()
    rec.gate("2").set()
    await _all_done(bus)


async def test_slow_receipt_notice_does_not_reorder_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, rec, _, results = _make(tmp_path)
    original = bus._notify_recipient

    async def notify(task):
        await asyncio.sleep(0.12 if task.message.strip() == "1" else 0)
        await original(task)

    monkeypatch.setattr(bus, "_notify_recipient", notify)
    _send(bus, "1", lane="x")  # accepted first, its preparation finishes last
    _send(bus, "2", lane="x")
    await _all_done(bus)
    assert [r.result_text for r in results] == ["done 1", "done 2"]
    assert rec.events == ["start:1", "end:1", "start:2", "end:2"]


async def test_never_more_sessions_than_the_limit_run(tmp_path: Path) -> None:
    bus, rec, _, results = _make(tmp_path, max_parallel=2)
    rec.delay = 0.03
    for i in range(6):
        _send(bus, str(i), lane=f"l{i}")
    await _all_done(bus)
    assert rec.max_running == 2  # parallel, and never above the limit
    assert len(results) == 6
    assert _clean(bus)


async def test_acceptance_does_not_wait_for_a_free_slot(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path, max_parallel=1)
    rec.gate("busy")
    _send(bus, "busy", lane="a")
    await _until(lambda: "start:busy" in rec.events)
    api = InternalAgentAPI(bus, port=0)
    client = TestClient(TestServer(api._app))
    await client.start_server()
    try:
        started = time.monotonic()
        resp = await asyncio.wait_for(
            client.post(
                "/interagent/send_async",
                json={
                    "from": "main",
                    "to": "worker",
                    "message": "\nlate\n",
                    "lane": "b",
                    "silent": True,
                },
            ),
            2,
        )
        body = await resp.json()
        assert time.monotonic() - started < 1
        assert body["success"] is True
        assert (body["queued"], body["ahead"]) == (True, 1)  # waits for a slot, answered at once
        rec.gate("busy").set()
        await _all_done(bus)
    finally:
        await client.close()


async def test_an_unqueued_acceptance_reports_not_queued(tmp_path: Path) -> None:
    bus, _rec, _, _ = _make(tmp_path)
    task_id = _send(bus, "x", lane="solo")
    assert bus.admission_info(task_id) == (False, 0)
    assert bus.admission_info("unknown") == (False, 0)
    await _all_done(bus)


async def test_waiting_requests_hold_no_slot(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path, max_parallel=2)
    for text in ("1", "2", "3"):
        rec.gate(text)
    _send(bus, "1", lane="x")
    _send(bus, "2", lane="x")  # waits for the session turn
    _send(bus, "3", lane="y")
    await _until(lambda: len(rec.events) >= 2)
    await _settle()  # the third does not start
    assert sorted(rec.events) == ["start:1", "start:3"]
    assert bus._gates.stats("worker")[0] == 2  # exactly the two running ones
    for text in ("1", "2", "3"):
        rec.gate(text).set()
    await _all_done(bus)


# -- cancellation at every stage -------------------------------------------------------------


async def test_cancel_while_waiting_for_the_session_turn(tmp_path: Path) -> None:
    bus, rec, _, _results = _make(tmp_path)
    for text in ("1", "2", "3"):
        rec.gate(text)
    ids = [_send(bus, text, lane="x") for text in ("1", "2", "3")]
    await _until(lambda: rec.events == ["start:1"])
    bus._async_tasks[ids[1]].asyncio_task.cancel()
    await _until(
        lambda: (
            bus._gates.pending("worker", 12345, interagent_session_name("main", 0, None, "x")) == 2
        )
    )
    assert bus._gates.pending("worker", 12345, interagent_session_name("main", 0, None, "x")) == 2
    for text in ("1", "2", "3"):
        rec.gate(text).set()
    await _all_done(bus)
    assert [e for e in rec.events if e.startswith("start")] == ["start:1", "start:3"]
    assert _clean(bus)


async def test_cancel_while_waiting_for_a_slot(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path, max_parallel=1)
    rec.gate("1")
    first = _send(bus, "1", lane="a")
    second = _send(bus, "2", lane="b")
    await _until(lambda: bus._gates.stats("worker")[:2] == (1, 1))
    assert bus._gates.stats("worker")[:2] == (1, 1)
    bus._async_tasks[second].asyncio_task.cancel()
    await _until(lambda: bus._gates.stats("worker")[:2] == (1, 0))
    assert bus._gates.stats("worker")[:2] == (1, 0)
    rec.gate("1").set()
    await _all_done(bus)
    assert first
    assert _clean(bus)


async def test_cancel_while_the_cli_runs(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path, max_parallel=1)
    rec.gate("1")
    first = _send(bus, "1", lane="a")
    follower = _send(bus, "2", lane="a")
    await _until(lambda: "start:1" in rec.events)
    bus._async_tasks[first].asyncio_task.cancel()
    await _all_done(bus)
    assert "start:2" in rec.events  # the follower got the session and the slot
    assert follower
    assert _clean(bus)


async def test_cancel_during_the_stale_session_retry(tmp_path: Path) -> None:
    bus, rec, orchs, _ = _make(tmp_path)
    rec.gate("1")
    first = _send(bus, "1", lane="x")
    await _until(lambda: "start:1" in rec.events)
    rec.gate("1").set()
    await _all_done(bus)  # the session now has a session id
    calls = {"n": 0}
    blocker = asyncio.Event()

    async def execute(_request):
        calls["n"] += 1
        if calls["n"] == 1:
            return AgentResponse(result="No conversation found with session ID: x", is_error=True)
        await blocker.wait()  # the retry hangs
        return AgentResponse(result="never")

    orchs["worker"]._cli_service.execute = execute
    retry_id = _send(bus, "retry", lane="x")
    follower = _send(bus, "after", lane="x")
    await _until(lambda: calls["n"] == 2)
    assert calls["n"] == 2  # stale error, then the fresh retry is running
    bus._async_tasks[retry_id].asyncio_task.cancel()
    await _until(lambda: calls["n"] == 3)
    assert calls["n"] == 3  # the follower now runs (its stale/fresh turn)
    blocker.set()
    await _all_done(bus)
    assert first
    assert follower
    assert _clean(bus)


async def test_a_task_cancelled_before_its_first_step_still_frees_its_place(
    tmp_path: Path,
) -> None:
    bus, _rec, _, _ = _make(tmp_path)
    task_id = _send(bus, "x", lane="solo")
    bus._async_tasks[task_id].asyncio_task.cancel()  # cancelled before the coroutine ever ran
    await _until(lambda: _clean(bus))
    assert _clean(bus)


# -- time contract -----------------------------------------------------------------------------


async def test_execution_limit_starts_at_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bus_module, "_ASYNC_TIMEOUT", 0.25)
    bus, rec, orchs, results = _make(tmp_path)
    first, second = rec.gate("1"), rec.gate("2")
    started: asyncio.Queue[None] = asyncio.Queue()

    async def execute(request):
        started.put_nowait(None)
        return await rec.execute(request)

    monkeypatch.setattr(orchs["worker"]._cli_service, "execute", execute)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    accepted_at = now = real_time()
    watchdog = now + 5
    # Freeze the clock for the test phases, with a real-time escape for stalled tests.
    monkeypatch.setattr(loop, "time", lambda: now + max(0.0, real_time() - watchdog))

    _send(bus, "1", lane="x")
    queued = _send(bus, "2", lane="x")
    try:
        await asyncio.wait_for(started.get(), 5)
        assert rec.events == ["start:1"]
        assert bus.admission_info(queued) == (True, 1)

        now = accepted_at + 0.15
        first.set()
        await asyncio.wait_for(started.get(), 5)
        assert rec.events == ["start:1", "end:1", "start:2"]

        now = accepted_at + 0.30
        # Let any execution deadline that predates this clock tick fire before release.
        clock_advanced = asyncio.Event()
        loop.call_at(now, clock_advanced.set)
        await clock_advanced.wait()
        second.set()
        await _all_done(bus)
        assert [r.success for r in results] == [True, True]
    finally:
        first.set()
        second.set()
        await _all_done(bus)


async def test_queue_wait_limit_gives_a_distinct_result_with_the_session_name(
    tmp_path: Path,
) -> None:
    bus, rec, _, results = _make(tmp_path, queue_wait=0.08)
    rec.gate("long")
    _send(bus, "long", lane="x")
    _send(bus, "second", lane="x")
    await asyncio.sleep(0.2)
    rec.gate("long").set()
    await _all_done(bus)
    failed = [r for r in results if not r.success]
    assert len(failed) == 1
    assert bus_module.QUEUE_WAIT_TIMEOUT in failed[0].error
    assert "Timeout after" not in failed[0].error
    assert failed[0].session_name == interagent_session_name("main", 0, None, "x")
    assert "start:second" not in rec.events  # never started
    assert _clean(bus)


async def test_slow_preparation_counts_toward_the_wait_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, rec, _, results = _make(tmp_path, queue_wait=0.05)

    async def slow_notice(_task):
        await asyncio.sleep(1)

    monkeypatch.setattr(bus, "_notify_recipient", slow_notice)
    _send(bus, "1", lane="x")
    await _all_done(bus)
    assert bus_module.QUEUE_WAIT_TIMEOUT in results[0].error
    assert rec.calls == 0
    assert _clean(bus)


async def test_execution_timeout_stays_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bus_module, "_ASYNC_TIMEOUT", 0.05)
    bus, rec, _, results = _make(tmp_path)
    rec.delay = 0.5
    _send(bus, "1", lane="x")
    await _all_done(bus)
    assert "Timeout after" in results[0].error
    assert bus_module.QUEUE_WAIT_TIMEOUT not in results[0].error
    assert results[0].session_name
    assert _clean(bus)


async def test_waited_includes_the_queue_wait_only(tmp_path: Path) -> None:
    import re

    bus, rec, orchs, _ = _make(tmp_path)
    prompts: list[str | None] = []
    original = rec.execute

    async def execute(request):
        prompts.append(request.received_context)
        return await original(request)

    orchs["worker"]._cli_service.execute = execute
    rec.gate("1")
    _send(bus, "1", lane="x")
    _send(bus, "2", lane="x")
    await _until(lambda: "start:1" in rec.events)
    await _until(
        lambda: (
            bus._gates.pending("worker", 12345, interagent_session_name("main", 0, None, "x")) == 2
        )
    )
    await asyncio.sleep(1.2)
    rec.gate("1").set()
    await _all_done(bus)
    assert "Waited" not in (prompts[0] or "")
    assert re.search(r"\[Waited: ([1-9]\d*)s\]", prompts[1] or "")
    assert (prompts[1] or "").startswith("[Received:")  # receipt time itself is unchanged


# -- synchronous sends -------------------------------------------------------------------------


async def test_sync_send_waits_in_the_same_queue_within_its_budget(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path)
    rec.gate("busy")
    _send(bus, "busy", lane="x")
    await _until(lambda: "start:busy" in rec.events)
    waiting = asyncio.create_task(bus.send("main", "worker", "\nsync\n", lane="x"))
    await _until(
        lambda: (
            bus._gates.pending("worker", 12345, interagent_session_name("main", 0, None, "x")) == 2
        )
    )
    assert "start:sync" not in rec.events
    rec.gate("busy").set()
    reply = await asyncio.wait_for(waiting, 2)
    assert reply.success
    assert rec.events.index("end:busy") < rec.events.index("start:sync")
    await _all_done(bus)
    assert _clean(bus)


async def test_sync_wait_and_execution_share_one_budget(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path)
    rec.gate("busy")
    _send(bus, "busy", lane="x")
    await _until(lambda: "start:busy" in rec.events)
    waiting = asyncio.create_task(
        bus.send("main", "worker", "\nsync\n", lane="x", send_timeout=0.2)
    )
    await asyncio.sleep(0.12)
    rec.gate("busy").set()
    rec.delay = 0.15  # 0.12 s of waiting + 0.15 s of running > 0.2 s
    reply = await asyncio.wait_for(waiting, 2)
    assert not reply.success
    assert "Timeout after" in (reply.error or "")
    await _all_done(bus)
    assert _clean(bus)


async def test_sync_send_that_never_gets_in_gives_up_and_frees_its_place(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path)
    rec.gate("busy")
    _send(bus, "busy", lane="x")
    await _until(lambda: "start:busy" in rec.events)
    reply = await bus.send("main", "worker", "\nsync\n", lane="x", send_timeout=0.1)
    assert not reply.success
    assert "start:sync" not in rec.events
    assert bus._gates.pending("worker", 12345, interagent_session_name("main", 0, None, "x")) == 1
    rec.gate("busy").set()
    await _all_done(bus)
    assert _clean(bus)


async def test_sync_reply_reports_that_it_queued(tmp_path: Path) -> None:
    bus, rec, _, _ = _make(tmp_path)
    rec.gate("busy")
    _send(bus, "busy", lane="x")
    await _until(lambda: "start:busy" in rec.events)
    waiting = asyncio.create_task(bus.send("main", "worker", "\nsync\n", lane="x"))
    key = ("worker", 12345, interagent_session_name("main", 0, None, "x"))
    await _until(lambda: len(bus._gates._queues[key]) == 2 and bus._gates._queues[key][-1].waited)
    rec.gate("busy").set()
    reply = await asyncio.wait_for(waiting, 2)
    assert (reply.queued, reply.ahead) == (True, 1)
    solo = await bus.send("main", "worker", "\nsolo\n", lane="y")
    assert (solo.queued, solo.ahead) == (False, 0)
    await _all_done(bus)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("predecessor_finished", (False, 0)),
        ("other_session_first", (True, 0)),
        ("capacity_reduced", (True, 0)),
        ("one_predecessor_left", (True, 2)),
    ],
)
async def test_sync_reply_reports_actual_admission_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, expected: tuple[bool, int]
) -> None:
    from ductor_bot.infra.input_context import received_at

    bus, rec, orchs, _ = _make(tmp_path, max_parallel=2 if scenario == "capacity_reduced" else 1)
    preparing = asyncio.Event()
    prepared = asyncio.Event()
    original_capture = bus._capture_delegation
    contexts = []

    async def capture(*args):
        if args[4].strip() == "target":
            preparing.set()
            await prepared.wait()
        return await original_capture(*args)

    async def execute(request):
        if "\ntarget\n" in request.prompt:
            contexts.append(request.received_context)
        return await rec.execute(request)

    monkeypatch.setattr(bus, "_capture_delegation", capture)
    monkeypatch.setattr(orchs["worker"]._cli_service, "execute", execute)
    tasks = []

    def send(text, lane):
        task = asyncio.create_task(bus.send("main", "worker", f"\n{text}\n", lane=lane))
        tasks.append(task)
        return task

    key = ("worker", 12345, interagent_session_name("main", 0, None, "x"))
    try:
        rec.gate("first")
        rec.gate("second")
        if scenario != "other_session_first":
            first = send("first", "other" if scenario == "capacity_reduced" else "x")
            await _until(lambda: "start:first" in rec.events)
        if scenario == "one_predecessor_left":
            send("second", "x")
            await _until(
                lambda: len(bus._gates._queues[key]) == 2 and bus._gates._queues[key][-1].waited
            )
        with received_at(100):
            target = send("target", "x")
        await asyncio.wait_for(preparing.wait(), 2)
        reservation = bus._gates._queues[key][-1]
        if scenario in ("predecessor_finished", "one_predecessor_left"):
            rec.gate("first").set()
            assert (await asyncio.wait_for(first, 2)).success
            if scenario == "one_predecessor_left":
                await _until(lambda: "start:second" in rec.events)
        elif scenario == "other_session_first":
            first = send("first", "other")
            await _until(lambda: "start:first" in rec.events)
        else:
            bus._gates.set_agent_limit("worker", 1)

        prepared.set()
        if expected[0]:
            await _until(lambda: reservation.waited)
        rec.gate("first").set()
        rec.gate("second").set()
        reply = await asyncio.wait_for(target, 2)
        assert reply.success
        assert len(contexts) == 1
        assert contexts[0] is not None
        assert ("Waited" in contexts[0]) == expected[0]
        assert (reply.queued, reply.ahead) == expected
        await asyncio.gather(*tasks)
        assert _clean(bus)
    finally:
        prepared.set()
        rec.gate("first").set()
        rec.gate("second").set()
        await asyncio.gather(*tasks, return_exceptions=True)


# -- questions: reserve only for the Named-session fallback -----------------------------------


def _question(sender: str = "worker") -> DelegationContext:
    return DelegationContext(
        request_id="r1", mode="async", sender="main", recipient=sender, chat_id=-777, topic_id=5
    )


async def test_question_answered_in_the_original_session_reserves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, rec, _, _ = _make(tmp_path)
    monkeypatch.setattr(
        injection, "_answer_async_delegation_question", AsyncMock(return_value="ans")
    )
    bus._delegations["r1"] = _question()
    reserve = MagicMock(wraps=bus._reserve)
    monkeypatch.setattr(bus, "_reserve", reserve)
    out = await bus.send("worker", "main", "q?", delegation_id="r1")
    assert out.text == "ans"
    reserve.assert_not_called()
    assert rec.calls == 0


async def test_question_fallback_reserves_the_actual_named_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, _rec, orchs, _ = _make(tmp_path)
    monkeypatch.setattr(
        injection, "_answer_async_delegation_question", AsyncMock(return_value=None)
    )
    bus._delegations["r1"] = _question()
    reserve = MagicMock(wraps=bus._reserve)
    monkeypatch.setattr(bus, "_reserve", reserve)
    reply = await bus.send("worker", "main", "\nq1\n", delegation_id="r1", lane="ask1")
    name = interagent_session_name("worker", -777, 5, "ask1")
    reserve.assert_called_once_with("main", name)
    assert orchs["main"]._named_sessions.get(12345, name) is not None
    assert reply.text == "done q1"
    assert bus._gates.stats("main") == (0, 0, 0)  # entered and left


async def test_two_lane_questions_run_in_parallel_and_each_gets_its_own_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, rec, _, _ = _make(tmp_path)
    monkeypatch.setattr(
        injection, "_answer_async_delegation_question", AsyncMock(return_value=None)
    )
    bus._delegations["r1"] = _question()
    for text in ("q1", "q2"):
        rec.gate(text)
    tasks = [
        asyncio.create_task(
            bus.send("worker", "main", f"\n{text}\n", delegation_id="r1", lane=lane)
        )
        for text, lane in (("q1", "one"), ("q2", "two"))
    ]
    await _until(lambda: len(rec.events) >= 2)
    assert sorted(rec.events) == ["start:q1", "start:q2"]  # parallel
    rec.gate("q1").set()
    rec.gate("q2").set()
    answers = await asyncio.gather(*tasks)
    assert [a.text for a in answers] == ["done q1", "done q2"]
    assert bus._gates.stats("main") == (0, 0, 0)


async def test_bus_reserves_question_fallback_and_passes_lock_callback(tmp_path: Path) -> None:
    """Only the original-session attempt gets the lock-wait callback."""
    bus, _rec, orchs, _ = _make(tmp_path)
    seen: dict[str, object] = {}
    original = AsyncMock(return_value=None)
    orchs["main"].answer_delegation_question = original
    bus._delegations["r1"] = _question()

    async def fake(_sender, _message, **kwargs):
        seen.update(kwargs)
        assert bus._gates.stats("main") == (1, 0, 1)
        return "ans", "", ""

    orchs["main"].handle_interagent_message = fake  # type: ignore[method-assign]
    reply = await bus.send("worker", "main", "q?", delegation_id="r1")
    assert reply.success
    assert callable(original.call_args.kwargs["lock_waited"])
    assert "admission" not in seen
    assert "lock_waited" not in seen
    seen.clear()

    async def plain(_sender, _message, **kwargs):
        seen.update(kwargs)
        return "ans", "", ""

    orchs["worker"].handle_interagent_message = plain  # type: ignore[method-assign]
    await bus.send("main", "worker", "\nx\n")
    assert seen
    assert "admission" not in seen
    assert "lock_waited" not in seen
    assert _clean(bus)
    assert bus._gates.stats("main") == (0, 0, 0)


@pytest.mark.parametrize("route", ["sync", "async", "question"])
@pytest.mark.parametrize(
    ("duration", "blocked", "prior", "expected"),
    [
        (0.005, False, None, ""),
        (0.0001, True, None, "[Waited: 0s]"),
        (1.5, False, 5, "[Waited: 5s]"),
    ],
)
async def test_admission_receipt_waited(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    duration: float,
    blocked: bool,
    prior: float | None,
    expected: str,
) -> None:
    from types import SimpleNamespace

    from ductor_bot.infra.input_context import current_input_context, received_at
    from ductor_bot.multiagent.session_gate import Reservation

    bus, rec, orchs, _ = _make(tmp_path)
    holder = None
    recipient = "main" if route == "question" else "worker"
    session = (
        interagent_session_name("worker", -777, 5, "x")
        if route == "question"
        else interagent_session_name("main", 0, None, "x")
    )
    if blocked:
        holder = bus._reserve(recipient, session)
        await holder.admit()
    reservation = bus._reserve(recipient, session)
    now = 10.0
    original = Reservation.admit

    async def admit(self):
        nonlocal now
        if self is reservation and holder is not None:
            asyncio.get_running_loop().call_soon(holder.release)
        await original(self)
        if self is reservation:
            now += duration

    monkeypatch.setattr(Reservation, "admit", admit)
    monkeypatch.setattr(bus_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    contexts = []

    async def execute(request):
        contexts.append(request.received_context)
        return await rec.execute(request)

    monkeypatch.setattr(orchs[recipient]._cli_service, "execute", execute)
    try:
        with received_at(100, waited_seconds=prior):
            if route == "sync":
                await bus._enter_sync(reservation, asyncio.get_running_loop().time() + 5)
                contexts.append(current_input_context("UTC"))
            elif route == "async":
                task = bus_module.AsyncInterAgentTask(
                    "test",
                    "main",
                    "worker",
                    "\nmessage\n",
                    lane="x",
                    reservation=reservation,
                    silent=True,
                )
                await bus._execute_async(task)
            else:
                bus._delegations["r1"] = _question()
                monkeypatch.setattr(bus, "_reserve", MagicMock(return_value=reservation))
                # The receipt is already seeded above; skip the arrival decorator.
                await bus.send.__wrapped__(
                    bus, "worker", "main", "\nmessage\n", delegation_id="r1", lane="x"
                )
        assert len(contexts) == 1
        assert contexts[0] is not None
        if expected:
            assert contexts[0].endswith(expected)
        else:
            assert "[Waited" not in contexts[0]
    finally:
        reservation.release()
        if holder is not None:
            holder.release()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("exception", "Error processing inter-agent message from 'main'"),
        ("timeout_exception", "Error processing inter-agent message from 'main'"),
        (
            "error",
            (
                "The recipient's CLI run ended in an error; "
                "the request may have been partly carried out. CLI error: rate limit"
            ),
        ),
        (
            "timeout",
            (
                "The recipient's CLI run timed out before it produced a reply; "
                "the request may have been partly carried out."
            ),
        ),
        (
            "retry_exception",
            "Error processing inter-agent message from 'main' (after stale-session retry)",
        ),
        (
            "retry_error",
            (
                "The recipient's CLI run ended in an error; "
                "the request may have been partly carried out. CLI error: rate limit"
            ),
        ),
        ("success", ""),
        ("retry_success", ""),
        ("bus_timeout", "Timeout after 1s"),
    ],
)
async def test_recipient_run_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, scenario: str, expected: str
) -> None:
    bus, _, orchs, results = _make(tmp_path)
    worker = orchs["worker"]
    retry = scenario.startswith("retry_")
    if retry:
        assert (await bus.send("main", "worker", "\nseed\n", lane="x")).success
    outcome = scenario.removeprefix("retry_")
    final = {
        "exception": RuntimeError("synthetic crash"),
        "timeout_exception": TimeoutError("synthetic timeout"),
        "error": AgentResponse(result="rate limit", is_error=True, session_id="final"),
        "timeout": AgentResponse(result="", timed_out=True),
    }.get(outcome, AgentResponse(result="done", session_id="final"))
    responses = [final]
    if retry:
        responses.insert(
            0,
            AgentResponse(result="No conversation found with session ID: sid-seed", is_error=True),
        )
    execute = AsyncMock(side_effect=responses)
    if scenario == "bus_timeout":

        async def block(_request):
            await asyncio.Event().wait()

        execute.side_effect = block
        monkeypatch.setattr(bus_module, "_ASYNC_TIMEOUT", 1)
    worker._cli_service.execute = execute
    if mode == "sync":
        reply = await bus.send(
            "main",
            "worker",
            "work",
            lane="x",
            send_timeout=1 if scenario == "bus_timeout" else 5,
        )
        assert reply.success == (not expected)
        assert reply.text == ("" if expected else "done")
        assert (reply.error or "") == expected
    else:
        _send(bus, "work", lane="x")
        await _all_done(bus)
        assert len(results) == 1
        result = results[0]
        assert result.success == (not expected)
        assert (result.error or "") == expected
        assert result.session_name == interagent_session_name("main", 0, None, "x")
        assert ("was stale" in result.provider_switch_notice) == retry
        assert result.result_text == ("" if expected else "done")
    assert execute.await_count == len(responses)
    ns = worker._named_sessions.get(12345, interagent_session_name("main", 0, None, "x"))
    assert ns is not None
    assert ns.status == "idle"
    if isinstance(final, AgentResponse) and final.session_id and scenario != "bus_timeout":
        assert ns.session_id == final.session_id
    assert _clean(bus)


_STALE_REASON = (
    "The recipient's CLI run was stopped by stale-process cleanup; "
    "the request may have been partly carried out."
)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        pytest.param(
            AgentResponse(result="partial", stale_killed=True),
            _STALE_REASON + " Output before termination: partial",
            id="partial",
        ),
        pytest.param(AgentResponse(result="", stale_killed=True), _STALE_REASON, id="empty"),
        pytest.param(
            AgentResponse(result="partial", stale_killed=True, is_error=True),
            _STALE_REASON + " Output before termination: partial",
            id="error",
        ),
        pytest.param(
            AgentResponse(result="partial", stale_killed=True, timed_out=True),
            "The recipient's CLI run timed out before it produced a reply; "
            "the request may have been partly carried out.",
            id="timeout",
        ),
        pytest.param(
            AgentResponse(result="No conversation found", stale_killed=True, is_error=True),
            _STALE_REASON + " Output before termination: No conversation found",
            id="invalid-session",
        ),
    ],
)
async def test_recipient_stale_run(tmp_path: Path, response: AgentResponse, expected: str) -> None:
    bus, _, orchs, _ = _make(tmp_path)
    worker = orchs["worker"]
    assert (await bus.send("main", "worker", "\nseed\n", lane="x")).success
    name = interagent_session_name("main", 0, None, "x")
    original = worker._named_sessions.get(12345, name)
    execute = AsyncMock(
        side_effect=[response, AgentResponse(result="retried", session_id="replacement")]
    )
    worker._cli_service.execute = execute
    reply = await bus.send("main", "worker", "work", lane="x")
    execute.assert_awaited_once()
    assert worker._named_sessions.get(12345, name) is original
    assert not reply.success
    assert reply.text == ""
    assert reply.error == expected
    assert _clean(bus)


@pytest.mark.parametrize("session_id", [None, "final"], ids=["no-id", "with-id"])
async def test_recipient_stale_run_settles_session(tmp_path: Path, session_id: str | None) -> None:
    bus, _, orchs, _ = _make(tmp_path)
    worker = orchs["worker"]
    worker._cli_service.execute = AsyncMock(
        return_value=AgentResponse(result="partial", stale_killed=True, session_id=session_id)
    )
    await bus.send("main", "worker", "work", lane="x")
    ns = worker._named_sessions.get(12345, interagent_session_name("main", 0, None, "x"))
    assert ns is not None
    assert ns.status == "idle"
    assert ns.session_id == (session_id or "")


async def test_recipient_retry_stale_run(tmp_path: Path) -> None:
    bus, _, orchs, results = _make(tmp_path)
    worker = orchs["worker"]
    assert (await bus.send("main", "worker", "\nseed\n", lane="x")).success
    execute = AsyncMock(
        side_effect=[
            AgentResponse(result="No conversation found with session ID: sid-seed", is_error=True),
            AgentResponse(result="partial", stale_killed=True),
        ]
    )
    worker._cli_service.execute = execute
    _send(bus, "work", lane="x")
    await _all_done(bus)
    assert execute.await_count == 2
    assert len(results) == 1
    result = results[0]
    assert "was stale" in result.provider_switch_notice
    assert not result.success
    assert result.result_text == ""
    assert result.error == _STALE_REASON + " Output before termination: partial"
    assert _clean(bus)


_EXIT_REASON = (
    "The recipient's CLI run exited with code {code} after reporting a result; "
    "the request may have been partly carried out."
)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        pytest.param(
            AgentResponse(result="done", returncode=1),
            _EXIT_REASON.format(code=1) + " Output before exit: done",
            id="partial",
        ),
        pytest.param(
            AgentResponse(result="done", returncode=-9),
            _EXIT_REASON.format(code=-9) + " Output before exit: done",
            id="negative",
        ),
        pytest.param(
            AgentResponse(result="", returncode=1),
            _EXIT_REASON.format(code=1),
            id="empty",
        ),
        pytest.param(
            AgentResponse(result="done", returncode=1, timed_out=True),
            "The recipient's CLI run timed out before it produced a reply; "
            "the request may have been partly carried out.",
            id="timeout",
        ),
        pytest.param(
            AgentResponse(result="done", returncode=1, stale_killed=True),
            _STALE_REASON + " Output before termination: done",
            id="stale",
        ),
        pytest.param(
            AgentResponse(result="boom", returncode=1, is_error=True),
            "The recipient's CLI run ended in an error; "
            "the request may have been partly carried out. CLI error: boom",
            id="error",
        ),
        pytest.param(
            AgentResponse(result="No conversation found", returncode=1),
            _EXIT_REASON.format(code=1) + " Output before exit: No conversation found",
            id="invalid-session-text",
        ),
    ],
)
async def test_recipient_exit_code(tmp_path: Path, response: AgentResponse, expected: str) -> None:
    bus, _, orchs, _ = _make(tmp_path)
    worker = orchs["worker"]
    assert (await bus.send("main", "worker", "\nseed\n", lane="x")).success
    name = interagent_session_name("main", 0, None, "x")
    original = worker._named_sessions.get(12345, name)
    execute = AsyncMock(
        side_effect=[response, AgentResponse(result="retried", session_id="replacement")]
    )
    worker._cli_service.execute = execute
    reply = await bus.send("main", "worker", "work", lane="x")
    execute.assert_awaited_once()
    assert worker._named_sessions.get(12345, name) is original
    assert not reply.success
    assert reply.text == ""
    assert reply.error == expected
    assert _clean(bus)


@pytest.mark.parametrize("session_id", [None, "final"], ids=["no-id", "with-id"])
async def test_recipient_exit_code_settles_session(tmp_path: Path, session_id: str | None) -> None:
    bus, _, orchs, _ = _make(tmp_path)
    worker = orchs["worker"]
    worker._cli_service.execute = AsyncMock(
        return_value=AgentResponse(result="partial", returncode=1, session_id=session_id)
    )
    reply = await bus.send("main", "worker", "work", lane="x")
    ns = worker._named_sessions.get(12345, interagent_session_name("main", 0, None, "x"))
    assert ns is not None
    assert ns.status == "idle"
    assert ns.session_id == (session_id or "")
    assert not reply.success


async def test_recipient_retry_exit_code(tmp_path: Path) -> None:
    bus, _, orchs, results = _make(tmp_path)
    worker = orchs["worker"]
    assert (await bus.send("main", "worker", "\nseed\n", lane="x")).success
    execute = AsyncMock(
        side_effect=[
            AgentResponse(result="No conversation found with session ID: sid-seed", is_error=True),
            AgentResponse(result="partial", returncode=1),
        ]
    )
    worker._cli_service.execute = execute
    _send(bus, "work", lane="x")
    await _all_done(bus)
    assert execute.await_count == 2
    assert len(results) == 1
    result = results[0]
    assert "was stale" in result.provider_switch_notice
    assert not result.success
    assert result.result_text == ""
    assert result.error == _EXIT_REASON.format(code=1) + " Output before exit: partial"
    assert _clean(bus)


async def test_recipient_zero_exit_code(tmp_path: Path) -> None:
    bus, _, orchs, _ = _make(tmp_path)
    worker = orchs["worker"]
    execute = AsyncMock(return_value=AgentResponse(result="done", returncode=0))
    worker._cli_service.execute = execute
    reply = await bus.send("main", "worker", "work", lane="x")
    execute.assert_awaited_once()
    assert reply.success
    assert reply.text == "done"
    assert _clean(bus)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("session", (True, 1)),
        ("slot", (True, 1)),
        ("solo", (False, 0)),
        ("forecast_only", (False, 0)),
        ("failure", (False, 0)),
    ],
)
async def test_question_fallback_reply_reports_actual_wait(
    tmp_path: Path, scenario: str, expected: tuple[bool, int]
) -> None:
    bus, rec, orchs, _ = _make(tmp_path, max_parallel=1)
    contexts = []
    waiting = scenario in {"session", "slot", "failure"}
    key = ("main", 12345, interagent_session_name("worker", -777, 5, "ask"))
    other = ("main", 12345, interagent_session_name("worker", -777, 5, "other"))

    async def execute(request):
        if "\nquestion\n" in request.prompt:
            contexts.append(request.received_context)
            if scenario == "failure":
                return AgentResponse(result="rate limit", is_error=True)
        return await rec.execute(request)

    orchs["main"]._cli_service.execute = execute
    rec.gate("delegation")
    delegation_id = _send(bus, "delegation", chat=-777, topic=5)
    await _until(lambda: "start:delegation" in rec.events)
    holder = None
    question = None
    try:
        if waiting or scenario == "forecast_only":
            holder = bus._gates.reserve(*(key if scenario in {"session", "failure"} else other))
            if waiting:
                await holder.admit()
        rec.gate("question")
        question = asyncio.create_task(
            bus.send("worker", "main", "\nquestion\n", delegation_id=delegation_id, lane="ask")
        )
        await _until(
            lambda: (
                len(bus._gates._queues.get(key, ()))
                == (2 if scenario in {"session", "failure"} else 1)
            )
        )
        reservation = bus._gates._queues[key][-1]
        if waiting:
            await _until(lambda: reservation.waited)
            assert not reservation.admitted
            assert (reservation.slot_future is not None) == (scenario == "slot")
            assert holder is not None
            holder.release()
        assert reservation.ahead == (0 if scenario == "solo" else 1)
        assert reservation.waited == waiting
        rec.gate("question").set()
        reply = await asyncio.wait_for(question, 2)
        assert reply.success == (scenario != "failure")
        assert len(contexts) == 1
        assert ("Waited" in (contexts[0] or "")) == waiting
        assert (reply.queued, reply.ahead) == expected
        assert reply.ahead == (reservation.ahead if reply.queued else 0)
    finally:
        if holder is not None:
            holder.release()
        rec.gate("question").set()
        rec.gate("delegation").set()
        if question is not None:
            await asyncio.gather(question, return_exceptions=True)
        await _all_done(bus)
    followup = await bus.send(
        "worker", "main", "\nfollowup\n", chat_id=-777, topic_id=5, lane="ask"
    )
    assert followup.success
    assert _clean(bus)
    assert bus._gates.stats("main") == (0, 0, 0)


async def test_question_original_session_reply_is_not_queued(tmp_path: Path) -> None:
    """An original-session answer that does not wait for the lock is not queued."""
    from ductor_bot.bus.lock_pool import LockPool
    from tests.multiagent.test_delegation_context import seed_topic

    bus, rec, orchs, _ = _make(tmp_path)
    main = orchs["main"]
    key, _ = await seed_topic(main)
    main._lock_pool = LockPool()
    main._cli_service.execute = AsyncMock(return_value=AgentResponse(result="answer"))
    rec.gate("delegation")
    delegation_id = bus.send_async(
        "main",
        "worker",
        "\ndelegation\n",
        opts=AsyncSendOptions(
            chat_id=key.chat_id,
            topic_id=key.topic_id,
            source_session_kind="foreground",
            silent=True,
        ),
    )
    try:
        await _until(lambda: "start:delegation" in rec.events)
        reply = await bus.send("worker", "main", "question", delegation_id=delegation_id)
        assert reply.success
        assert reply.text == "answer"
        assert (reply.queued, reply.ahead) == (False, 0)
        assert main._named_sessions.list_active(12345) == []
        assert main._cli_service.execute.call_args.args[0].resume_session == "source-42"
    finally:
        rec.gate("delegation").set()
        await _all_done(bus)
    assert _clean(bus)
    assert bus._gates.stats("main") == (0, 0, 0)


@pytest.mark.parametrize("scenario", ["answer", "missing", "failure", "unwired"])
async def test_question_original_lock_acquisition(tmp_path: Path, scenario: str) -> None:
    from ductor_bot.bus.lock_pool import LockPool
    from tests.multiagent.test_delegation_context import seed_topic

    bus, rec, orchs, _ = _make(tmp_path)
    main = orchs["main"]
    key, _ = await seed_topic(main)
    pool = LockPool()
    main._lock_pool = None if scenario == "unwired" else pool
    lock = pool.get(key.lock_key)
    execute = AsyncMock(return_value=AgentResponse(result="answer", is_error=scenario == "failure"))
    main._cli_service.execute = execute
    rec.gate("delegation")
    delegation_id = bus.send_async(
        "main",
        "worker",
        "\ndelegation\n",
        opts=AsyncSendOptions(
            chat_id=key.chat_id,
            topic_id=key.topic_id,
            source_session_kind="foreground",
            silent=True,
        ),
    )
    await lock.acquire()
    question = None
    try:
        await _until(lambda: "start:delegation" in rec.events)
        if scenario == "missing":
            main._sessions.get_active = AsyncMock(return_value=None)
        question = asyncio.create_task(
            bus.send("worker", "main", "question", delegation_id=delegation_id)
        )
        if scenario != "unwired":
            await _until(lambda: bool(lock._waiters))
            lock.release()
        reply = await asyncio.wait_for(question, 2)
        assert reply.success == (scenario != "failure")
        execute.assert_awaited_once()
        request = execute.call_args.args[0]
        assert ("Waited" in (request.received_context or "")) == (scenario != "unwired")
        assert (request.resume_session == "source-42") == (scenario in {"answer", "failure"})
        assert (reply.queued, reply.ahead) == (scenario in {"answer", "missing"}, 0)
    finally:
        if lock.locked():
            lock.release()
        if question is not None:
            await asyncio.gather(question, return_exceptions=True)
        rec.gate("delegation").set()
        await _all_done(bus)
        assert _clean(bus)
        assert bus._gates.stats("main") == (0, 0, 0)


@pytest.mark.parametrize("timed_out", [False, True], ids=["stale", "timeout"])
async def test_question_original_stale_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timed_out: bool
) -> None:
    from ductor_bot.bus.lock_pool import LockPool
    from tests.multiagent.test_delegation_context import seed_topic

    bus, rec, orchs, _ = _make(tmp_path)
    main = orchs["main"]
    key, _ = await seed_topic(main)
    main._lock_pool = LockPool()
    execute = AsyncMock(
        return_value=AgentResponse(
            result="partial", stale_killed=True, timed_out=timed_out, session_id="source-42"
        )
    )
    main._cli_service.execute = execute
    update = AsyncMock(wraps=injection._update_session)
    monkeypatch.setattr(injection, "_update_session", update)
    rec.gate("delegation")
    delegation_id = bus.send_async(
        "main",
        "worker",
        "\ndelegation\n",
        opts=AsyncSendOptions(
            chat_id=key.chat_id,
            topic_id=key.topic_id,
            source_session_kind="foreground",
            silent=True,
        ),
    )
    try:
        await _until(lambda: "start:delegation" in rec.events)
        reply = await bus.send("worker", "main", "question", delegation_id=delegation_id)
        execute.assert_awaited_once()
        assert execute.call_args.args[0].resume_session == "source-42"
        assert main._named_sessions.list_active(12345) == []
        assert not reply.success
        assert reply.text == ""
        expected = (
            "injected turn did not complete (timeout)"
            if timed_out
            else _STALE_REASON + " Output before termination: partial"
        )
        assert reply.error == "InjectionIncomplete: " + expected
        update.assert_awaited_once()
        assert update.await_args.kwargs["counts_as_activity"] is False
    finally:
        rec.gate("delegation").set()
        await _all_done(bus)
    assert _clean(bus)


@pytest.mark.parametrize(
    ("timed_out", "stale_killed", "expected"),
    [
        pytest.param(
            False,
            False,
            _EXIT_REASON.format(code=1) + " Output before exit: partial",
            id="exit-code",
        ),
        pytest.param(True, False, "injected turn did not complete (timeout)", id="timeout"),
        pytest.param(
            False,
            True,
            _STALE_REASON + " Output before termination: partial",
            id="stale",
        ),
    ],
)
async def test_question_original_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timed_out: bool,
    stale_killed: bool,
    expected: str,
) -> None:
    from ductor_bot.bus.lock_pool import LockPool
    from tests.multiagent.test_delegation_context import seed_topic

    bus, rec, orchs, _ = _make(tmp_path)
    main = orchs["main"]
    key, _ = await seed_topic(main)
    main._lock_pool = LockPool()
    execute = AsyncMock(
        return_value=AgentResponse(
            result="partial",
            returncode=1,
            stale_killed=stale_killed,
            timed_out=timed_out,
            session_id="source-42",
        )
    )
    main._cli_service.execute = execute
    update = AsyncMock(wraps=injection._update_session)
    monkeypatch.setattr(injection, "_update_session", update)
    rec.gate("delegation")
    delegation_id = bus.send_async(
        "main",
        "worker",
        "\ndelegation\n",
        opts=AsyncSendOptions(
            chat_id=key.chat_id,
            topic_id=key.topic_id,
            source_session_kind="foreground",
            silent=True,
        ),
    )
    try:
        await _until(lambda: "start:delegation" in rec.events)
        reply = await bus.send("worker", "main", "question", delegation_id=delegation_id)
        execute.assert_awaited_once()
        assert execute.call_args.args[0].resume_session == "source-42"
        assert main._named_sessions.list_active(12345) == []
        assert not reply.success
        assert reply.text == ""
        assert reply.error == "InjectionIncomplete: " + expected
        update.assert_awaited_once()
        assert update.await_args.kwargs["counts_as_activity"] is False
    finally:
        rec.gate("delegation").set()
        await _all_done(bus)
    assert _clean(bus)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("solo", (True, 0)), ("session", (True, 1)), ("forecast_only", (True, 0))],
)
async def test_question_original_lock_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, expected: tuple[bool, int]
) -> None:
    from ductor_bot.bus.lock_pool import LockPool
    from tests.multiagent.test_delegation_context import seed_topic

    bus, rec, orchs, _ = _make(tmp_path, max_parallel=1)
    main = orchs["main"]
    source, _ = await seed_topic(main)
    main._lock_pool = LockPool()
    lock = main._lock_pool.get(source.lock_key)
    monkeypatch.setattr(injection, "_ASYNC_QUESTION_LOCK_WAIT", 0.02)
    key = ("main", 12345, interagent_session_name("worker", source.chat_id, source.topic_id, "ask"))
    other = (
        "main",
        12345,
        interagent_session_name("worker", source.chat_id, source.topic_id, "other"),
    )
    contexts = []

    async def execute(request):
        contexts.append(request.received_context)
        return await rec.execute(request)

    main._cli_service.execute = execute
    rec.gate("delegation")
    rec.gate("question")
    delegation_id = bus.send_async(
        "main",
        "worker",
        "\ndelegation\n",
        opts=AsyncSendOptions(
            chat_id=source.chat_id,
            topic_id=source.topic_id,
            source_session_kind="foreground",
            silent=True,
        ),
    )
    await lock.acquire()
    holder = None
    question = None
    try:
        await _until(lambda: "start:delegation" in rec.events)
        if scenario != "solo":
            holder = bus._gates.reserve(*(key if scenario == "session" else other))
            if scenario == "session":
                await holder.admit()
        question = asyncio.create_task(
            bus.send("worker", "main", "\nquestion\n", delegation_id=delegation_id, lane="ask")
        )
        await _until(
            lambda: len(bus._gates._queues.get(key, ())) == (2 if scenario == "session" else 1)
        )
        reservation = bus._gates._queues[key][-1]
        if scenario == "session":
            await _until(lambda: reservation.waited)
            assert holder is not None
            holder.release()
        await _until(lambda: "start:question" in rec.events)
        assert reservation.waited == (scenario == "session")
        assert reservation.ahead == (0 if scenario == "solo" else 1)
        rec.gate("question").set()
        reply = await asyncio.wait_for(question, 2)
        assert reply.success
        assert lock.locked()
        assert len(contexts) == 1
        assert "Waited" in (contexts[0] or "")
        assert (reply.queued, reply.ahead) == expected
    finally:
        lock.release()
        if holder is not None:
            holder.release()
        rec.gate("question").set()
        rec.gate("delegation").set()
        if question is not None:
            await asyncio.gather(question, return_exceptions=True)
        await _all_done(bus)
        assert _clean(bus)
        assert bus._gates.stats("main") == (0, 0, 0)


@pytest.mark.parametrize("answer", ["", RuntimeError("synthetic failure"), None])
async def test_original_question_answer_controls_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    bus, rec, _, _ = _make(tmp_path)
    attempt = AsyncMock(
        side_effect=answer if isinstance(answer, Exception) else None,
        return_value=answer,
    )
    monkeypatch.setattr(injection, "_answer_async_delegation_question", attempt)
    bus._delegations["r1"] = _question()
    reserve = MagicMock(wraps=bus._reserve)
    monkeypatch.setattr(bus, "_reserve", reserve)
    reply = await bus.send("worker", "main", "\nquestion\n", delegation_id="r1")
    assert reply.success == (not isinstance(answer, Exception))
    assert reply.text == ("done question" if answer is None else "")
    if isinstance(answer, Exception):
        assert reply.error == "RuntimeError: synthetic failure"
    assert attempt.await_count == 1
    assert reserve.call_count == rec.calls == (1 if answer is None else 0)
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


async def test_original_question_is_not_retried_on_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, rec, orchs, _ = _make(tmp_path)
    bus._delegations["r1"] = _question()
    old_attempt = AsyncMock(return_value=None)
    monkeypatch.setattr(orchs["main"], "answer_delegation_question", old_attempt)
    name = interagent_session_name("worker", -777, 5, "ask")
    holder = bus._reserve("main", name)
    await holder.admit()
    question = asyncio.create_task(
        bus.send("worker", "main", "\nquestion\n", delegation_id="r1", lane="ask")
    )
    key = ("main", 12345, name)
    await _until(lambda: len(bus._gates._queues.get(key, ())) == 2)
    await _until(lambda: bus._gates._queues[key][-1].waited)
    old_stack = bus._agents["main"]
    bus.mark_unavailable("main")
    old_stack.bot.orchestrator.named_sessions.close()
    replacement = Orchestrator(old_stack.config, DuctorPaths(tmp_path / "main"), agent_name="main")
    replacement._cli_service.execute = rec.execute
    new_attempt = AsyncMock(return_value="unexpected")
    monkeypatch.setattr(replacement, "answer_delegation_question", new_attempt)
    stack = MagicMock()
    stack.config = old_stack.config
    stack.bot.orchestrator = replacement
    bus.register("main", stack)
    holder.release()
    reply = await asyncio.wait_for(question, 5)
    assert reply.success
    assert reply.text == "done question"
    assert old_attempt.await_count == 1
    new_attempt.assert_not_awaited()
    assert rec.calls == 1
    assert replacement.named_sessions.get(12345, name) is not None
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


async def test_question_reserves_snapshot_origin_and_own_lane(tmp_path: Path, monkeypatch) -> None:
    bus, rec, orchs, _ = _make(tmp_path)
    rec.gate("delegation")
    delegation_id = _send(bus, "delegation", lane="parent", chat=-777, topic=5)
    await _until(lambda: "start:delegation" in rec.events)
    reserve = MagicMock(wraps=bus._gates.reserve)
    monkeypatch.setattr(bus._gates, "reserve", reserve)
    try:
        reply = await bus.send(
            "worker",
            "main",
            "\nquestion\n",
            delegation_id=delegation_id,
            chat_id=999,
            topic_id=99,
            lane="ASK",
        )
        assert reply.success
        name = interagent_session_name("worker", -777, 5, "ask")
        reserve.assert_called_once_with("main", 12345, name)
        assert orchs["main"].named_sessions.get(12345, name) is not None
    finally:
        rec.gate("delegation").set()
        await _all_done(bus)
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


@pytest.mark.parametrize("named_wait", [False, True])
async def test_question_waited_accumulates_lock_and_named_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_wait: bool
) -> None:
    from types import SimpleNamespace

    from ductor_bot.bus.lock_pool import LockPool
    from ductor_bot.infra import input_context as ic

    bus, rec, orchs, _ = _make(tmp_path)
    now = [100.0, 10.0]
    fake_time = SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[1])
    monkeypatch.setattr(ic, "time", fake_time)
    monkeypatch.setattr(bus_module, "time", fake_time)
    main = orchs["main"]
    main._lock_pool = LockPool()
    context = _question()
    bus._delegations["r1"] = context
    from ductor_bot.multiagent.delegation import delegation_session_key

    key = delegation_session_key(context.transport, context.chat_id, context.topic_id)
    lock = main._lock_pool.get(key.lock_key)
    await lock.acquire()
    acquire = lock.acquire

    async def advance_and_acquire():
        now[1] += 7
        return await acquire()

    monkeypatch.setattr(lock, "acquire", advance_and_acquire)
    monkeypatch.setattr(injection, "_ASYNC_QUESTION_LOCK_WAIT", 0.02)
    contexts = []

    async def execute(request):
        contexts.append(request.received_context)
        return await rec.execute(request)

    main._cli_service.execute = execute
    holder = None
    name = interagent_session_name("worker", -777, 5, "ask")
    if named_wait:
        holder = bus._reserve("main", name)
        await holder.admit()
    question = asyncio.create_task(
        bus.send("worker", "main", "\nquestion\n", delegation_id="r1", lane="ask")
    )
    try:
        if holder is not None:
            gate_key = ("main", 12345, name)
            await _until(lambda: len(bus._gates._queues.get(gate_key, ())) == 2)
            reservation = bus._gates._queues[gate_key][-1]
            await _until(lambda: reservation.waited)
            now[1] += 11
            holder.release()
        reply = await asyncio.wait_for(question, 5)
        assert reply.success
        assert lock.locked()
        assert len(contexts) == 1
        assert contexts[0].endswith(f"[Waited: {18 if named_wait else 7}s]")
    finally:
        lock.release()
        if holder is not None:
            holder.release()
        await asyncio.gather(question, return_exceptions=True)
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


async def test_expired_question_deadline_skips_original_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    bus, rec, orchs, _ = _make(tmp_path)
    attempt = AsyncMock(return_value="")
    monkeypatch.setattr(orchs["main"], "answer_delegation_question", attempt)
    bus._delegations["r1"] = _question()
    reply = await bus.send("worker", "main", "question", delegation_id="r1", send_timeout=0)
    assert not reply.success
    assert reply.error == "Timeout after 0s"
    attempt.assert_not_awaited()
    assert rec.calls == 0
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


@pytest.mark.parametrize("question", [False, True], ids=["regular", "question"])
@pytest.mark.parametrize("scenario", ["session", "slot"])
@pytest.mark.parametrize("deferred", [False, True], ids=["direct", "deferred"])
async def test_sync_request_cancelled_as_admission_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, question: bool, scenario: str, deferred: bool
) -> None:
    """Cancelled in the admission wait (direct) or as the admitted run starts (deferred)."""
    bus, rec, orchs, _ = _make(tmp_path, max_parallel=1)
    admitted = asyncio.Event()

    async def hold_before_run(request: object) -> object:
        # Nothing between the admission and the recipient's run is sure to suspend (on Python
        # 3.13 a thread hand-off that already finished completes without yielding), so the
        # deferred case holds the admitted request where its run would start. The cancellation
        # then travels through the whole path after the admission.
        admitted.set()
        await asyncio.Event().wait()
        return await rec.execute(request)

    if deferred:
        monkeypatch.setattr(orchs["main"]._cli_service, "execute", hold_before_run)
    if question:
        bus._delegations["r1"] = _question()
    name = interagent_session_name("worker", -777, 5, "ask")
    other = interagent_session_name("worker", -777, 5, "other")
    holder = bus._reserve("main", name if scenario == "session" else other)
    await holder.admit()
    task = asyncio.create_task(
        bus.send(
            "worker",
            "main",
            "\nquestion\n",
            delegation_id="r1" if question else "",
            chat_id=-777,
            topic_id=5,
            lane="ask",
        )
    )
    key = ("main", 12345, name)
    try:
        await _until(
            lambda: len(bus._gates._queues.get(key, ())) == (2 if scenario == "session" else 1)
        )
        reservation = bus._gates._queues[key][-1]
        await _until(lambda: reservation.waited)
        assert (reservation.slot_future is not None) == (scenario == "slot")
        holder.release()
        if deferred:
            await _until(admitted.is_set)
        task.cancel()
        result = await asyncio.gather(task, return_exceptions=True)
        assert (isinstance(result[0], asyncio.CancelledError), rec.calls) == (True, 0)
    finally:
        holder.release()
        await asyncio.gather(task, return_exceptions=True)
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


@pytest.mark.parametrize("question", [False, True], ids=["regular", "question"])
async def test_sync_admission_timeout_releases_reservation(tmp_path: Path, question: bool) -> None:
    bus, rec, _, _ = _make(tmp_path)
    if question:
        bus._delegations["r1"] = _question()
    name = interagent_session_name("worker", -777, 5, "ask")
    holder = bus._reserve("main", name)
    await holder.admit()
    try:
        reply = await bus.send(
            "worker",
            "main",
            "\nquestion\n",
            delegation_id="r1" if question else "",
            chat_id=-777,
            topic_id=5,
            lane="ask",
            send_timeout=0.2,
        )
        assert not reply.success
        assert reply.error == "Timeout after 0s"
        assert bus.gates.pending("main", 12345, name) == 1
    finally:
        holder.release()
    assert rec.calls == 0
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers


@pytest.mark.parametrize("question", [False, True], ids=["regular", "question"])
@pytest.mark.parametrize("contended", [False, True], ids=["solo", "contended"])
async def test_expired_sync_deadline_skips_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, question: bool, contended: bool
) -> None:
    bus, rec, _, _ = _make(tmp_path)
    holder = None
    if contended:
        name = interagent_session_name("worker", -777, 5, "ask")
        holder = bus._reserve("main", name)
        await holder.admit()
    original_admit = Reservation.admit
    admit_calls = 0

    def admit(self: Reservation):
        nonlocal admit_calls
        admit_calls += 1
        return original_admit(self)

    monkeypatch.setattr(Reservation, "admit", admit)
    try:
        reply = await bus.send(
            "worker",
            "main",
            "\nquestion\n",
            chat_id=-777,
            topic_id=5,
            lane="ask",
            ia_turn=question,
            send_timeout=0,
        )
        assert not reply.success
        assert reply.error == "Timeout after 0s"
    finally:
        if holder is not None:
            holder.release()
    assert rec.calls == 0
    assert bus._gates.stats("main") == (0, 0, 0)
    assert not bus._running_handlers
    assert admit_calls == 0
