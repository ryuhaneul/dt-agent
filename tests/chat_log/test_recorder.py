# ruff: noqa: INP001
"""Record public content while keeping internal prompts and inactive paths isolated."""

from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramNetworkError

from ductor_bot.bus.adapters import from_heartbeat
from ductor_bot.bus.bus import MessageBus
from ductor_bot.bus.envelope import DeliveryMode, Envelope, Origin
from ductor_bot.chat_log.events import EventHub
from ductor_bot.chat_log.history import HistoryStore
from ductor_bot.chat_log.outbox import Outbox
from ductor_bot.chat_log.recorder import (
    HistoryRecorder,
    chat_log_source,
    chat_log_turn,
    received_display_markdown,
)
from ductor_bot.config import AgentConfig
from ductor_bot.heartbeat.models import HeartbeatOutcome, HeartbeatStatus
from ductor_bot.i18n import t
from ductor_bot.messenger.telegram.transport import TelegramTransport
from ductor_bot.orchestrator.core import Orchestrator
from ductor_bot.orchestrator.registry import OrchestratorResult
from ductor_bot.session.key import SessionKey
from ductor_bot.workspace.paths import DuctorPaths


@pytest.fixture
def orch(tmp_path: Path, monkeypatch) -> Orchestrator:
    result = Orchestrator(AgentConfig(), DuctorPaths(ductor_home=tmp_path))
    monkeypatch.setattr(
        result, "_route_message", AsyncMock(return_value=OrchestratorResult(text="reply"))
    )
    monkeypatch.setattr(result._observers.heartbeat, "notify_activity", MagicMock())
    return result


def storage(orch: Orchestrator):
    hub = EventHub()
    store = HistoryStore(orch.paths.chat_log_dir / "history", hub)
    recorder = HistoryRecorder(store, hub, allowed_user_ids=[123, 456])
    return store, hub, recorder


def events(queue):
    return [queue.get_nowait() for _ in range(queue.qsize())]


async def test_uninstalled_and_removed_recorder_leave_no_chat_files(orch: Orchestrator) -> None:
    with patch.object(HistoryStore, "append", new_callable=AsyncMock) as append:
        result = await orch.handle_message(SessionKey.telegram(1), "hello")
        assert result.text == "reply"
        append.assert_not_awaited()
        _, _, recorder = storage(orch)
        orch.set_history_recorder(recorder)
        orch.set_history_recorder(None)
        await orch.handle_message(SessionKey.telegram(1), "hello again")
        append.assert_not_awaited()
    assert not orch.paths.chat_log_dir.exists()
    assert not orch.paths.webchat_dir.exists()


@pytest.mark.parametrize(
    ("source", "override", "expected"),
    [(None, None, "telegram"), (None, "api", "api"), ("web", "api", "web")],
)
async def test_conversation_sources_ids_and_events(
    orch: Orchestrator, source, override, expected
) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    source_token = chat_log_source.set(source)
    display_token = received_display_markdown.set("`hello`")
    turn_token = chat_log_turn.set(
        {"turn_id": "turn", "user_entry_id": "123456abcdef", "reply_entry_id": "abcdef123456"}
    )
    try:
        await orch.handle_message_streaming(
            SessionKey.telegram(-123, 7), "hello", request_transport=override
        )
        assert received_display_markdown.get() is None
        route_message = orch._route_message
        assert isinstance(route_message, AsyncMock)
        assert route_message.call_args.args[0].text == "hello"
    finally:
        received_display_markdown.reset(display_token)
        chat_log_turn.reset(turn_token)
        chat_log_source.reset(source_token)
    rows = await store.read("-123.7")
    assert [(row.role, row.source, row.text) for row in rows] == [
        ("user", expected, "hello"),
        ("bot", expected, "reply"),
    ]
    if expected == "web":
        assert [row.id for row in rows] == ["123456abcdef", "abcdef123456"]
        assert [row.turn_id for row in rows] == ["turn", "turn"]
        assert rows[1].status == "ok"
    else:
        assert all(row.turn_id is None and row.status is None for row in rows)
    recorded = events(queue)
    event_types = ["busy", "entry", "entry", "busy"]
    metadata = await store.metadata("-123.7")
    if expected == "telegram":
        event_types.insert(2, "entry_meta")
        assert metadata[rows[0].id]["display_markdown"] == "`hello`"
    else:
        assert metadata == {}
    assert [event["type"] for event in recorded] == event_types
    assert recorded[0] == {"type": "busy", "tid": "-123.7", "busy": True, "source": expected}
    assert recorded[-1] == {**recorded[0], "busy": False}


async def test_non_telegram_key_is_ignored(orch: Orchestrator) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    await orch.handle_message(SessionKey.matrix(1), "private input")
    assert not store.directory.exists()
    assert queue.empty()


async def test_internal_memory_prompt_hidden_but_reply_and_busy_retained(
    orch: Orchestrator,
) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    await orch.handle_message(
        SessionKey.telegram(1), "INTERNAL_MEMORY_PROMPT", counts_as_activity=False
    )
    assert [(row.role, row.text) for row in await store.read("1")] == [("bot", "reply")]
    assert [event["type"] for event in events(queue)] == ["busy", "entry", "busy"]
    orch._observers.heartbeat.notify_activity.assert_not_called()


@pytest.mark.parametrize("error", [ValueError("route failed"), asyncio.CancelledError()])
async def test_error_and_cancel_always_finish_busy(orch: Orchestrator, error) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    orch._route_message.side_effect = error
    token = chat_log_source.set("web")
    try:
        if isinstance(error, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await orch.handle_message(SessionKey.telegram(1), "hello")
        else:
            result = await orch.handle_message(SessionKey.telegram(1), "hello")
            assert result.text
            assert (await store.read("1"))[-1].status == "error"
    finally:
        chat_log_source.reset(token)
    assert events(queue)[-1]["busy"] is False
    if isinstance(error, asyncio.CancelledError):
        assert [row.role for row in await store.read("1")] == ["user"]


@pytest.mark.parametrize("topic_abort", [False, True])
async def test_web_aborted_status_uses_process_flags(orch: Orchestrator, topic_abort) -> None:
    store, _, recorder = storage(orch)
    orch.set_history_recorder(recorder)

    async def route(_dispatch):
        if topic_abort:
            orch._process_registry._aborted_topics.add((1, 2))
        else:
            orch._process_registry._aborted.add(1)
        return OrchestratorResult(text="partial reply")

    orch._route_message.side_effect = route
    token = chat_log_source.set("web")
    try:
        await orch.handle_message(SessionKey.telegram(1, 2), "hello")
    finally:
        chat_log_source.reset(token)
    assert (await store.read("1.2"))[-1].status == "aborted"


async def test_empty_reply_is_not_appended(orch: Orchestrator) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    orch._route_message.return_value = OrchestratorResult(text="")
    await orch.handle_message(SessionKey.telegram(1), "hello")
    assert [row.role for row in await store.read("1")] == ["user"]
    assert events(queue)[-1]["busy"] is False


async def test_disk_failures_do_not_replace_reply_and_busy_finishes(
    orch: Orchestrator, caplog
) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    expected = orch._route_message.return_value
    with patch.object(
        store, "append", new_callable=AsyncMock, side_effect=OSError("disk unavailable")
    ) as append:
        result = await orch.handle_message(SessionKey.telegram(1), "hello")
    assert result is expected
    assert append.await_count == 2
    assert [event["busy"] for event in events(queue)] == [True, False]
    assert "History begin failed: session=tg:1" in caplog.text
    assert "History finish failed: session=tg:1" in caplog.text


async def test_finish_failure_does_not_replace_uncaught_exception(orch: Orchestrator) -> None:
    _, _, recorder = storage(orch)
    orch.set_history_recorder(recorder)
    original = LookupError("uncaught route failure")
    orch._route_message.side_effect = original
    with (
        patch.object(
            recorder, "finish", new_callable=AsyncMock, side_effect=OSError("disk unavailable")
        ),
        pytest.raises(LookupError) as caught,
    ):
        await orch.handle_message(SessionKey.telegram(1), "hello")
    assert caught.value is original


@pytest.mark.parametrize(
    ("origin", "kind"),
    [
        (Origin.HEARTBEAT, "heartbeat"),
        (Origin.INTERAGENT, "interagent"),
        (Origin.CRON, "cron"),
        (Origin.WEBHOOK_WAKE, "webhook"),
        (Origin.WEBHOOK_CRON, "webhook"),
        (Origin.BACKGROUND, "background"),
    ],
)
async def test_bus_origin_mapping_and_internal_prompt_exclusion(
    orch: Orchestrator, origin, kind
) -> None:
    store, _, recorder = storage(orch)
    body = "visible result"
    if origin == Origin.CRON:
        body += "\nMessage sent successfully. Delivered to Telegram."
    envelope = Envelope(
        origin=origin,
        chat_id=1,
        topic_id=2,
        prompt="FORBIDDEN_INJECTION_PAYLOAD",
        result_text=body,
        status="success",
        is_error=origin == Origin.INTERAGENT,
        metadata={"title": "Job title", "chat_log_entry_id": "123456abcdef"},
    )
    await recorder.on_delivered(envelope)
    rows = await store.read("1.2")
    assert len(rows) == 1
    assert (rows[0].role, rows[0].source, rows[0].kind) == ("event", "system", kind)
    assert (rows[0].text, rows[0].title, rows[0].id) == (
        "visible result",
        "Job title",
        "123456abcdef",
    )
    assert rows[0].status == ("error" if origin == Origin.INTERAGENT else "success")
    assert "FORBIDDEN_INJECTION_PAYLOAD" not in (store.directory / "tg_1_2.jsonl").read_text()


@pytest.mark.parametrize(
    ("status", "inject", "expected"),
    [("done", True, "visible reply"), ("cancelled", False, ""), ("failed", False, "")],
)
async def test_task_result_only_records_injected_response(
    orch: Orchestrator, status, inject, expected
) -> None:
    store, _, recorder = storage(orch)
    envelope = Envelope(
        origin=Origin.TASK_RESULT,
        chat_id=1,
        prompt="FORBIDDEN_TASK_INJECTION",
        result_text="visible reply",
        status=status,
        needs_injection=inject,
        metadata={"name": "Task name"},
    )
    await recorder.on_delivered(envelope)
    row = (await store.read("1"))[0]
    assert (row.role, row.kind, row.text, row.title, row.status) == (
        "event",
        "task_result",
        expected,
        "Task name",
        status,
    )
    assert "FORBIDDEN_TASK_INJECTION" not in (store.directory / "tg_1.jsonl").read_text()


@pytest.mark.parametrize("failure_part", [None, "question", "answer"])
async def test_question_and_reply_order_and_outbox_join(orch: Orchestrator, failure_part) -> None:
    store, _, recorder = storage(orch)
    outbox = Outbox(orch.paths.chat_log_dir / "outbox")
    bot = MagicMock()
    bot._orch = orch
    bot.file_roots.return_value = [orch.paths.ductor_home]
    sent = SimpleNamespace(message_id=1)
    error = TelegramNetworkError(MagicMock(), "Synthetic network outage")
    bot.bot_instance.send_message = AsyncMock(
        side_effect={None: [sent, sent], "question": [error], "answer": [sent, error]}[failure_part]
    )
    transport = TelegramTransport(bot)
    transport.set_outbox(outbox)
    bus = MessageBus()
    bus.register_transport(transport)
    bus.set_delivery_observer(recorder.on_delivered)
    envelope = Envelope(
        origin=Origin.TASK_QUESTION,
        chat_id=1,
        prompt="Visible question?",
        result_text="Visible answer.",
        status="waiting",
        metadata={"task_id": "task-example"},
    )
    await bus.submit(envelope)
    rows = await store.read("1")
    assert [(row.seq, row.role, row.text, row.kind, row.title) for row in rows] == [
        (1, "event", "Visible question?", "task_question", "task-example"),
        (2, "bot", "Visible answer.", "task_question", "task-example"),
    ]
    assert rows[0].id != rows[1].id
    items = await outbox.pending()
    expected = rows if failure_part == "question" else rows[1:] if failure_part else []
    assert [item.history_id for item in items] == [row.id for row in expected]
    for row in expected:
        assert await outbox.mirror_state(row.id) == "pending"
    # Exercise the actual browser merge, which previously replaced the question with its answer.
    code = """
const fs = require('fs');
const src = fs.readFileSync('ductor_bot/webchat/web/static/js/chat.js', 'utf8');
const start = src.indexOf('export function mergeEntries(');
const end = src.indexOf('function sorted(', start);
eval(src.slice(start, end).replace('export ', ''));
const incoming = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(mergeEntries(new Map(), incoming)));
"""
    result = await asyncio.to_thread(
        subprocess.run,
        ["node", "-e", code],
        input=json.dumps([asdict(row) for row in rows]),
        text=True,
        capture_output=True,
        check=True,
    )
    merged = json.loads(result.stdout)
    assert [row["role"] for row in merged] == ["event", "bot"]


async def test_broadcast_records_once_for_first_allowed_user(orch: Orchestrator) -> None:
    store, _, recorder = storage(orch)
    await recorder.on_delivered(
        Envelope(
            origin=Origin.CRON,
            chat_id=0,
            topic_id=7,
            delivery=DeliveryMode.BROADCAST,
            result_text="Visible report",
            status="success",
        )
    )
    assert store.tids() == ["123"]
    assert await store.count("123") == 1


@pytest.mark.parametrize(
    ("transport", "origin"),
    [("mx", Origin.CRON), ("api", Origin.BACKGROUND), ("tg", Origin.USER), ("tg", Origin.API)],
)
async def test_non_telegram_and_non_bus_origins_are_ignored(
    orch: Orchestrator, transport, origin
) -> None:
    store, _, recorder = storage(orch)
    await recorder.on_delivered(
        Envelope(origin=origin, chat_id=1, transport=transport, result_text="ignored")
    )
    assert not store.directory.exists()


async def test_bus_observer_does_not_record_generated_transport_fallback(
    orch: Orchestrator,
) -> None:
    store, _, recorder = storage(orch)
    transport = MagicMock(transport_name="tg")
    transport.deliver_broadcast = AsyncMock()
    bus = MessageBus()
    bus.register_transport(transport)
    bus.set_delivery_observer(recorder.on_delivered)
    await bus.submit(
        Envelope(origin=Origin.CRON, chat_id=1, transport="mx", result_text="other transport")
    )
    transport.deliver_broadcast.assert_awaited_once()
    assert not store.directory.exists()


async def test_bus_history_records_only_successful_interagent_delivery(
    orch: Orchestrator,
) -> None:
    store, _, recorder = storage(orch)
    bus = MessageBus()
    transport = MagicMock(transport_name="tg")
    transport.deliver = AsyncMock(side_effect=[OSError("synthetic failure")] * 2 + [None])
    bus.register_transport(transport)
    bus.set_delivery_observer(recorder.on_delivered)

    for delivered in (False, False, True):
        result = await bus.submit(
            Envelope(
                origin=Origin.INTERAGENT,
                chat_id=1,
                topic_id=7,
                injected=True,
                result_text="Completed report",
            )
        )
        assert result.delivered is delivered
        assert [row.text for row in await store.read("1.7")] == (
            ["Completed report"] if delivered else []
        )


async def test_interagent_body_is_recorded_when_attachment_permanently_fails(
    orch: Orchestrator,
) -> None:
    store, _, recorder = storage(orch)
    bot = MagicMock()
    bot.file_roots.return_value = [orch.paths.ductor_home]
    bot.bot_instance.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    bot.bot_instance.send_document = AsyncMock()
    bus = MessageBus()
    bus.register_transport(TelegramTransport(bot))
    bus.set_delivery_observer(recorder.on_delivered)
    report = f"Completed report\n<file:{orch.paths.ductor_home / 'missing.txt'}>"
    task_id = "abc000000095"

    outcome = await bus.submit(
        Envelope(
            Origin.INTERAGENT, 123, injected=True, result_text=report,
            metadata={"ia_task_id": task_id},
        )
    )

    assert not outcome.delivered
    assert outcome.delivery_failure == "permanent"
    assert outcome.delivered_chunks == 1
    bot.bot_instance.send_message.assert_awaited_once()
    bot.bot_instance.send_document.assert_not_awaited()
    await bus.notify_interagent_delivery_failed(task_id)
    assert [row.text for row in await store.read("123")] == [
        report,
        t("notice.ia_delivery_failed"),
    ]


async def test_heartbeat_ack_path_never_calls_bus_or_history(orch: Orchestrator) -> None:
    store, _, recorder = storage(orch)
    bus = MessageBus()
    bus.set_delivery_observer(recorder.on_delivered)
    orch.wire_observers_to_bus(bus)
    observer = orch._observers.heartbeat
    orch.config.allowed_user_ids = [1]
    handler = AsyncMock(return_value=HeartbeatOutcome(HeartbeatStatus.ACK))
    observer.set_heartbeat_handler(handler)
    with patch.object(bus, "submit", wraps=bus.submit) as submit:
        await observer._run_for_chat(1)
    await observer.stop()
    handler.assert_awaited_once()
    submit.assert_not_awaited()
    assert not store.directory.exists()
    await recorder.on_delivered(from_heartbeat(1, "visible alert"))
    assert (await store.read("1"))[0].kind == "heartbeat"


async def test_cancel_during_begin_still_finishes_busy(orch: Orchestrator) -> None:
    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    with (
        patch.object(store, "append", new_callable=AsyncMock, side_effect=asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        await orch.handle_message(SessionKey.telegram(1), "hello")
    assert [event["busy"] for event in events(queue)] == [True, False]
    orch._route_message.assert_not_awaited()


@pytest.mark.parametrize("mode", ["plain", "append", "edit"])
async def test_recorded_reply_links_actual_keyboard_message(orch, monkeypatch, mode):
    from ductor_bot.config import StreamingConfig
    from ductor_bot.messenger.telegram.message_dispatch import (
        NonStreamingDispatch,
        StreamingDispatch,
        run_non_streaming_message,
        run_streaming_message,
    )

    store, _, recorder = storage(orch)
    orch.set_history_recorder(recorder)
    result = OrchestratorResult(text="Answer [button:Yes]")

    async def route(dispatch):
        if dispatch.on_text_delta:
            await dispatch.on_text_delta("Answer")
        return result

    monkeypatch.setattr(orch, "_route_message", route)
    bot = MagicMock()
    bot.send_message = AsyncMock(
        side_effect=[
            SimpleNamespace(message_id=i, text="parsed", html_text="<b>Actual bubble</b>")
            for i in range(10, 30)
        ]
    )
    bot.edit_message_reply_markup = AsyncMock()
    bot.edit_message_text = AsyncMock(
        return_value=SimpleNamespace(text="parsed", html_text="<b>Actual bubble</b>")
    )
    bot.send_chat_action = AsyncMock()
    message = MagicMock()
    message.message_id = 1
    message.answer = AsyncMock(
        return_value=SimpleNamespace(message_id=5, text="parsed", html_text="<b>Actual bubble</b>")
    )
    key = SessionKey.telegram(1, 7)
    if mode == "plain":
        await run_non_streaming_message(
            NonStreamingDispatch(bot, orch, key, "hello", None, thread_id=7)
        )
    else:
        await run_streaming_message(
            StreamingDispatch(
                bot,
                orch,
                message,
                key,
                "hello",
                StreamingConfig(append_mode=mode == "append", edit_interval_seconds=0),
                None,
                thread_id=7,
            )
        )
    reply = (await store.read("1.7"))[-1]
    metadata = (await store.metadata("1.7"))[reply.id]
    assert (
        metadata["telegram_message_id"]
        == bot.edit_message_reply_markup.call_args.kwargs["message_id"]
    )
    assert metadata["buttons"] == [[{"text": "Yes", "callback_data": "Yes"}]]
    assert metadata["telegram_html_text"] == "<b>Actual bubble</b>"
    assert result._chat_log_entry_id == reply.id
    assert "_chat_log_entry_id" not in result.model_dump()


@pytest.mark.parametrize("session", ["", "worker"])
async def test_background_history_preserves_optional_session_destination(orch, session):
    store, _, recorder = storage(orch)
    await recorder.on_delivered(
        Envelope(Origin.BACKGROUND, 123, session_name=session, result_text="Pick [button:Yes]")
    )
    entry = (await store.read("123"))[-1]
    data = (await store.metadata("123"))[entry.id]["buttons"][0][0]["callback_data"]
    assert data == ("ns:worker:Yes" if session else "Yes")


async def test_late_keyboard_observer_does_not_recreate_deleted_history(orch):
    from ductor_bot.messenger.telegram.buttons import extract_buttons
    from ductor_bot.messenger.telegram.message_dispatch import (
        NonStreamingDispatch,
        _keyboard_observer,
    )

    store, _, recorder = storage(orch)
    orch.set_history_recorder(recorder)
    result = OrchestratorResult(text="[button:Yes]")
    dispatch = SimpleNamespace(key=SessionKey.telegram(1), transport_override=None)
    await recorder.finish(dispatch, result)
    observer = _keyboard_observer(
        NonStreamingDispatch(MagicMock(), orch, dispatch.key, "", None), result
    )
    assert observer is not None
    recorder.blocked.add("1")
    await store.delete("1")
    _, markup = extract_buttons(result.text)
    await observer(42, markup)
    assert not store._metadata_path("1").exists()


async def test_command_sync_recorder_preserves_selector_grid(orch):
    from ductor_bot.orchestrator.selectors.models import Button, ButtonGrid

    store, _, recorder = storage(orch)
    orch.set_history_recorder(recorder)
    result = OrchestratorResult(
        text="Choose", buttons=ButtonGrid([[Button("Claude", "ms:p:claude")]])
    )
    orch._route_message.return_value = result
    await orch.handle_message(SessionKey.telegram(123, 7), "/model")
    reply = (await store.read("123.7"))[-1]
    assert (await store.metadata("123.7"))[reply.id]["buttons"] == [
        [{"text": "Claude", "callback_data": "ms:p:claude"}]
    ]


_EXIT_NOTICE = (
    "_The CLI exited with code 7 after this answer. The request was not run again; "
    "part of the work may be unfinished._"
)


@pytest.mark.parametrize("answer", ["ANSWER", "ANSWER\n\n[button:A] [button:B]"])
async def test_finish_records_exit_notice_separately(orch, answer):
    store, _, recorder = storage(orch)

    async def record(topic_id, exit_notice):
        dispatch = SimpleNamespace(
            key=SessionKey.telegram(123, topic_id),
            transport_override=None,
            text="hello",
            counts_as_activity=True,
        )
        result = OrchestratorResult(text=answer, exit_notice=exit_notice)
        await recorder.begin(dispatch)
        await recorder.finish(dispatch, result)
        rows = await store.read(f"123.{topic_id}")
        metadata = await store.metadata(f"123.{topic_id}", include_activity=True)
        return [row for row in rows if row.role == "bot"], metadata, result

    baseline, baseline_meta, _ = await record(1, "")
    actual, actual_meta, result = await record(2, _EXIT_NOTICE)
    assert len(baseline) == 1
    assert len(actual) == 2
    first, notice = actual
    from dataclasses import replace

    assert replace(first, id=baseline[0].id, ts=baseline[0].ts) == baseline[0]
    assert actual_meta.get(first.id) == baseline_meta.get(baseline[0].id)
    assert actual_meta.get(notice.id) is None
    assert notice.text == _EXIT_NOTICE
    assert notice.source == "telegram"
    assert notice.turn_id is None
    assert notice.status is None
    assert result._exit_notice_entry_id == notice.id


@pytest.mark.parametrize("status", ["ok", "error", "aborted"])
async def test_finish_web_exit_notice_status(orch, status):
    store, _, recorder = storage(orch)
    dispatch = SimpleNamespace(
        key=SessionKey.telegram(123, 7),
        transport_override="api",
        text="hello",
        counts_as_activity=True,
    )
    result = OrchestratorResult(text="ANSWER", exit_notice=_EXIT_NOTICE)
    source = chat_log_source.set("web")
    turn = chat_log_turn.set(
        {"turn_id": "turn", "user_entry_id": "123456abcdef", "reply_entry_id": "abcdef123456"}
    )
    try:
        await recorder.begin(dispatch)
        await recorder.finish(dispatch, result, status=status)
    finally:
        chat_log_turn.reset(turn)
        chat_log_source.reset(source)
    rows = await store.read("123.7")
    assert [(row.role, row.text, row.status, row.turn_id) for row in rows] == [
        ("user", "hello", None, "turn"),
        ("bot", "ANSWER", status, "turn"),
        ("bot", _EXIT_NOTICE, status, None),
    ]
    assert result._exit_notice_entry_id == rows[-1].id
    assert await store.metadata("123.7", include_activity=True) == {}


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("with_buttons", [False, True])
async def test_finish_records_full_text_and_final_buttons(orch, full, with_buttons):
    from ductor_bot.messenger.telegram.buttons import extract_button_rows

    store, hub, recorder = storage(orch)
    queue = hub.subscribe()
    orch.set_history_recorder(recorder)
    text = "Final." + (" [button:New]" if with_buttons else "")
    full_text = "Before <file:A>\n\n" + text if full else ""
    result = OrchestratorResult(text=text, full_text=full_text)
    orch._route_message.return_value = result
    await orch.handle_message_streaming(SessionKey.telegram(123, 7), "hello")
    tid = "123.7"
    reply = (await store.read(tid))[-1]
    final_text, buttons = extract_button_rows(text)
    assert reply.text == ("Before <file:A>\n\n" if full else "") + final_text
    assert result.text == text
    assert result._chat_log_entry_id == reply.id
    expected = {"buttons": buttons} if buttons is not None else {}
    assert (await store.metadata(tid)).get(reply.id, {}) == expected
    assert (await store.metadata(tid, include_activity=True)).get(reply.id, {}) == expected
    internal = store._read_metadata(store._metadata_path(tid)).get(reply.id, {})
    assert internal == ({"final_text": final_text, **expected} if full else expected)
    reply_event = next(
        event["entry"]
        for event in events(queue)
        if event["type"] == "entry" and event["entry"]["role"] == "bot"
    )
    assert reply_event["text"] == reply.text
    assert reply_event.get("buttons") == buttons
    assert "final_text" not in reply_event
