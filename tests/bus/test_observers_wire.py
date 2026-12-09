"""Tests for ObserverManager.wire_to_bus()."""

from __future__ import annotations

import logging
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ductor_bot.bus.bus import MessageBus
from ductor_bot.bus.envelope import Envelope, Origin
from ductor_bot.orchestrator.observers import ObserverManager


def _make_observers() -> ObserverManager:
    """Build an ObserverManager with mocked sub-observers."""
    config = MagicMock()
    paths = MagicMock()
    mgr = ObserverManager(config, paths)
    # Replace heartbeat with a mock that accepts set_result_handler
    mgr.heartbeat = MagicMock()
    return mgr


# ---------------------------------------------------------------------------
# wire_to_bus wiring
# ---------------------------------------------------------------------------


class TestWireToBus:
    def test_heartbeat_handler_wired(self) -> None:
        mgr = _make_observers()
        bus = MessageBus()
        mgr.wire_to_bus(bus)
        mgr.heartbeat.set_result_handler.assert_called_once()

    def test_cron_handler_wired_when_present(self) -> None:
        mgr = _make_observers()
        mgr.cron = MagicMock()
        bus = MessageBus()
        mgr.wire_to_bus(bus)
        mgr.cron.set_result_handler.assert_called_once()

    def test_cron_handler_skipped_when_none(self) -> None:
        mgr = _make_observers()
        mgr.cron = None
        bus = MessageBus()
        mgr.wire_to_bus(bus)  # No error

    def test_background_handler_wired_when_present(self) -> None:
        mgr = _make_observers()
        mgr.background = MagicMock()
        bus = MessageBus()
        mgr.wire_to_bus(bus)
        mgr.background.set_result_handler.assert_called_once()

    def test_background_handler_skipped_when_none(self) -> None:
        mgr = _make_observers()
        mgr.background = None
        bus = MessageBus()
        mgr.wire_to_bus(bus)  # No error

    def test_webhook_handler_wired_when_present(self) -> None:
        mgr = _make_observers()
        mgr.webhook = MagicMock()
        bus = MessageBus()
        mgr.wire_to_bus(bus)
        mgr.webhook.set_result_handler.assert_called_once()

    def test_webhook_handler_skipped_when_none(self) -> None:
        mgr = _make_observers()
        mgr.webhook = None
        bus = MessageBus()
        mgr.wire_to_bus(bus)  # No error

    def test_wake_handler_passed_to_webhook(self) -> None:
        mgr = _make_observers()
        mgr.webhook = MagicMock()
        bus = MessageBus()
        wake = AsyncMock()
        mgr.wire_to_bus(bus, wake_handler=wake)
        mgr.webhook.set_wake_handler.assert_called_once_with(wake)

    def test_wake_handler_not_set_when_none(self) -> None:
        mgr = _make_observers()
        mgr.webhook = MagicMock()
        bus = MessageBus()
        mgr.wire_to_bus(bus, wake_handler=None)
        mgr.webhook.set_wake_handler.assert_not_called()


# ---------------------------------------------------------------------------
# Webhook callback filters wake mode
# ---------------------------------------------------------------------------


class TestWebhookWakeFilter:
    async def test_webhook_callback_skips_wake_mode(self) -> None:
        from ductor_bot.webhook.models import WebhookResult

        mgr = _make_observers()
        mgr.webhook = MagicMock()
        bus = MessageBus()
        transport = AsyncMock()
        transport.transport_name = "tg"
        bus.register_transport(transport)
        mgr.wire_to_bus(bus)

        # Capture the handler passed to webhook.set_result_handler
        handler = mgr.webhook.set_result_handler.call_args[0][0]

        result = WebhookResult(
            hook_id="h1",
            hook_title="Test",
            mode="wake",
            result_text="text",
            status="success",
        )
        await handler(result)
        transport.deliver_broadcast.assert_not_awaited()

    async def test_webhook_callback_submits_cron_task(self) -> None:
        from ductor_bot.webhook.models import WebhookResult

        mgr = _make_observers()
        mgr.webhook = MagicMock()
        bus = MessageBus()
        transport = AsyncMock()
        transport.transport_name = "tg"
        bus.register_transport(transport)
        mgr.wire_to_bus(bus)

        handler = mgr.webhook.set_result_handler.call_args[0][0]

        result = WebhookResult(
            hook_id="h1",
            hook_title="Deploy",
            mode="cron_task",
            result_text="Deployed v3",
            status="success",
        )
        await handler(result)
        transport.deliver_broadcast.assert_awaited_once()
        env = transport.deliver_broadcast.call_args[0][0]
        assert env.origin == Origin.WEBHOOK_CRON


# ---------------------------------------------------------------------------
# Integration: wired callback actually reaches bus
# ---------------------------------------------------------------------------


class TestWireIntegration:
    async def test_heartbeat_callback_submits_to_bus(self) -> None:
        mgr = _make_observers()
        bus = MessageBus()
        transport = AsyncMock()
        transport.transport_name = "tg"
        bus.register_transport(transport)
        mgr.wire_to_bus(bus)

        handler = mgr.heartbeat.set_result_handler.call_args[0][0]
        await handler(99, "Alert text")

        transport.deliver.assert_awaited_once()
        env = transport.deliver.call_args[0][0]
        assert env.origin == Origin.HEARTBEAT
        assert env.chat_id == 99
        assert env.topic_id is None
        assert env.result_text == "Alert text"
        assert env.transport == "tg"

    async def test_heartbeat_callback_submits_topic_id_to_bus(self) -> None:
        mgr = _make_observers()
        bus = MessageBus()
        transport = AsyncMock()
        transport.transport_name = "sl"
        bus.register_transport(transport)
        mgr.wire_to_bus(bus)

        handler = mgr.heartbeat.set_result_handler.call_args[0][0]
        await handler(-1001, "Group alert", 42, "sl")

        transport.deliver.assert_awaited_once()
        env = transport.deliver.call_args[0][0]
        assert env.origin == Origin.HEARTBEAT
        assert env.chat_id == -1001
        assert env.topic_id == 42
        assert env.result_text == "Group alert"
        assert env.transport == "sl"

    async def test_cron_callback_submits_to_bus(self) -> None:
        mgr = _make_observers()
        mgr.cron = MagicMock()
        bus = MessageBus()
        transport = AsyncMock()
        transport.transport_name = "sl"
        bus.register_transport(transport)
        mgr.wire_to_bus(bus)

        handler = mgr.cron.set_result_handler.call_args[0][0]
        await handler("Backup", "Done", "success")

        transport.deliver_broadcast.assert_awaited_once()
        env = transport.deliver_broadcast.call_args[0][0]
        assert env.origin == Origin.CRON
        assert env.metadata["title"] == "Backup"

    async def test_background_callback_submits_to_bus(self) -> None:
        mgr = _make_observers()
        mgr.background = MagicMock()
        bus = MessageBus()
        transport = AsyncMock()
        transport.transport_name = "sl"
        bus.register_transport(transport)
        mgr.wire_to_bus(bus)

        handler = mgr.background.set_result_handler.call_args[0][0]

        bg_result = MagicMock()
        bg_result.chat_id = 42
        bg_result.prompt_preview = "test"
        bg_result.result_text = "done"
        bg_result.status = "success"
        bg_result.message_id = 1
        bg_result.thread_id = 77
        bg_result.transport = "sl"
        bg_result.elapsed_seconds = 5.0
        bg_result.provider = "claude"
        bg_result.model = "sonnet"
        bg_result.session_name = ""
        bg_result.session_id = ""
        bg_result.task_id = "t1"
        await handler(bg_result)

        transport.deliver.assert_awaited_once()
        env = transport.deliver.call_args[0][0]
        assert env.origin == Origin.BACKGROUND
        assert env.chat_id == 42
        assert env.topic_id == 77
        assert env.transport == "sl"


_NOTICE = (
    "_The CLI exited with code 7 after this answer. The request was not run again; "
    "part of the work may be unfinished._"
)


@pytest.mark.parametrize("fallback", [None, 99])
async def test_heartbeat_exit_notice_envelopes(fallback) -> None:
    mgr = _make_observers()
    bus = MessageBus()
    transport = AsyncMock()
    transport.transport_name = "tg"

    async def deliver(env):
        if env.result_text == "Alert" and fallback is not None:
            env.metadata["heartbeat_fallback_chat_id"] = fallback

    transport.deliver.side_effect = deliver
    bus.register_transport(transport)
    mgr.wire_to_bus(bus)
    handler = mgr.heartbeat.set_result_handler.call_args.args[0]
    await handler(42, "Alert", 7, "tg")
    transport.deliver.assert_awaited_once()
    baseline = transport.deliver.await_args.args[0]
    transport.deliver.reset_mock()
    await handler(42, "Alert", 7, "tg", exit_notice=_NOTICE)
    assert transport.deliver.await_count == 2
    alert, notice = [call.args[0] for call in transport.deliver.await_args_list]
    assert replace(alert, created_at=0, envelope_id="") == replace(
        baseline, created_at=0, envelope_id=""
    )
    metadata = {"exit_notice": True}
    if fallback is not None:
        metadata["heartbeat_fallback_chat_id"] = fallback
    assert replace(notice, created_at=0, envelope_id="") == Envelope(
        origin=Origin.HEARTBEAT,
        chat_id=42,
        topic_id=7,
        transport="tg",
        result_text=_NOTICE,
        status="success",
        metadata=metadata,
        created_at=0,
    )


@pytest.mark.parametrize("fail_notice", [False, True])
async def test_heartbeat_exit_notice_submit_failure(fail_notice, caplog) -> None:
    mgr = _make_observers()
    bus = MessageBus()
    mgr.wire_to_bus(bus)
    handler = mgr.heartbeat.set_result_handler.call_args.args[0]
    error = RuntimeError("submit failed")
    bus.submit = AsyncMock(side_effect=[None, error] if fail_notice else [error])
    with caplog.at_level(logging.WARNING):
        if fail_notice:
            await handler(42, "Alert", 7, "tg", exit_notice=_NOTICE)
        else:
            with pytest.raises(RuntimeError) as raised:
                await handler(42, "Alert", 7, "tg", exit_notice=_NOTICE)
            assert raised.value is error
    assert [c.args[0].result_text for c in bus.submit.await_args_list] == (
        ["Alert", _NOTICE] if fail_notice else ["Alert"]
    )
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == (
        ["Exit notice delivery failed"] if fail_notice else []
    )
