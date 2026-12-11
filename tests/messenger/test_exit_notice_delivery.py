"""Exercise separate exit notice delivery through real messenger reply paths."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ductor_bot.bus.bus import MessageBus
from ductor_bot.bus.lock_pool import LockPool
from ductor_bot.config import AgentConfig, StreamingConfig
from ductor_bot.messenger.matrix.bot import MatrixBot
from ductor_bot.messenger.matrix.buttons import ButtonTracker
from ductor_bot.messenger.matrix.id_map import MatrixIdMap
from ductor_bot.messenger.slack.bot import SlackBot
from ductor_bot.messenger.telegram.app import TelegramBot
from ductor_bot.messenger.telegram.handlers import handle_command
from ductor_bot.messenger.telegram.memory_lint_report import MemoryLintReporter
from ductor_bot.messenger.telegram.message_dispatch import (
    NonStreamingDispatch,
    StreamingDispatch,
    run_non_streaming_message,
    run_streaming_message,
)
from ductor_bot.messenger.telegram.middleware import SequentialMiddleware
from ductor_bot.messenger.telegram.transport import TelegramTransport
from ductor_bot.orchestrator.core import Orchestrator
from ductor_bot.session.key import SessionKey
from ductor_bot.workspace.paths import DuctorPaths

CORE_NOTICE = (
    "The CLI exited with code 7 after this answer. The request was not run again; "
    "part of the work may be unfinished."
)
NOTICE = (
    "_The CLI exited with code 7 after this answer. The request was not run again; "
    "part of the work may be unfinished._"
)
NOTICE_HTML = "<i>" + CORE_NOTICE + "</i>"
ANSWER = "Answer"
PATHS = (
    "tg-non",
    "tg-append",
    "tg-edit",
    "tg-command",
    "tg-named",
    "tg-webhook",
    "tg-lint-dm",
    "tg-lint-topic",
    "mx-non",
    "mx-stream",
    "mx-command",
    "mx-button",
    "mx-named",
    "sl-non",
    "sl-stream",
    "sl-fallback",
    "sl-command",
)
PHASE_PATHS = ("tg-non", "tg-append", "tg-edit")


def is_notice(event):
    api, data, _ = event
    if api == "room_send":
        return data["content"] == {
            "msgtype": "m.text",
            "body": CORE_NOTICE,
            "format": "org.matrix.custom.html",
            "formatted_body": "<em>" + CORE_NOTICE + "</em><br>",
        }
    if api == "send_message":
        return data["text"] == NOTICE_HTML and data.get("reply_markup") is None
    if api == "chat_postMessage":
        return data["text"] == NOTICE and data.get("blocks") is None
    return False


def target(event):
    api, data, _ = event
    if api in ("send_message", "edit_message_text"):
        return data["chat_id"], data.get("message_thread_id")
    if api == "room_send":
        return (data["room_id"],)
    return data["channel"], data.get("thread_ts")


class Endpoint:
    """Record all network calls, including a failed attempt."""

    def __init__(self, failure, fallback=False):
        self.events = []
        self.failure = failure
        self.fallback = fallback
        self.messages = {}
        self.count = 0

    def record(self, api, **data):
        data = deepcopy(data)
        if api == "send_message" and re.fullmatch(r"✓ Done · \d+\.\d+s", data["text"]):
            # Only the measured completion time varies between identical turns.
            data["text"] = re.sub(r"\d+\.\d+s", "0.0s", data["text"])
        event = (api, data, False)
        notice = is_notice(event)
        answer = (
            api in ("send_message", "room_send", "chat_postMessage", "stream.stop") and not notice
        )
        fault = (
            (self.failure == "notice" and notice)
            or (self.failure in ("answer", "cancel") and answer)
            or (self.fallback and api == "chat_stream")
        )
        self.events.append((api, data, fault))
        if fault:
            if self.failure == "cancel" and answer:
                raise asyncio.CancelledError("answer cancelled")
            if self.fallback and api == "chat_stream":
                raise RuntimeError("native start unavailable")
            raise RuntimeError("notice failed" if notice else "answer failed")
        return len(self.events)

    async def send_message(self, chat_id, text, **kwargs):
        self.record("send_message", chat_id=chat_id, text=text, **kwargs)
        self.count += 1
        self.messages[self.count] = text
        return SimpleNamespace(message_id=self.count, html_text=text)

    async def edit_message_text(self, text, **kwargs):
        self.record("edit_message_text", text=text, **kwargs)
        mid = kwargs["message_id"]
        self.messages[mid] = text
        return SimpleNamespace(message_id=mid, html_text=text)

    async def edit_message_reply_markup(self, **kwargs):
        self.record("edit_message_reply_markup", **kwargs)
        mid = kwargs["message_id"]
        return SimpleNamespace(message_id=mid, html_text=self.messages[mid])

    async def send_chat_action(self, **kwargs):
        self.record("send_chat_action", **kwargs)

    async def delete_message(self, **kwargs):
        self.record("delete_message", **kwargs)
        return True

    async def get_me(self):
        self.record("get_me")
        return SimpleNamespace(has_topics_enabled=True)

    async def create_forum_topic(self, chat_id, name):
        n = self.record("create_forum_topic", chat_id=chat_id, name=name)
        return SimpleNamespace(message_thread_id=n + 100)

    async def room_send(self, room_id, message_type, content):
        n = self.record("room_send", room_id=room_id, message_type=message_type, content=content)
        return SimpleNamespace(event_id=f"$event{n}")

    async def room_typing(self, room_id, **kwargs):
        self.record("room_typing", room_id=room_id, **kwargs)

    async def chat_postMessage(self, **kwargs):
        n = self.record("chat_postMessage", **kwargs)
        return {"ok": True, "ts": f"1.{n}"}

    async def chat_stream(self, **kwargs):
        self.record("chat_stream", **kwargs)
        endpoint = self

        class Stream:
            async def append(self, **data):
                endpoint.record(
                    "stream.append",
                    channel=kwargs["channel"],
                    thread_ts=kwargs["thread_ts"],
                    **data,
                )

            async def stop(self, **data):
                endpoint.record(
                    "stream.stop", channel=kwargs["channel"], thread_ts=kwargs["thread_ts"], **data
                )

        return Stream()


class Phase:
    def __init__(self, endpoint):
        self.endpoint = endpoint

    @contextmanager
    def sending(self):
        self.endpoint.record("phase_enter")
        try:
            yield
        finally:
            self.endpoint.record("phase_exit")


async def run_turn(root, path, exit_notice, failure="none"):
    root.mkdir()
    config = AgentConfig(allowed_user_ids=[42], language="en")
    config.streaming.enabled = True
    config.scene.technical_footer = False
    paths = DuctorPaths(ductor_home=root)
    orch = Orchestrator(config, paths, lock_pool=LockPool())
    endpoint = Endpoint(failure, fallback=path == "sl-fallback")
    # A plain result double: these tests exercise delivery, not the result model.
    result = SimpleNamespace(
        text=ANSWER,
        full_text="",
        exit_notice=exit_notice,
        stream_fallback=False,
        error_reply=False,
        model_name=None,
        buttons=None,
        _chat_log_entry_id=None,
        _exit_notice_entry_id=None,
    )

    async def streaming(*args, **kwargs):
        # Exercise the real stream editor. For Telegram the small delta is flushed
        # in the reply phase, not before the result is received.
        await kwargs["on_text_delta"](ANSWER)
        return result

    orch.handle_message = AsyncMock(return_value=result)
    orch.handle_message_streaming = AsyncMock(side_effect=streaming)
    named = AsyncMock(return_value=result)
    returned = None
    raised = None
    with patch("ductor_bot.orchestrator.flows.named_session_streaming", named):
        try:
            if path.startswith("tg-"):
                returned = await run_telegram(path, orch, config, endpoint)
            elif path.startswith("mx-"):
                returned = await run_matrix(root, path, orch, config, endpoint)
            else:
                returned = await run_slack(path, orch, config, endpoint)
        except (RuntimeError, asyncio.CancelledError) as error:
            raised = type(error), str(error)
    assert (
        orch.handle_message.await_count
        + orch.handle_message_streaming.await_count
        + named.await_count
    ) == 1
    return endpoint.events, returned, raised


async def run_telegram(path, orch, config, endpoint):
    key = SessionKey.telegram(42, 7)
    bot = TelegramBot.__new__(TelegramBot)
    bot._orchestrator = orch
    bot._config = config
    bot._bot = endpoint
    bot._lock_pool = orch._lock_pool
    bot._sequential = SequentialMiddleware(bot._lock_pool)
    bot._bus = MessageBus(bot._lock_pool)
    bot._telegram_transport = TelegramTransport(bot)
    bot._bus.register_transport(bot._telegram_transport)
    msg = SimpleNamespace(
        text="/status extra",
        chat=SimpleNamespace(id=42),
        message_id=55,
        is_topic_message=True,
        message_thread_id=7,
    )

    async def answer(text, **kwargs):
        return await endpoint.send_message(42, text, message_thread_id=7, **kwargs)

    msg.answer = answer
    if path == "tg-command":
        return await handle_command(orch, endpoint, msg)
    if path == "tg-named":
        return await bot._handle_ns_callback(key, "ns:worker:hello", thread_id=7)
    if path == "tg-webhook":
        return await bot._handle_webhook_wake(42, "hello")
    if path.startswith("tg-lint"):
        config.memory_lint.report = "topic" if path.endswith("topic") else "dm"
        return await MemoryLintReporter(bot).report("hello")
    common = dict(
        bot=endpoint,
        orchestrator=orch,
        message=msg,
        key=key,
        text="hello",
        allowed_roots=[orch.paths.ductor_home],
        thread_id=7,
        reply_phase=Phase(endpoint),
    )
    if path == "tg-non":
        return await run_non_streaming_message(NonStreamingDispatch(**common))
    return await run_streaming_message(
        StreamingDispatch(
            **common,
            streaming_cfg=StreamingConfig(append_mode=path == "tg-append", min_chars=100),
        )
    )


async def run_matrix(root, path, orch, config, endpoint):
    bot = MatrixBot.__new__(MatrixBot)
    bot._orchestrator, bot._config, bot._client = orch, config, endpoint
    bot._button_tracker, bot._sent_event_ids = ButtonTracker(), []
    bot._id_map = MatrixIdMap(root)
    room = "!room"
    key = SessionKey.matrix(bot._id_map.room_to_int(room))
    if path == "mx-command":
        return await bot._cmd_orchestrator(text="/status extra", room_id=room, key=key, event=None)
    if path == "mx-button":
        return await bot._handle_button_callback(room, "$old", "hello")
    if path == "mx-named":
        return await bot._handle_ns_callback(room, key, "ns:worker:hello")
    method = bot._run_streaming if path == "mx-stream" else bot._run_non_streaming
    return await method(key, "hello", room, None)


async def run_slack(path, orch, config, endpoint):
    bot = SlackBot.__new__(SlackBot)
    bot._orchestrator, bot._config = orch, config
    bot._app = SimpleNamespace(client=endpoint)
    bot._team_id = ""
    key = SessionKey.for_transport("sl", 42)
    if path == "sl-command":
        return await bot._cmd_orchestrator(
            text="/status extra", channel_id="C1", key=key, thread_ts="1.0"
        )
    method = bot._run_non_streaming if path == "sl-non" else bot._run_streaming
    return await method(key, "hello", "C1", "1.0")


def assert_separate(baseline, actual, *, failed=False):
    notices = [event for event in actual if is_notice(event)]
    assert len(notices) == 1
    notice = notices[0]
    assert notice[2] is failed
    assert [event for event in actual if not is_notice(event)] == baseline
    delivery_apis = {
        "send_message",
        "room_send",
        "chat_postMessage",
        "stream.stop",
        "edit_message_text",
    }
    deliveries = [event for event in actual if event[0] in delivery_apis]
    assert deliveries[-1] == notice
    assert target(notice) == target(deliveries[-2])
    return notice


@pytest.mark.parametrize("path", PATHS)
async def test_exit_notice_after_answer(tmp_path, path):
    baseline, returned, raised = await run_turn(tmp_path / "base", path, "")
    actual, actual_return, actual_raised = await run_turn(tmp_path / "notice", path, NOTICE)
    assert raised is None
    assert (actual_return, actual_raised) == (returned, raised)
    assert_separate(baseline, actual)


@pytest.mark.parametrize("path", PATHS)
async def test_exit_notice_after_answer_failure(tmp_path, path):
    baseline, returned, raised = await run_turn(tmp_path / "base", path, "", "answer")
    actual, actual_return, actual_raised = await run_turn(
        tmp_path / "notice", path, NOTICE, "answer"
    )
    assert any(event[2] for event in baseline if event[0] != "chat_stream")
    if path in ("tg-webhook", "tg-lint-dm", "tg-lint-topic"):
        assert raised is None
    else:
        assert raised == (RuntimeError, "answer failed")
    assert (actual_return, actual_raised) == (returned, raised)
    assert_separate(baseline, actual)


@pytest.mark.parametrize("path", PATHS)
async def test_exit_notice_failure_preserves_result(tmp_path, path, caplog):
    baseline, returned, raised = await run_turn(tmp_path / "base", path, "")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        actual, actual_return, actual_raised = await run_turn(
            tmp_path / "notice", path, NOTICE, "notice"
        )
    assert raised is None
    assert (actual_return, actual_raised) == (returned, raised)
    assert_separate(baseline, actual, failed=True)
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.getMessage() == "Exit notice delivery failed"
    ] == ["Exit notice delivery failed"]


@pytest.mark.parametrize("path", PHASE_PATHS)
@pytest.mark.parametrize("failure", ["none", "answer"])
async def test_telegram_exit_notice_within_reply_phase(tmp_path, path, failure):
    events, _, raised = await run_turn(tmp_path / "turn", path, NOTICE, failure)
    enter = events.index(("phase_enter", {}, False))
    leave = events.index(("phase_exit", {}, False))
    [notice] = [event for event in events if is_notice(event)]
    assert enter < events.index(notice) < leave
    assert raised == (None if failure == "none" else (RuntimeError, "answer failed"))


@pytest.mark.parametrize("path", ["tg-non", "mx-non", "sl-non"])
async def test_cancelled_answer_attempts_exit_notice(tmp_path, path):
    baseline, returned, raised = await run_turn(tmp_path / "base", path, "", "cancel")
    actual, actual_return, actual_raised = await run_turn(
        tmp_path / "notice", path, NOTICE, "cancel"
    )
    assert raised == (asyncio.CancelledError, "answer cancelled")
    assert (actual_return, actual_raised) == (returned, raised)
    assert_separate(baseline, actual)
