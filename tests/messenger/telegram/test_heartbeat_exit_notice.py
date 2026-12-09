"""Heartbeat exit notices follow the alert's Telegram delivery route."""

from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from ductor_bot.bus.bus import MessageBus
from ductor_bot.config import AgentConfig
from ductor_bot.heartbeat.models import HeartbeatOutcome, HeartbeatStatus
from ductor_bot.heartbeat.observer import HeartbeatObserver
from ductor_bot.messenger.telegram.app import TelegramBot
from ductor_bot.messenger.telegram.transport import TelegramTransport
from ductor_bot.orchestrator.observers import ObserverManager
from ductor_bot.session.key import SessionKey

NOTICE = (
    "_The CLI exited with code 7 after this answer. The request was not run again; "
    "part of the work may be unfinished._"
)
NOTICE_HTML = (
    "<i>The CLI exited with code 7 after this answer. The request was not run again; "
    "part of the work may be unfinished.</i>"
)
FALLBACK_HTML = (
    "<b>Heartbeat delivery failed</b>\n\nCould not deliver to Chat 42 / Topic 7.\n\n———\nAlert"
)


class HeartbeatEndpoint:
    def __init__(self, failure):
        self.failure = failure
        self.events = []

    async def send_message(self, *, chat_id, text, message_thread_id=None, **kwargs):
        is_notice = text == NOTICE_HTML
        failed = (is_notice and "notice" in self.failure) or (
            not is_notice
            and ("all" in self.failure or ("primary" in self.failure and chat_id == 42))
        )
        self.events.append((chat_id, message_thread_id, text, failed))
        if failed:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=chat_id, text=text), message="injected forbidden"
            )
        return SimpleNamespace(message_id=len(self.events))


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("", [(42, 7, "Alert", False), (42, 7, NOTICE_HTML, False)]),
        (
            "primary",
            [
                (42, 7, "Alert", True),
                (99, None, FALLBACK_HTML, False),
                (99, None, NOTICE_HTML, False),
            ],
        ),
        (
            "all",
            [
                (42, 7, "Alert", True),
                (99, None, FALLBACK_HTML, True),
                (99, None, NOTICE_HTML, False),
            ],
        ),
        ("notice", [(42, 7, "Alert", False), (42, 7, NOTICE_HTML, True)]),
        (
            "primary+notice",
            [
                (42, 7, "Alert", True),
                (99, None, FALLBACK_HTML, False),
                (99, None, NOTICE_HTML, True),
            ],
        ),
    ],
)
async def test_heartbeat_exit_notice_delivery(tmp_path, failure, expected):
    async def run(exit_notice):
        config = AgentConfig(allowed_user_ids=[99, 42])
        key = SessionKey.telegram(42, 7)
        paths = SimpleNamespace(workspace=tmp_path, heartbeat_state_path=tmp_path / "state.json")
        endpoint = HeartbeatEndpoint(failure)
        bot = TelegramBot.__new__(TelegramBot)
        bot._config = config
        bot._orchestrator = SimpleNamespace(paths=paths)
        bot._bot = endpoint
        bus = MessageBus()
        bus.register_transport(TelegramTransport(bot))
        observer = HeartbeatObserver(config)
        manager = ObserverManager(config, paths)
        manager.heartbeat = observer
        manager.wire_to_bus(bus)
        observer._generation[key] = 0
        await observer._process_outcome(
            key,
            "manual",
            HeartbeatOutcome(HeartbeatStatus.ALERT, "Alert", exit_notice=exit_notice),
            0,
            5,
        )
        state = observer._state[key.storage_key]
        assert state.fail_count == 0
        return endpoint.events, state

    baseline, baseline_state = await run("")
    actual, actual_state = await run(NOTICE)
    assert actual == expected
    assert actual[:-1] == baseline
    assert actual_state == baseline_state
