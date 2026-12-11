"""Tests for TelegramBot app setup and handler methods."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, User

from ductor_bot.chat_log.recorder import received_display_markdown
from ductor_bot.config import AgentConfig, StreamingConfig
from ductor_bot.messenger.telegram.handlers import build_reply_prompt
from ductor_bot.messenger.telegram.message_dispatch import NonStreamingDispatch
from tests.messenger.telegram import test_usage as usage_contract

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(
    *,
    streaming_enabled: bool = True,
    user_ids: list[int] | None = None,
    group_mention_only: bool = False,
) -> AgentConfig:
    return AgentConfig(
        telegram_token="test:token",
        allowed_user_ids=user_ids or [100],
        streaming=StreamingConfig(enabled=streaming_enabled),
        group_mention_only=group_mention_only,
    )


def _make_tg_bot(
    config: AgentConfig | None = None,
    *,
    bot_instance: MagicMock | None = None,
) -> tuple[MagicMock, MagicMock]:
    """Create a TelegramBot with mocked Bot and Orchestrator.

    Returns ``(tg_bot, bot_instance)`` where *tg_bot* is the TelegramBot and
    *bot_instance* is the mocked aiogram Bot for assertion.
    """
    from ductor_bot.messenger.telegram.app import TelegramBot

    cfg = config or _make_config()
    if bot_instance is None:
        bot_instance = MagicMock()
        bot_instance.edit_message_reply_markup = AsyncMock()
        bot_instance.edit_message_text = AsyncMock()
        bot_instance.send_message = AsyncMock()
        bot_instance.send_photo = AsyncMock()
        bot_instance.send_chat_action = AsyncMock()
        bot_instance.delete_webhook = AsyncMock()

    with patch("ductor_bot.messenger.telegram.app.Bot", return_value=bot_instance):
        tg_bot = TelegramBot(cfg)

    return tg_bot, bot_instance  # type: ignore[return-value]


def _make_orchestrator(
    *,
    handle_message_text: str = "Response",
    handle_streaming_text: str = "Streamed",
    stream_fallback: bool = True,
) -> MagicMock:
    orch = MagicMock()
    orch.handle_message = AsyncMock(
        return_value=MagicMock(text=handle_message_text, buttons=None),
    )
    orch.handle_message_streaming = AsyncMock(
        return_value=MagicMock(
            text=handle_streaming_text, stream_fallback=stream_fallback, full_text=""
        ),
    )
    orch.abort = AsyncMock(return_value=1)
    orch.shutdown = AsyncMock()

    paths = MagicMock()
    paths.workspace = Path("/tmp/test-workspace")
    paths.ductor_home = Path("/tmp/test-ductor")
    paths.telegram_files_dir = Path("/tmp/test-workspace/telegram_files")
    orch.paths = paths
    return orch


def _make_message(
    chat_id: int = 1,
    message_id: int = 10,
    text: str | None = "Hello",
    chat_type: str = "private",
    user_id: int = 100,
    *,
    topic_thread_id: int | None = None,
) -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.chat = MagicMock(spec=Chat)
    msg.chat.id = chat_id
    msg.chat.type = chat_type
    type(msg).message_id = PropertyMock(return_value=message_id)
    msg.text = text
    msg.entities = None
    msg.answer = AsyncMock(return_value=msg)

    user = MagicMock(spec=User)
    user.id = user_id
    user.first_name = "TestUser"
    msg.from_user = user

    # Media defaults: no media
    msg.photo = None
    msg.document = None
    msg.voice = None
    msg.video = None
    msg.audio = None
    msg.sticker = None
    msg.video_note = None

    # Reply defaults: not a reply
    msg.quote = None
    msg.reply_to_message = None

    # Forum topic support
    msg.is_topic_message = topic_thread_id is not None
    msg.message_thread_id = topic_thread_id

    return msg


def _make_callback_query(  # noqa: PLR0917 -- existing callback fixture positional compatibility
    data: str = "Yes",
    chat_id: int = 1,
    message_id: int = 42,
    user_id: int = 100,
    msg_text: str | None = "Bot response",
    msg_html_text: str | None = "Bot response",
    *,
    topic_thread_id: int | None = None,
) -> MagicMock:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.chat = MagicMock(spec=Chat)
    msg.chat.id = chat_id
    msg.chat.type = "private"
    type(msg).message_id = PropertyMock(return_value=message_id)
    msg.text = msg_text
    msg.html_text = msg_html_text
    msg.answer = AsyncMock(return_value=msg)
    msg.is_topic_message = topic_thread_id is not None
    msg.message_thread_id = topic_thread_id
    cb.message = msg

    user = MagicMock(spec=User)
    user.id = user_id
    cb.from_user = user

    return cb


# ---------------------------------------------------------------------------
# Init & lifecycle (existing)
# ---------------------------------------------------------------------------


class TestTelegramBotInit:
    def test_creates_dispatcher_and_router(self) -> None:
        tg_bot, _ = _make_tg_bot()
        assert tg_bot._dp is not None
        assert tg_bot._router is not None

    def test_registers_command_handlers(self) -> None:
        tg_bot, _ = _make_tg_bot()
        assert len(tg_bot._dp.sub_routers) > 0

    def test_registers_callback_query_handler(self) -> None:
        tg_bot, _ = _make_tg_bot()
        assert len(tg_bot._router.callback_query.handlers) > 0

    def test_orch_property_raises_before_startup(self) -> None:
        tg_bot, _ = _make_tg_bot()
        with pytest.raises(RuntimeError, match="Orchestrator not initialized"):
            _ = tg_bot._orch


class TestTelegramBotRun:
    async def test_run_returns_exit_code(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._dp.resolve_used_update_types = MagicMock(return_value=["message", "callback_query"])
        tg_bot._dp.start_polling = AsyncMock()
        code = await tg_bot.run()
        bot_instance.delete_webhook.assert_called_once_with(drop_pending_updates=False)
        tg_bot._dp.start_polling.assert_called_once_with(
            bot_instance,
            allowed_updates=["message", "callback_query"],
            close_bot_session=False,
            handle_signals=False,
        )
        assert code == 0

    async def test_run_disables_aiogram_signal_handling(self) -> None:
        """start_polling must receive handle_signals=False so that aiogram
        does not overwrite the supervisor's SIGINT/SIGTERM handler."""
        tg_bot, _bot_instance = _make_tg_bot()
        tg_bot._dp.resolve_used_update_types = MagicMock(return_value=["message"])
        tg_bot._dp.start_polling = AsyncMock()
        await tg_bot.run()
        kwargs = tg_bot._dp.start_polling.call_args.kwargs
        assert kwargs.get("handle_signals") is False

    async def test_shutdown_cleans_up(self) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = MagicMock()
        tg_bot._orchestrator.shutdown = AsyncMock()
        tg_bot._orchestrator.run_pre_shutdown_hooks = AsyncMock()
        await tg_bot.shutdown()
        tg_bot._orchestrator.shutdown.assert_called_once()

    async def test_shutdown_cancels_restart_watcher(self) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = MagicMock()
        tg_bot._orchestrator.shutdown = AsyncMock()
        tg_bot._orchestrator.run_pre_shutdown_hooks = AsyncMock()

        # Create a real long-running task to verify cancellation
        tg_bot._restart_watcher = asyncio.create_task(asyncio.sleep(100))
        await tg_bot.shutdown()
        assert tg_bot._restart_watcher.cancelled()

    async def test_shutdown_releases_polling_session(self) -> None:
        """shutdown() must delete the webhook and close the bot session
        so that a restarted instance doesn't hit TelegramConflictError."""
        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = MagicMock()
        tg_bot._orchestrator.shutdown = AsyncMock()
        tg_bot._orchestrator.run_pre_shutdown_hooks = AsyncMock()

        bot_instance.session = MagicMock()
        bot_instance.session.close = AsyncMock()

        await tg_bot.shutdown()

        bot_instance.delete_webhook.assert_called_once_with(drop_pending_updates=False)
        bot_instance.session.close.assert_called_once()


# ---------------------------------------------------------------------------
# _cancel_task
# ---------------------------------------------------------------------------


class TestCancelTask:
    async def test_cancel_task_none(self) -> None:
        from ductor_bot.messenger.telegram.app import _cancel_task

        await _cancel_task(None)

    async def test_cancel_task_done(self) -> None:
        from ductor_bot.messenger.telegram.app import _cancel_task

        task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
        await task
        await _cancel_task(task)

    async def test_cancel_task_running(self) -> None:
        from ductor_bot.messenger.telegram.app import _cancel_task

        task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(100))
        await _cancel_task(task)
        assert task.cancelled()


# ---------------------------------------------------------------------------
# _on_help
# ---------------------------------------------------------------------------


class TestOnHelp:
    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    async def test_sends_help_text(self, mock_send: AsyncMock) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        msg = _make_message(chat_id=42)

        await tg_bot._on_help(msg)

        mock_send.assert_called_once()
        call_kwargs = mock_send.call_args
        assert call_kwargs[0][0] is bot_instance
        assert call_kwargs[0][1] == 42
        text = call_kwargs[0][2]
        assert "Command Reference" in text
        assert "/help" in text

    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    async def test_help_lists_all_registered_commands(self, mock_send: AsyncMock) -> None:
        from ductor_bot.commands import BOT_COMMANDS

        tg_bot, _bot_instance = _make_tg_bot()
        msg = _make_message(chat_id=42)

        await tg_bot._on_help(msg)

        text = mock_send.call_args[0][2]
        for command, _desc in BOT_COMMANDS:
            assert f"/{command}" in text

    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    async def test_help_passes_reply_to(self, mock_send: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        msg = _make_message()

        await tg_bot._on_help(msg)

        opts = mock_send.call_args[0][3]
        assert opts.reply_to_message_id == msg.message_id


# ---------------------------------------------------------------------------
# _on_start / _show_welcome
# ---------------------------------------------------------------------------


class TestOnStart:
    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    @patch("ductor_bot.messenger.telegram.app.build_welcome_keyboard")
    @patch("ductor_bot.messenger.telegram.app.build_welcome_text", return_value="Welcome!")
    @patch("ductor_bot.cli.auth.check_all_auth", return_value={})
    async def test_start_shows_text_only_welcome(
        self,
        _mock_auth: MagicMock,
        mock_text: MagicMock,
        mock_kb: MagicMock,
        mock_send: AsyncMock,
    ) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        msg = _make_message(chat_id=5)

        await tg_bot._on_start(msg)

        mock_send.assert_called_once()
        assert mock_send.call_args[0][1] == 5
        assert mock_send.call_args[0][2] == "Welcome!"
        assert mock_send.call_args[0][3].reply_markup is mock_kb.return_value
        bot_instance.send_photo.assert_not_called()

    def test_welcome_image_machinery_is_gone(self) -> None:
        from ductor_bot.messenger.telegram import app

        assert not hasattr(app, "_WELCOME_IMAGE")
        assert not hasattr(app.TelegramBot, "_send_welcome_image")
        assert not (Path(app.__file__).parent / "ductor_images").exists()


# ---------------------------------------------------------------------------
# _on_restart
# ---------------------------------------------------------------------------


class TestOnRestart:
    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    async def test_restart_writes_sentinel_and_stops(self, mock_send: AsyncMock) -> None:
        from ductor_bot.infra.restart import EXIT_RESTART

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch
        tg_bot._dp.stop_polling = AsyncMock()
        msg = _make_message(chat_id=77)

        with patch("ductor_bot.infra.restart.write_restart_sentinel") as mock_sentinel:
            await tg_bot._on_restart(msg)

        mock_send.assert_called_once()
        text = mock_send.call_args[0][2]
        assert "Restarting" in text
        assert tg_bot._exit_code == EXIT_RESTART
        mock_sentinel.assert_called_once()
        sentinel_kwargs = mock_sentinel.call_args
        assert sentinel_kwargs[0][0] == 77

    @pytest.mark.parametrize(
        "failure", [None, "prepare", "send"], ids=["success", "prepare-fails", "send-fails"]
    )
    async def test_restart_marks_shutdown_before_sending_response(
        self, tmp_path: Path, failure: str | None
    ) -> None:
        from ductor_bot.infra.restart import (
            EXIT_RESTART,
            register_restart_hook,
            unregister_restart_hook,
        )
        from ductor_bot.orchestrator.core import Orchestrator
        from ductor_bot.orchestrator.lifecycle import begin_shutdown
        from ductor_bot.workspace.paths import DuctorPaths

        tg, _ = _make_tg_bot()
        orch = Orchestrator(tg._config, DuctorPaths(tmp_path))
        tg._orchestrator = orch
        original_exit_code = tg._exit_code
        marked_at_send: list[bool] = []

        async def send(*_args: object) -> None:
            marked_at_send.append(orch.inflight_tracker.shutting_down)
            if failure == "send":
                raise RuntimeError("Restart response delivery failed")

        async def stop() -> None:
            assert orch.inflight_tracker.shutting_down
            assert tg._exit_code == EXIT_RESTART
            assert tg._stop_requested

        tg._send_command_response = AsyncMock(side_effect=send)
        tg._dp.stop_polling = AsyncMock(side_effect=stop)
        register_restart_hook(tmp_path, lambda: begin_shutdown(orch))
        try:
            message = _make_message(chat_id=77)
            if failure == "prepare":
                (tmp_path / "restart-sentinel.json").mkdir()
                with pytest.raises(IsADirectoryError):
                    await tg._on_restart(message)
                assert not orch.inflight_tracker.shutting_down
                assert tg._exit_code == original_exit_code
                tg._send_command_response.assert_not_awaited()
                tg._dp.stop_polling.assert_not_awaited()
            else:
                await tg._on_restart(message)
                assert marked_at_send == [True]
                tg._dp.stop_polling.assert_awaited_once()
        finally:
            unregister_restart_hook(tmp_path)


# ---------------------------------------------------------------------------
# _on_message
# ---------------------------------------------------------------------------


class TestOnMessage:
    async def test_routes_text_to_non_streaming(self) -> None:
        config = _make_config(streaming_enabled=False)
        tg_bot, _bot_instance = _make_tg_bot(config)
        orch = _make_orchestrator(handle_message_text="Non-streamed reply")
        tg_bot._orchestrator = orch

        msg = _make_message(text="Hello bot")

        with patch(
            "ductor_bot.messenger.telegram.app.run_non_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Non-streamed reply"
            await tg_bot._on_message(msg)

        mock_run.assert_awaited_once()
        dispatch = mock_run.call_args.args[0]
        assert dispatch.key.chat_id == 1
        assert dispatch.text == "Hello bot"
        assert dispatch.reply_to is msg

    async def test_routes_text_to_streaming(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        msg = _make_message(text="Hello streaming")

        with patch.object(tg_bot, "_handle_streaming", new_callable=AsyncMock) as mock_stream:
            await tg_bot._on_message(msg)

        from ductor_bot.session.key import SessionKey

        mock_stream.assert_called_once_with(
            msg, SessionKey(chat_id=1), "Hello streaming", thread_id=None
        )

    async def test_returns_early_for_none_text(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        msg = _make_message(text=None)
        await tg_bot._on_message(msg)

        orch.handle_message.assert_not_called()
        orch.handle_message_streaming.assert_not_called()

    @pytest.mark.parametrize(
        ("text", "entity_type", "quoted", "expected_raw", "expected_display"),
        [
            ("echo hi", "pre", None, "echo hi", "\n\n```sh\necho hi\n```\n\n"),
            ("echo hi", "pre", "Quoted line", "echo hi", "\n\n```sh\necho hi\n```\n\n"),
            ("echo hi", "code", None, "echo hi", "`echo hi`"),
            ("echo hi", "code", "Press the ` key", "echo hi", None),
            ("echo hi", "bold", None, "echo hi", None),
            ("@testbot echo hi", "code", None, "echo hi", None),
        ],
    )
    async def test_passes_raw_text_with_optional_code_display(
        self,
        text: str,
        entity_type: str,
        quoted: str | None,
        expected_raw: str,
        expected_display: str | None,
    ) -> None:
        tg_bot, _ = _make_tg_bot(_make_config(streaming_enabled=False))
        tg_bot._bot_username = "testbot"
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(text=text)
        msg.entities = [
            MessageEntity(
                type=entity_type,
                offset=text.index("echo"),
                length=7,
                language="sh" if entity_type == "pre" else None,
            )
        ]
        if quoted is not None:
            msg.reply_to_message = _make_message(text=quoted)
        display = (
            build_reply_prompt(msg, expected_display) if expected_display is not None else None
        )

        async def handle(dispatch: NonStreamingDispatch) -> str:
            assert dispatch.text == build_reply_prompt(msg, expected_raw)
            assert received_display_markdown.get() == display
            return "reply"

        token = received_display_markdown.set("stale")
        try:
            with patch(
                "ductor_bot.messenger.telegram.app.run_non_streaming_message", side_effect=handle
            ) as mock_run:
                await tg_bot._on_message(msg)
            mock_run.assert_awaited_once()
            assert received_display_markdown.get() is None
        finally:
            received_display_markdown.reset(token)

    @patch("ductor_bot.messenger.telegram.app.strip_mention", return_value="clean text")
    async def test_strips_mention_from_text(self, mock_strip: MagicMock) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot.bot_instance_username = "testbot"
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        msg = _make_message(text="@testbot clean text")

        with patch.object(tg_bot, "_handle_streaming", new_callable=AsyncMock) as mock_stream:
            await tg_bot._on_message(msg)

        from ductor_bot.session.key import SessionKey

        mock_stream.assert_called_once_with(
            msg, SessionKey(chat_id=1), "clean text", thread_id=None
        )


# ---------------------------------------------------------------------------
# _resolve_text
# ---------------------------------------------------------------------------


class TestResolveText:
    async def test_plain_text_message(self) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot.bot_instance_username = "mybot"
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(text="Hello")
        result = await tg_bot._resolve_text(msg)
        assert result == "Hello"

    async def test_none_when_no_text_and_no_media(self) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(text=None)
        result = await tg_bot._resolve_text(msg)
        assert result is None

    @patch("ductor_bot.messenger.telegram.app.resolve_media_text", new_callable=AsyncMock)
    @patch("ductor_bot.messenger.telegram.app.has_media", return_value=True)
    async def test_media_in_private_chat(
        self, _mock_has: MagicMock, mock_resolve: AsyncMock
    ) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_type="private")
        mock_resolve.return_value = "[MEDIA PROMPT]"

        result = await tg_bot._resolve_text(msg)
        assert result == "[MEDIA PROMPT]"

    @patch("ductor_bot.messenger.telegram.app.should_drop_in_group", return_value=True)
    @patch("ductor_bot.messenger.telegram.app.has_media", return_value=True)
    async def test_media_in_group_not_addressed_mention_only(
        self, _mock_has: MagicMock, _mock_drop: MagicMock
    ) -> None:
        cfg = _make_config(group_mention_only=True)
        tg_bot, _ = _make_tg_bot(cfg)
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_type="group")

        result = await tg_bot._resolve_text(msg)
        assert result is None

    @patch("ductor_bot.messenger.telegram.app.resolve_media_text", new_callable=AsyncMock)
    @patch("ductor_bot.messenger.telegram.app.has_media", return_value=True)
    async def test_media_in_group_not_addressed_mention_not_required(
        self, _mock_has: MagicMock, mock_resolve: AsyncMock
    ) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_type="group")
        mock_resolve.return_value = "[MEDIA]"

        result = await tg_bot._resolve_text(msg)
        assert result == "[MEDIA]"

    @patch("ductor_bot.messenger.telegram.app.resolve_media_text", new_callable=AsyncMock)
    @patch("ductor_bot.messenger.telegram.app.should_drop_in_group", return_value=False)
    @patch("ductor_bot.messenger.telegram.app.has_media", return_value=True)
    async def test_media_in_group_addressed(
        self, _mock_has: MagicMock, _mock_drop: MagicMock, mock_resolve: AsyncMock
    ) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_type="supergroup")
        mock_resolve.return_value = "[MEDIA]"

        result = await tg_bot._resolve_text(msg)
        assert result == "[MEDIA]"

    @patch("ductor_bot.messenger.telegram.app.is_command_for_others", return_value=True)
    @patch("ductor_bot.messenger.telegram.app.has_media", return_value=True)
    async def test_media_in_group_for_other_bot(
        self, _mock_has: MagicMock, _mock_others: MagicMock
    ) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_type="group")

        result = await tg_bot._resolve_text(msg)
        assert result is None


# ---------------------------------------------------------------------------
# _handle_streaming
# ---------------------------------------------------------------------------


class TestHandleStreaming:
    async def test_streaming_fallback_sends_rich(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator(handle_streaming_text="Fallback", stream_fallback=True)
        tg_bot._orchestrator = orch

        msg = _make_message()

        from ductor_bot.session.key import SessionKey

        key = SessionKey(chat_id=1)
        with patch(
            "ductor_bot.messenger.telegram.app.run_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Fallback"
            await tg_bot._handle_streaming(msg, key, "test")

        mock_run.assert_awaited_once()
        dispatch = mock_run.call_args.args[0]
        assert dispatch.key.chat_id == 1
        assert dispatch.text == "test"
        assert dispatch.message is msg

    async def test_streaming_success_sends_files_only(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator(
            handle_streaming_text="Streamed <file:/tmp/out.png>", stream_fallback=False
        )
        tg_bot._orchestrator = orch

        msg = _make_message()

        from ductor_bot.session.key import SessionKey

        key = SessionKey(chat_id=1)
        with patch(
            "ductor_bot.messenger.telegram.app.run_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Streamed <file:/tmp/out.png>"
            await tg_bot._handle_streaming(msg, key, "test")

        mock_run.assert_awaited_once()
        dispatch = mock_run.call_args.args[0]
        assert dispatch.key.chat_id == 1
        assert dispatch.text == "test"


# ---------------------------------------------------------------------------
# _on_callback_query (extended)
# ---------------------------------------------------------------------------


class TestCallbackQueryHandler:
    async def test_callback_answers_to_dismiss_spinner(self) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        cb = _make_callback_query(data="Yes")
        await tg_bot._on_callback_query(cb)
        cb.answer.assert_called_once()

    async def test_callback_still_handled_when_answer_fails(self) -> None:
        from aiogram.exceptions import TelegramBadRequest

        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        cb = _make_callback_query(data="No", message_id=99)
        cb.answer.side_effect = TelegramBadRequest(
            method=MagicMock(), message="query is too old and response timeout expired"
        )
        await tg_bot._on_callback_query(cb)

        bot_instance.edit_message_text.assert_called_once()
        assert "[USER ANSWER] No" in bot_instance.edit_message_text.call_args.kwargs["text"]

    async def test_callback_appends_user_answer_indicator(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        cb = _make_callback_query(data="No", message_id=99)
        await tg_bot._on_callback_query(cb)

        bot_instance.edit_message_text.assert_called_once()
        call_kwargs = bot_instance.edit_message_text.call_args
        assert call_kwargs.kwargs["chat_id"] == 1
        assert call_kwargs.kwargs["message_id"] == 99
        assert call_kwargs.kwargs["reply_markup"] is None
        assert "[USER ANSWER] No" in call_kwargs.kwargs["text"]

    async def test_callback_indicator_fallback_on_bad_request(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        bot_instance.edit_message_text = AsyncMock(
            side_effect=TelegramBadRequest(method=MagicMock(), message="too long")
        )
        cb = _make_callback_query(data="Click", message_id=50)
        await tg_bot._on_callback_query(cb)

        bot_instance.edit_message_reply_markup.assert_called_once_with(
            chat_id=1, message_id=50, reply_markup=None
        )

    async def test_callback_indicator_caption_message_falls_back(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        cb = _make_callback_query(data="Click", message_id=60, msg_text=None, msg_html_text=None)
        await tg_bot._on_callback_query(cb)

        bot_instance.edit_message_text.assert_not_called()
        bot_instance.edit_message_reply_markup.assert_called_once_with(
            chat_id=1, message_id=60, reply_markup=None
        )

    async def test_callback_sends_button_text_to_orchestrator(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="Approve")
        await tg_bot._on_callback_query(cb)

        from ductor_bot.session.key import SessionKey

        orch.handle_message_streaming.assert_called_once()
        call_args = orch.handle_message_streaming.call_args
        assert call_args[0][0] == SessionKey(chat_id=1)
        assert call_args[0][1] == "Approve"

    async def test_callback_ignores_empty_data(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="")
        cb.data = ""
        await tg_bot._on_callback_query(cb)
        cb.answer.assert_called_once()
        orch.handle_message_streaming.assert_not_called()

    async def test_callback_ignores_no_message(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query()
        cb.message = None
        await tg_bot._on_callback_query(cb)
        cb.answer.assert_called_once()
        orch.handle_message_streaming.assert_not_called()

    async def test_model_selector_callback_edits_message(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        from ductor_bot.orchestrator.selectors.models import (
            Button,
            ButtonGrid,
            SelectorResponse,
        )

        resp = SelectorResponse(
            text="Select Claude model:",
            buttons=ButtonGrid(rows=[[Button(text="OPUS", callback_data="ms:m:opus")]]),
        )
        with patch(
            "ductor_bot.orchestrator.selectors.model_selector.handle_model_callback",
            new_callable=AsyncMock,
            return_value=resp,
        ):
            cb = _make_callback_query(data="ms:p:claude", message_id=55)
            await tg_bot._on_callback_query(cb)

        bot_instance.edit_message_text.assert_called_once()
        orch.handle_message_streaming.assert_not_called()

    async def test_cron_selector_callback_edits_message(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        from ductor_bot.orchestrator.selectors.models import (
            Button,
            ButtonGrid,
            SelectorResponse,
        )

        resp = SelectorResponse(
            text="Scheduled Tasks",
            buttons=ButtonGrid(rows=[[Button(text="Refresh", callback_data="crn:r:0")]]),
        )
        with patch(
            "ductor_bot.orchestrator.selectors.cron_selector.handle_cron_callback",
            new_callable=AsyncMock,
            return_value=resp,
        ):
            cb = _make_callback_query(data="crn:r:0", message_id=56)
            await tg_bot._on_callback_query(cb)

        bot_instance.edit_message_text.assert_called_once()
        orch.handle_message_streaming.assert_not_called()

    async def test_non_model_selector_callback_routes_normally(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="Approve")
        await tg_bot._on_callback_query(cb)
        orch.handle_message_streaming.assert_called_once()

    async def test_callback_inaccessible_message_ignored(self) -> None:
        from aiogram.types import InaccessibleMessage

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="test")
        inaccessible = MagicMock(spec=InaccessibleMessage)
        cb.message = inaccessible
        await tg_bot._on_callback_query(cb)
        orch.handle_message_streaming.assert_not_called()

    async def test_callback_non_streaming_routes_to_handle_message(self) -> None:
        config = _make_config(streaming_enabled=False)
        tg_bot, _ = _make_tg_bot(config)
        orch = _make_orchestrator(handle_message_text="Non-streamed")
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="Approve")

        with patch(
            "ductor_bot.messenger.telegram.app.run_non_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Non-streamed"
            await tg_bot._on_callback_query(cb)

        mock_run.assert_awaited_once()
        dispatch = mock_run.call_args.args[0]
        assert dispatch.key.chat_id == 1
        assert dispatch.text == "Approve"

    async def test_welcome_callback_resolves_to_prompt(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="w:1")
        await tg_bot._on_callback_query(cb)

        orch.handle_message_streaming.assert_called_once()
        sent_text = orch.handle_message_streaming.call_args[0][1]
        assert "set up DT Agent" in sent_text

    async def test_welcome_callback_shows_button_label_in_indicator(self) -> None:
        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        cb = _make_callback_query(data="w:1")
        await tg_bot._on_callback_query(cb)

        call_kwargs = bot_instance.edit_message_text.call_args
        text = call_kwargs.kwargs["text"]
        assert "Let&#x27;s get to know each other!" in text
        assert "w:1" not in text

    async def test_welcome_callback_unknown_key_returns_early(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="w:unknown")
        await tg_bot._on_callback_query(cb)
        orch.handle_message_streaming.assert_not_called()


# ---------------------------------------------------------------------------
# _handle_model_selector
# ---------------------------------------------------------------------------


class TestHandleModelSelector:
    async def test_edits_message_in_place(self) -> None:
        from ductor_bot.orchestrator.selectors.models import (
            Button,
            ButtonGrid,
            SelectorResponse,
        )
        from ductor_bot.session.key import SessionKey

        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        grid = ButtonGrid(rows=[[Button(text="OPUS", callback_data="ms:m:opus")]])
        resp = SelectorResponse(text="Pick a model:", buttons=grid)
        key = SessionKey(chat_id=1)

        with patch(
            "ductor_bot.orchestrator.selectors.model_selector.handle_model_callback",
            new_callable=AsyncMock,
            return_value=resp,
        ):
            await tg_bot._handle_model_selector(key, message_id=50, data="ms:p:claude")

        from aiogram.enums import ParseMode

        call_kwargs = bot_instance.edit_message_text.call_args
        assert call_kwargs is not None
        assert call_kwargs.kwargs["text"] == "Pick a model:"
        assert call_kwargs.kwargs["chat_id"] == 1
        assert call_kwargs.kwargs["message_id"] == 50
        assert call_kwargs.kwargs["parse_mode"] == ParseMode.HTML
        markup = call_kwargs.kwargs["reply_markup"]
        assert markup is not None
        assert markup.inline_keyboard[0][0].text == "OPUS"

    async def test_suppresses_bad_request(self) -> None:
        from ductor_bot.orchestrator.selectors.models import SelectorResponse
        from ductor_bot.session.key import SessionKey

        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        key = SessionKey(chat_id=1)

        bot_instance.edit_message_text = AsyncMock(
            side_effect=TelegramBadRequest(method=MagicMock(), message="msg not modified")
        )

        resp = SelectorResponse(text="Pick:")
        with patch(
            "ductor_bot.orchestrator.selectors.model_selector.handle_model_callback",
            new_callable=AsyncMock,
            return_value=resp,
        ):
            await tg_bot._handle_model_selector(key, message_id=50, data="ms:p:claude")

        # Should not raise


class TestHandleCronSelector:
    async def test_edits_message_in_place(self) -> None:
        from ductor_bot.orchestrator.selectors.models import (
            Button,
            ButtonGrid,
            SelectorResponse,
        )

        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        grid = ButtonGrid(rows=[[Button(text="Refresh", callback_data="crn:r:0")]])
        resp = SelectorResponse(text="Cron panel", buttons=grid)

        with patch(
            "ductor_bot.orchestrator.selectors.cron_selector.handle_cron_callback",
            new_callable=AsyncMock,
            return_value=resp,
        ):
            await tg_bot._handle_cron_selector(chat_id=1, message_id=60, data="crn:r:0")

        from aiogram.enums import ParseMode

        call_kwargs = bot_instance.edit_message_text.call_args
        assert call_kwargs is not None
        assert call_kwargs.kwargs["text"] == "Cron panel"
        assert call_kwargs.kwargs["chat_id"] == 1
        assert call_kwargs.kwargs["message_id"] == 60
        assert call_kwargs.kwargs["parse_mode"] == ParseMode.HTML
        markup = call_kwargs.kwargs["reply_markup"]
        assert markup is not None
        assert markup.inline_keyboard[0][0].text == "Refresh"

    async def test_suppresses_bad_request(self) -> None:
        from ductor_bot.orchestrator.selectors.models import SelectorResponse

        tg_bot, bot_instance = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()

        bot_instance.edit_message_text = AsyncMock(
            side_effect=TelegramBadRequest(method=MagicMock(), message="msg not modified")
        )

        resp = SelectorResponse(text="Cron panel")
        with patch(
            "ductor_bot.orchestrator.selectors.cron_selector.handle_cron_callback",
            new_callable=AsyncMock,
            return_value=resp,
        ):
            await tg_bot._handle_cron_selector(chat_id=1, message_id=60, data="crn:r:0")

        # Should not raise


# ---------------------------------------------------------------------------
# _on_stop / _on_command / _on_new / _on_abort / _on_quick_command
# ---------------------------------------------------------------------------


class TestCommandHandlers:
    @patch(
        "ductor_bot.messenger.telegram.app.handle_abort", new_callable=AsyncMock, return_value=True
    )
    async def test_on_stop_calls_handle_abort(self, mock_abort: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_id=5)

        await tg_bot._on_stop(msg)

        mock_abort.assert_called_once()
        assert mock_abort.call_args.kwargs["chat_id"] == 5

    @patch("ductor_bot.messenger.telegram.app.handle_command", new_callable=AsyncMock)
    async def test_on_command_calls_handle_command(self, mock_cmd: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch
        msg = _make_message(text="/status")

        await tg_bot._on_command(msg)

        mock_cmd.assert_called_once_with(orch, tg_bot.bot_instance, msg)

    @patch("ductor_bot.messenger.telegram.app.handle_new_session", new_callable=AsyncMock)
    async def test_on_new_calls_handle_new_session(self, mock_new: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch
        msg = _make_message()

        await tg_bot._on_new(msg)

        mock_new.assert_called_once_with(
            orch, tg_bot.bot_instance, msg, topic_names=tg_bot._topic_names
        )

    @patch(
        "ductor_bot.messenger.telegram.app.handle_abort", new_callable=AsyncMock, return_value=True
    )
    async def test_on_abort_returns_handled(self, mock_abort: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        msg = _make_message(chat_id=9)

        result = await tg_bot._on_abort(9, msg)

        assert result is True
        mock_abort.assert_called_once()

    @patch("ductor_bot.messenger.telegram.app.handle_command", new_callable=AsyncMock)
    async def test_on_quick_command_delegates(self, mock_cmd: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch
        msg = _make_message()

        result = await tg_bot._on_quick_command(1, msg)

        assert result is True
        mock_cmd.assert_called_once()

    async def test_on_quick_command_returns_false_without_orchestrator(self) -> None:
        tg_bot, _ = _make_tg_bot()
        msg = _make_message()

        result = await tg_bot._on_quick_command(1, msg)

        assert result is False


# ---------------------------------------------------------------------------
# _handle_webhook_wake
# ---------------------------------------------------------------------------


class TestWebhookWake:
    async def test_calls_handle_message_and_sends_result(self) -> None:
        import ductor_bot.messenger.telegram.transport as _tgt

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator(handle_message_text="Webhook reply")
        orch.handle_message.return_value.exit_notice = ""
        tg_bot._orchestrator = orch

        with patch.object(_tgt, "send_rich", new_callable=AsyncMock) as mock_send:
            result = await tg_bot._handle_webhook_wake(1, "Wake prompt")

        from ductor_bot.session.key import SessionKey

        orch.handle_message.assert_called_once_with(SessionKey(chat_id=1), "Wake prompt")
        mock_send.assert_called_once()
        assert mock_send.call_args[0][2] == "Webhook reply"
        assert result == "Webhook reply"

    async def test_acquires_per_chat_lock(self) -> None:
        import ductor_bot.messenger.telegram.transport as _tgt

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        lock = tg_bot.sequential.get_lock(1)
        lock_was_held = False

        original_handle = orch.handle_message

        async def check_lock(*args: object, **kwargs: object) -> object:
            nonlocal lock_was_held
            lock_was_held = lock.locked()
            return await original_handle(*args, **kwargs)

        orch.handle_message = AsyncMock(side_effect=check_lock)

        with patch.object(_tgt, "send_rich", new_callable=AsyncMock):
            await tg_bot._handle_webhook_wake(1, "test")
        assert lock_was_held

    async def test_queues_behind_active_message(self) -> None:
        """Webhook wake waits for active conversation turn to finish."""
        import ductor_bot.messenger.telegram.transport as _tgt

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch

        order: list[str] = []
        lock = tg_bot.sequential.get_lock(1)

        with patch.object(_tgt, "send_rich", new_callable=AsyncMock):
            async with lock:

                async def slow_handle(*_a: object, **_k: object) -> MagicMock:
                    order.append("webhook")
                    return MagicMock(text="ok")

                orch.handle_message = AsyncMock(side_effect=slow_handle)
                task = asyncio.create_task(tg_bot._handle_webhook_wake(1, "test"))

                await asyncio.sleep(0.01)
                order.append("user_done")

            await task
        assert order == ["user_done", "webhook"]


# ---------------------------------------------------------------------------
# _watch_restart_marker
# ---------------------------------------------------------------------------


class TestWatchRestartMarker:
    async def test_detects_marker_and_stops(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import EXIT_RESTART

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        orch.paths.ductor_home = tmp_path
        tg_bot._orchestrator = orch
        # stop_polling raises CancelledError to break the while-True loop,
        # matching production behavior where shutdown cancels the task.
        tg_bot._dp.stop_polling = AsyncMock(side_effect=asyncio.CancelledError)

        marker = tmp_path / "restart-requested"
        marker.write_text("1")

        # Patch both sleep (to skip 2s poll) and to_thread (to run synchronously)
        with (
            patch.object(asyncio, "sleep", new_callable=AsyncMock),
            patch.object(asyncio, "to_thread", new_callable=AsyncMock) as mock_to_thread,
        ):
            mock_to_thread.return_value = True  # consume_restart_marker returns True
            await tg_bot._watch_restart_marker()

        assert tg_bot._exit_code == EXIT_RESTART
        tg_bot._dp.stop_polling.assert_called_once()

    async def test_retries_after_consecutive_marker_errors(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from ductor_bot.infra.restart import EXIT_RESTART

        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        orch.paths.ductor_home = tmp_path
        tg_bot._orchestrator = orch
        tg_bot._dp.stop_polling = AsyncMock(side_effect=asyncio.CancelledError)

        with (
            patch.object(asyncio, "sleep", new_callable=AsyncMock),
            patch.object(asyncio, "to_thread", new_callable=AsyncMock) as mock_to_thread,
        ):
            mock_to_thread.side_effect = [IsADirectoryError, IsADirectoryError, True]
            await tg_bot._watch_restart_marker()

        assert mock_to_thread.await_count == 3
        assert caplog.messages.count("Failed to consume restart marker") == 1
        assert tg_bot._exit_code == EXIT_RESTART
        tg_bot._dp.stop_polling.assert_called_once()

    async def test_handles_cancellation(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator()
        tg_bot._orchestrator = orch
        tg_bot._dp.stop_polling = AsyncMock()

        with patch.object(
            asyncio, "sleep", new_callable=AsyncMock, side_effect=asyncio.CancelledError
        ):
            await tg_bot._watch_restart_marker()

        # CancelledError is caught internally, exit code stays 0
        assert tg_bot._exit_code == 0


# ---------------------------------------------------------------------------
# _sync_commands
# ---------------------------------------------------------------------------


class TestSyncCommands:
    async def test_sets_commands_when_different(self) -> None:
        from aiogram.types import BotCommand

        from ductor_bot.commands import get_main_only_commands
        from ductor_bot.messenger.telegram.app import _BOT_COMMANDS

        tg_bot, bot_instance = _make_tg_bot()
        bot_instance.get_my_commands = AsyncMock(return_value=[])
        bot_instance.set_my_commands = AsyncMock()
        bot_instance.delete_my_commands = AsyncMock()

        await tg_bot._sync_commands()

        bot_instance.set_my_commands.assert_called_once_with(
            _BOT_COMMANDS
            + [
                BotCommand(command=cmd, description=desc)
                for cmd, desc in get_main_only_commands()
            ]
        )

    async def test_skips_when_commands_match(self) -> None:
        from aiogram.types import BotCommand

        from ductor_bot.commands import get_main_only_commands
        from ductor_bot.messenger.telegram.app import _BOT_COMMANDS

        tg_bot, bot_instance = _make_tg_bot()
        desired = _BOT_COMMANDS + [
            BotCommand(command=cmd, description=desc) for cmd, desc in get_main_only_commands()
        ]
        bot_instance.get_my_commands = AsyncMock(return_value=desired)
        bot_instance.set_my_commands = AsyncMock()
        bot_instance.delete_my_commands = AsyncMock()

        await tg_bot._sync_commands()

        bot_instance.set_my_commands.assert_not_called()

    async def test_clears_legacy_scoped_commands(self) -> None:
        """Old scoped commands (private/group) are deleted on sync."""
        from aiogram.types import BotCommand

        from ductor_bot.commands import get_main_only_commands
        from ductor_bot.messenger.telegram.app import _BOT_COMMANDS

        tg_bot, bot_instance = _make_tg_bot()
        legacy = [BotCommand(command="old", description="legacy")]

        async def _get_my_commands(**kwargs: object) -> list[BotCommand]:
            if kwargs.get("scope"):
                return legacy
            return _BOT_COMMANDS + [
                BotCommand(command=cmd, description=desc) for cmd, desc in get_main_only_commands()
            ]

        bot_instance.get_my_commands = AsyncMock(side_effect=_get_my_commands)
        bot_instance.set_my_commands = AsyncMock()
        bot_instance.delete_my_commands = AsyncMock()

        await tg_bot._sync_commands()

        assert bot_instance.delete_my_commands.call_count == 2
        bot_instance.set_my_commands.assert_not_called()

    async def test_updates_when_order_changes(self) -> None:
        """Reordering commands triggers an update (not just content diff)."""
        from aiogram.types import BotCommand

        from ductor_bot.commands import get_main_only_commands
        from ductor_bot.messenger.telegram.app import _BOT_COMMANDS

        tg_bot, bot_instance = _make_tg_bot()
        reversed_cmds = list(reversed(_BOT_COMMANDS))
        bot_instance.get_my_commands = AsyncMock(return_value=reversed_cmds)
        bot_instance.set_my_commands = AsyncMock()
        bot_instance.delete_my_commands = AsyncMock()

        await tg_bot._sync_commands()

        bot_instance.set_my_commands.assert_called_once_with(
            _BOT_COMMANDS
            + [
                BotCommand(command=cmd, description=desc)
                for cmd, desc in get_main_only_commands()
            ]
        )


# ---------------------------------------------------------------------------
# _file_roots
# ---------------------------------------------------------------------------


class TestFileRoots:
    def test_all_mode_returns_none(self) -> None:
        config = _make_config()
        config.file_access = "all"
        tg_bot, _ = _make_tg_bot(config)
        tg_bot._orchestrator = _make_orchestrator()
        assert tg_bot.file_roots(tg_bot._orch.paths) is None

    def test_home_mode_returns_home_dir(self) -> None:
        config = _make_config()
        config.file_access = "home"
        tg_bot, _ = _make_tg_bot(config)
        tg_bot._orchestrator = _make_orchestrator()
        roots = tg_bot.file_roots(tg_bot._orch.paths)
        assert roots == [Path.home()]

    def test_workspace_mode_returns_workspace(self) -> None:
        config = _make_config()
        config.file_access = "workspace"
        tg_bot, _ = _make_tg_bot(config)
        tg_bot._orchestrator = _make_orchestrator()
        roots = tg_bot.file_roots(tg_bot._orch.paths)
        assert roots == [tg_bot._orch.paths.workspace]

    def test_unknown_mode_falls_back_to_workspace(self) -> None:
        config = _make_config()
        config.file_access = "something_invalid"
        tg_bot, _ = _make_tg_bot(config)
        tg_bot._orchestrator = _make_orchestrator()
        roots = tg_bot.file_roots(tg_bot._orch.paths)
        assert roots == [tg_bot._orch.paths.workspace]

    def test_default_config_is_all(self) -> None:
        config = AgentConfig()
        assert config.file_access == "all"


# ---------------------------------------------------------------------------
# Forum topic propagation
# ---------------------------------------------------------------------------


class TestForumTopicPropagation:
    """Verify thread_id flows through _handle_streaming and _on_callback_query."""

    async def test_handle_streaming_passes_thread_id(self) -> None:
        tg_bot, _ = _make_tg_bot()
        orch = _make_orchestrator(handle_streaming_text="Fallback", stream_fallback=True)
        tg_bot._orchestrator = orch

        msg = _make_message(topic_thread_id=88)

        with patch(
            "ductor_bot.messenger.telegram.app.run_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Fallback"
            await tg_bot._handle_streaming(msg, 1, "test", thread_id=88)

        dispatch = mock_run.call_args.args[0]
        assert dispatch.thread_id == 88

    async def test_callback_query_passes_thread_id(self) -> None:
        config = _make_config(streaming_enabled=False)
        tg_bot, _ = _make_tg_bot(config)
        orch = _make_orchestrator(handle_message_text="Reply")
        tg_bot._orchestrator = orch

        cb = _make_callback_query(data="Approve", topic_thread_id=77)

        with patch(
            "ductor_bot.messenger.telegram.app.run_non_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Reply"
            await tg_bot._on_callback_query(cb)

        dispatch = mock_run.call_args.args[0]
        assert dispatch.thread_id == 77

    async def test_on_message_non_streaming_passes_thread_id(self) -> None:
        config = _make_config(streaming_enabled=False)
        tg_bot, _ = _make_tg_bot(config)
        orch = _make_orchestrator(handle_message_text="Reply")
        tg_bot._orchestrator = orch

        msg = _make_message(text="Hello", topic_thread_id=55)

        with patch(
            "ductor_bot.messenger.telegram.app.run_non_streaming_message", new_callable=AsyncMock
        ) as mock_run:
            mock_run.return_value = "Reply"
            await tg_bot._on_message(msg)

        dispatch = mock_run.call_args.args[0]
        assert dispatch.thread_id == 55

    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    async def test_on_help_passes_thread_id(self, mock_send: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        msg = _make_message(topic_thread_id=33)

        await tg_bot._on_help(msg)

        opts = mock_send.call_args[0][3]
        assert opts.thread_id == 33

    @patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock)
    async def test_on_restart_passes_thread_id(self, mock_send: AsyncMock) -> None:
        tg_bot, _ = _make_tg_bot()
        tg_bot._orchestrator = _make_orchestrator()
        tg_bot._dp.stop_polling = AsyncMock()
        msg = _make_message(topic_thread_id=44)

        with patch("ductor_bot.infra.restart.write_restart_sentinel"):
            await tg_bot._on_restart(msg)

        opts = mock_send.call_args[0][3]
        assert opts.thread_id == 44


class TestNotificationService:
    """TelegramNotificationService fan-out resilience."""

    async def test_notify_all_skips_unreachable_recipient(self) -> None:
        """A 'chat not found' recipient (never pressed /start) must not abort
        the fan-out — at startup it used to crash the whole boot."""
        from ductor_bot.messenger.telegram.app import TelegramNotificationService

        config = _make_config(user_ids=[1, 2])
        service = TelegramNotificationService(MagicMock(), config)
        sent: list[int] = []

        async def fake_send_rich(_bot: object, uid: int, _text: str, _opts: object) -> bool:
            if uid == 1:
                raise TelegramBadRequest(method=MagicMock(), message="chat not found")
            sent.append(uid)
            return True

        with patch("ductor_bot.messenger.telegram.app.send_rich", side_effect=fake_send_rich):
            await service.notify_all("hello")

        assert sent == [2]


class TestStopWiring:
    async def test_stop_paths_discard_the_topics_queue(self) -> None:
        from unittest.mock import patch

        tg_bot, _ = _make_tg_bot()
        tg_bot._sequential.drain_topic = AsyncMock(return_value=2)  # type: ignore[method-assign]
        message = MagicMock()
        message.message_thread_id = 5
        message.is_topic_message = True
        message.chat.id = 42

        with patch(
            "ductor_bot.messenger.telegram.app.handle_abort", new_callable=AsyncMock
        ) as handle_abort:
            await tg_bot._on_abort(42, message)
            tg_bot._is_for_others = MagicMock(return_value=False)  # type: ignore[method-assign]
            tg_bot._config.group_mention_only = False
            await tg_bot._on_stop(message)

        assert handle_abort.await_count == 2
        for call in handle_abort.await_args_list:
            assert await call.kwargs["discard_queue"]() == 2
        tg_bot._sequential.drain_topic.assert_awaited_with(42, 5)


@pytest.mark.parametrize(
    "text",
    [
        "/status",
        "/memory",
        "/cron",
        "/diagnose",
        "/model",
        "/model sonnet",
        "/effort",
        "/sessions",
        "/tasks",
    ],
)
async def test_existing_quick_commands_keep_orchestrator_route(text):
    tg_bot, fake = _make_tg_bot()
    orchestrator = _make_orchestrator()
    tg_bot._orchestrator = orchestrator
    message = _make_message(text=text)
    with patch(
        "ductor_bot.messenger.telegram.app.handle_command", new_callable=AsyncMock
    ) as command:
        assert await tg_bot._on_quick_command(message.chat.id, message)
    command.assert_awaited_once_with(orchestrator, fake, message)


@pytest.mark.parametrize(
    ("text", "handler_name"),
    [
        ("/where", "_handle_where"),
        ("/leave", "_handle_leave"),
        ("/showfiles", "_on_showfiles"),
    ],
)
async def test_existing_direct_quick_commands_keep_telegram_route(text, handler_name):
    tg_bot, _fake = _make_tg_bot()
    tg_bot._orchestrator = _make_orchestrator()
    handler = AsyncMock()
    message = _make_message(text=text)
    with (
        patch.object(tg_bot, handler_name, handler),
        patch(
            "ductor_bot.messenger.telegram.app.handle_command", new_callable=AsyncMock
        ) as command,
    ):
        assert await tg_bot._on_quick_command(message.chat.id, message)
    if text == "/showfiles":
        handler.assert_awaited_once_with(message)
    else:
        handler.assert_awaited_once_with(message.chat.id, message)
    command.assert_not_awaited()


@pytest.fixture
async def connected_quick_path(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ductor_bot.messenger.telegram import app, handlers
    from ductor_bot.orchestrator import commands, core
    from ductor_bot.orchestrator.registry import CommandRegistry, OrchestratorResult
    from ductor_bot.orchestrator.selectors.models import SelectorResponse

    config_file = tmp_path / "config/config.json"
    config_file.parent.mkdir()
    config_file.write_text('{"claude_accounts": []}')
    config = _make_config(user_ids=[1]).model_copy(update={"ductor_home": str(tmp_path)})
    bot, _api = _make_tg_bot(config)
    bot._bot_username = "fixture_bot"
    bot._sequential.set_bot_username("fixture_bot")
    orchestrator = core.Orchestrator.__new__(core.Orchestrator)
    orchestrator._command_registry = CommandRegistry()
    orchestrator._providers = SimpleNamespace(_known_model_ids=frozenset(), _codex_cache_fn=None)
    orchestrator._named_sessions = SimpleNamespace(get=lambda *_args: None)
    orchestrator._paths = SimpleNamespace(ductor_home=tmp_path)
    orchestrator._register_commands()

    async def route(key, text):
        return await orchestrator._route_message(
            core._MessageDispatch(key=key, text=text, cmd=text.strip().lower())
        )

    orchestrator.handle_message = route
    bot._orchestrator = orchestrator
    lock = bot._sequential.get_lock(1)
    normal_calls = []

    async def normal(_orchestrator, _key, text, **_kwargs):
        normal_calls.append((text, lock.locked()))
        return OrchestratorResult(text="synthetic conversation")

    monkeypatch.setattr(core, "normal", normal)
    selector = AsyncMock(return_value=SelectorResponse(text="synthetic selector"))
    monkeypatch.setattr(commands, "effort_selector_start", selector)
    monkeypatch.setattr(commands, "model_selector_start", selector)
    monkeypatch.setattr(commands, "switch_model", AsyncMock(return_value="synthetic switch"))
    monkeypatch.setattr(commands, "_build_status", AsyncMock(return_value="synthetic status"))
    sent = AsyncMock()
    monkeypatch.setattr(handlers, "send_rich", sent)
    monkeypatch.setattr(app, "send_rich", sent)
    for name in ("_on_showfiles", "_handle_where", "_handle_leave"):
        monkeypatch.setattr(bot, name, AsyncMock())
    quick_results = []
    quick_returned = asyncio.Event()

    async def quick(chat_id, message):
        result = await bot._on_quick_command(chat_id, message)
        quick_results.append(result)
        quick_returned.set()
        return result

    bot._sequential.set_quick_command_handler(quick)

    async def queued(message, _data):
        await bot._on_command(message)

    queued_handler = AsyncMock(side_effect=queued)

    async def sequential(message, data):
        return await bot._sequential(queued_handler, message, data)

    async def dispatch(text):
        message = Message.model_validate(
            {
                "message_id": 200,
                "date": 1000,
                "chat": {"id": 1, "type": "private"},
                "from": {"id": 1, "first_name": "Fixture", "is_bot": False},
                "text": text,
            }
        )
        return await bot._auth(sequential, message, {})

    yield SimpleNamespace(
        bot=bot,
        lock=lock,
        normal_calls=normal_calls,
        sent=sent,
        quick_results=quick_results,
        quick_returned=quick_returned,
        queued_handler=queued_handler,
        dispatch=dispatch,
    )
    await bot._secret_input.close()


@pytest.mark.parametrize(
    "text",
    [
        "/effort high",
        "/status foo",
        "/EFFORT@fixture_bot high",
        "/status@fixture_bot foo",
    ],
)
async def test_unregistered_quick_input_waits_for_existing_turn(connected_quick_path, text):
    path = connected_quick_path
    await path.lock.acquire()
    task = asyncio.create_task(path.dispatch(text))
    released = False
    try:
        await asyncio.wait_for(path.quick_returned.wait(), 1)
        assert path.quick_results == [False]
        assert path.normal_calls == []
        path.queued_handler.assert_not_awaited()
        assert not task.done()
        path.lock.release()
        released = True
        await asyncio.wait_for(task, 1)
        path.queued_handler.assert_awaited_once()
        assert path.normal_calls == [(text, True)]
    finally:
        if not released:
            path.lock.release()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "text",
    [
        "/effort",
        "/model",
        "/model sonnet",
        "/MODEL@fixture_bot sonnet",
        "/status",
        "/accounts",
        "/showfiles",
        "/where",
        "/leave",
    ],
)
async def test_registered_quick_input_still_bypasses_existing_turn(connected_quick_path, text):
    path = connected_quick_path
    await path.lock.acquire()
    try:
        await asyncio.wait_for(path.dispatch(text), 1)
        assert path.quick_results == [True]
        assert path.normal_calls == []
        path.queued_handler.assert_not_awaited()
        if text.split()[0].lower() in {"/effort", "/model", "/status", "/accounts"}:
            path.sent.assert_awaited_once()
    finally:
        path.lock.release()


async def test_version_replies_on_telegram_during_active_turn(connected_quick_path, monkeypatch):
    path = connected_quick_path
    monkeypatch.setattr("ductor_bot.orchestrator.commands.get_current_version", lambda: "9.8.7")

    async with path.lock:
        await asyncio.wait_for(path.dispatch("/version"), 1)
        path.queued_handler.assert_not_awaited()
        path.sent.assert_awaited_once()
        assert path.sent.await_args.args[2] == "Version: `9.8.7`"


@pytest.mark.parametrize("command", ["/leave", "/leave nope", "/leave -100123"])
@pytest.mark.parametrize("fail", [False, True])
async def test_leave_response_matches_handler(command, fail):
    from aiogram.exceptions import TelegramAPIError

    from ductor_bot.i18n import t
    from ductor_bot.messenger.telegram.app import leave_chat_response
    from ductor_bot.text.response_format import SEP, fmt

    tg, bot = _make_tg_bot()
    tracker = MagicMock()
    tg._chat_tracker = tracker
    bot.leave_chat = AsyncMock(return_value=True)
    if fail:
        error = TelegramAPIError(method=MagicMock(), message="forbidden")
        bot.leave_chat.side_effect = error
    expected = (
        fmt(t("telegram.leave_usage_header"), SEP, t("telegram.leave_usage"))
        if command == "/leave"
        else t("telegram.leave_invalid_id")
        if command == "/leave nope"
        else t("telegram.leave_failed", error=error)
        if fail
        else t("telegram.left_group", group_id=-100123)
    )
    assert await leave_chat_response(command, bot.leave_chat, tracker) == expected
    if command == "/leave -100123":
        bot.leave_chat.assert_awaited_once_with(-100123)
        if fail:
            tracker.record_leave.assert_not_called()
        else:
            tracker.record_leave.assert_called_once_with(-100123, "left")
    else:
        bot.leave_chat.assert_not_awaited()
        tracker.record_leave.assert_not_called()
    bot.leave_chat.reset_mock()
    tracker.reset_mock()
    message = _make_message(text=command, topic_thread_id=7)
    with patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock) as send:
        await tg._handle_leave(message.chat.id, message)
    assert send.call_args.args[2] == expected
    assert send.call_args.args[3].thread_id == 7
    assert send.call_args.args[3].reply_to_message_id == message.message_id


async def test_restart_preparation_matches_handler_and_preserves_order():
    from ductor_bot.i18n import t
    from ductor_bot.infra.restart import EXIT_RESTART
    from ductor_bot.messenger.telegram.app import prepare_restart_response
    from ductor_bot.text.response_format import SEP, fmt

    tg, _ = _make_tg_bot()
    orch = _make_orchestrator()
    tg._orchestrator = orch
    expected = fmt(t("startup.restart_header"), SEP, t("startup.restart_body"))
    with patch("ductor_bot.infra.restart.write_restart_sentinel") as sentinel:
        assert await prepare_restart_response(77, orch.paths) == expected
    sentinel.assert_called_once_with(
        77,
        t("startup.restart_default"),
        sentinel_path=orch.paths.ductor_home / "restart-sentinel.json",
    )
    events = []

    def write_sentinel(*_args, **_kwargs):
        events.append("sentinel")

    async def send(*args):
        assert tg._exit_code != EXIT_RESTART
        events.append("send")
        assert args[2] == expected

    async def stop():
        assert tg._exit_code == EXIT_RESTART
        assert tg._stop_requested
        events.append("stop")

    tg._dp.stop_polling = AsyncMock(side_effect=stop)
    with (
        patch("ductor_bot.infra.restart.write_restart_sentinel", side_effect=write_sentinel),
        patch("ductor_bot.messenger.telegram.app.send_rich", side_effect=send),
    ):
        await tg._on_restart(_make_message(chat_id=77))
    assert events == ["sentinel", "send", "stop"]


async def test_agent_commands_builder_matches_handler():
    from ductor_bot.i18n import t
    from ductor_bot.messenger.telegram.app import build_agent_commands_text
    from ductor_bot.text.response_format import SEP, fmt

    expected = fmt(
        t("agents.system_header"),
        SEP,
        "\n".join(
            [
                t("agents.telegram_explanation"),
                "",
                t("agents.commands_header"),
                t("agents.cmd_list", prefix="/"),
                t("agents.cmd_start", prefix="/"),
                t("agents.cmd_stop", prefix="/"),
                t("agents.cmd_restart", prefix="/"),
                "",
                t("agents.setup_header"),
                t("agents.setup_instruction"),
            ]
        ),
    )
    assert build_agent_commands_text() == expected
    tg, _ = _make_tg_bot()
    with patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock) as send:
        await tg._on_agent_commands(_make_message(topic_thread_id=7))
    assert send.call_args.args[2] == expected
    assert send.call_args.args[3].thread_id == 7


@pytest.mark.parametrize(
    "prompt",
    ["hello", "@codex hello", "@claude opus hello", "@opus hello", "@old hello", "@unknown hello"],
)
async def test_session_submission_response_matches_handler(prompt):
    from types import SimpleNamespace

    from ductor_bot.i18n import t
    from ductor_bot.text.response_format import SEP, fmt

    tg, _ = _make_tg_bot()
    orch = _make_orchestrator()
    tg._orchestrator = orch
    orch.resolve_session_directive.side_effect = {
        "codex": ("codex", ""),
        "claude": ("claude", ""),
        "opus": ("claude", "opus"),
    }.get
    orch.is_known_model.side_effect = "opus".__eq__
    named = SimpleNamespace(provider="codex", model="gpt-test")
    orch.get_named_session.side_effect = lambda _chat_id, name: (
        named if name in {"old", "new"} else None
    )
    orch.submit_named_session.return_value = ("task1", "new")
    orch.submit_named_followup_bg.return_value = "task2"
    expected = (
        fmt(
            t("session_notice.followup_sent", name="old"),
            SEP,
            t("session_notice.task_queued", task_id="task2"),
        )
        if prompt == "@old hello"
        else fmt(
            t("session_notice.started_title", name="new"),
            SEP,
            t(
                "session_notice.started_body",
                provider="Codex",
                model_info=" (gpt-test)",
                name="new",
            ),
        )
    )
    parsed = tg._parse_session_prompt(42, prompt)
    assert tg._submit_session_response(42, parsed, 10, 7) == expected
    if prompt == "@old hello":
        orch.submit_named_followup_bg.assert_called_once_with(42, "old", "hello", 10, 7)
        orch.submit_named_session.assert_not_called()
    else:
        call = orch.submit_named_session.call_args
        assert call.args[0] == 42
        assert call.args[1] == (prompt if prompt == "@unknown hello" else "hello")
        assert call.args[2].message_id == 10
        assert call.args[2].thread_id == 7
        assert call.args[2].provider_override == (
            "codex"
            if prompt == "@codex hello"
            else "claude"
            if prompt in {"@claude opus hello", "@opus hello"}
            else None
        )
        assert call.args[2].model_override == (
            "opus" if prompt in {"@claude opus hello", "@opus hello"} else None
        )
    orch.submit_named_session.reset_mock()
    orch.submit_named_followup_bg.reset_mock()
    with patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock) as send:
        await tg._on_session(
            _make_message(chat_id=42, text=f"/session {prompt}", topic_thread_id=7)
        )
    assert send.call_args.args[2] == expected
    assert send.call_args.args[3].thread_id == 7


@pytest.mark.parametrize(
    ("prompt", "expected_text", "expected_model"),
    [
        ("opus hello", "hello", "opus"),
        ("OpUs\t\n hello", "hello", "opus"),
        ("opus\u00a0hello", "hello", "opus"),
        ("op.us-1_2 hello", "hello", "op.us-1_2"),
        ("opus ", "", "opus"),
        ("opus", "opus", None),
        ("opus! hello", "opus! hello", None),
        ("unknown hello", "unknown hello", None),
        ("-opus hello", "-opus hello", None),
        ("1opus hello", "1opus hello", None),
        ("a" * 100_000 + "!", "a" * 100_000 + "!", None),
    ],
    ids=[
        "model",
        "mixed-case",
        "unicode-space",
        "punctuation",
        "empty-rest",
        "no-space",
        "invalid-suffix",
        "unknown",
        "invalid-start",
        "numeric-start",
        "long-no-space",
    ],
)
def test_session_model_pattern_is_explicitly_anchored_and_preserves_parsing(
    prompt, expected_text, expected_model
):
    import re

    tg, _ = _make_tg_bot()
    orch = _make_orchestrator()
    tg._orchestrator = orch
    orch.resolve_session_directive.return_value = ("claude", "")
    orch.is_known_model.side_effect = {"opus", "op.us-1_2"}.__contains__
    with patch("re.match", wraps=re.match) as match:
        parsed = tg._parse_session_prompt(42, f"@claude {prompt}")
    assert parsed == (expected_text, "claude", expected_model, None)
    # Keep the start constraint explicit for static ReDoS analysis as well as re.match.
    assert match.call_args_list[1].args[0].startswith(r"\A")


@pytest.mark.parametrize("stage", ["parse", "submit", "send"])
async def test_session_extraction_preserves_value_error_boundary(stage):
    tg, _ = _make_tg_bot()
    orch = _make_orchestrator()
    tg._orchestrator = orch
    orch.resolve_session_directive.return_value = ("codex", "")
    orch.is_known_model.return_value = False
    orch.submit_named_session.return_value = ("task1", "new")
    orch.get_named_session.return_value = None
    error = ValueError("session error")
    if stage == "parse":
        orch.resolve_session_directive.side_effect = error
    elif stage == "submit":
        orch.submit_named_session.side_effect = error
    with patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock) as send:
        if stage == "send":
            send.side_effect = [error, None]
        if stage == "parse":
            with pytest.raises(ValueError, match="session error"):
                await tg._on_session(_make_message(text="/session @codex hello"))
            send.assert_not_awaited()
        else:
            await tg._on_session(_make_message(text="/session @codex hello"))
            assert send.call_args.args[2] == "session error"
            assert send.await_count == (2 if stage == "send" else 1)


@pytest.mark.parametrize(
    ("method", "keyboard"),
    [
        ("_on_help", False),
        ("_on_agent_commands", False),
        ("_on_info", True),
        ("_on_showfiles", True),
        ("_show_welcome", True),
        ("_on_accounts", True),
    ],
)
async def test_command_sync_direct_reply_paths_record_and_bind(tmp_path, method, keyboard):
    from ductor_bot.chat_log.events import EventHub
    from ductor_bot.chat_log.history import HistoryStore
    from ductor_bot.chat_log.recorder import HistoryRecorder
    from ductor_bot.orchestrator.selectors.models import Button, ButtonGrid, SelectorResponse

    bot, _ = _make_tg_bot()
    orch = _make_orchestrator()
    orch.paths.ductor_home = tmp_path
    store = HistoryStore(tmp_path / "history")
    orch._history_recorder = HistoryRecorder(store, EventHub())
    bot._orchestrator = orch
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Next", callback_data="sf:")]]
    )

    async def sent(_bot, _chat, _text, opts):
        if opts.reply_markup is not None:
            await opts.on_keyboard(88, opts.reply_markup, "Actual reply")
        return True

    with (
        patch("ductor_bot.messenger.telegram.app.send_rich", side_effect=sent),
        patch("ductor_bot.cli.auth.check_all_auth", return_value={}),
        patch(
            "ductor_bot.messenger.telegram.app.file_browser_start",
            AsyncMock(return_value=("Files", markup)),
        ),
        patch(
            "ductor_bot.orchestrator.selectors.account_selector.account_selector_start",
            AsyncMock(
                return_value=SelectorResponse(
                    "Accounts", ButtonGrid([[Button("Refresh", "acs:r")]])
                )
            ),
        ),
    ):
        await getattr(bot, method)(_make_message(text="/test", topic_thread_id=7))
    entries = await store.read("1.7")
    assert len(entries) == 1
    assert entries[0].source == "telegram"
    if keyboard:
        meta = (await store.metadata("1.7"))[entries[0].id]
        assert meta["buttons"]
        assert meta["telegram_message_id"] == 88


usage_bot = usage_contract.usage_bot


@pytest.mark.parametrize("failure", [None, "bad_request", "network"])
async def test_command_sync_usage_binds_only_successful_keyboard_edit(usage_bot, tmp_path, failure):
    from ductor_bot.chat_log.events import EventHub
    from ductor_bot.chat_log.history import HistoryStore
    from ductor_bot.chat_log.recorder import HistoryRecorder

    path = usage_bot
    store = HistoryStore(tmp_path / "history")
    path.bot._orchestrator._history_recorder = HistoryRecorder(store, EventHub())
    if failure == "bad_request":
        path.api.edit_message_text.side_effect = TelegramBadRequest(MagicMock(), "cannot edit")
    elif failure == "network":
        path.api.edit_message_text.side_effect = OSError("offline")
    await path.bot._on_usage(usage_contract.message("/usage"))
    entries = await store.read("1")
    assert len(entries) == 1
    meta = (await store.metadata("1"))[entries[0].id]
    assert meta["buttons"][0][0]["callback_data"] == "usg:refresh"
    if failure is None:
        assert meta["telegram_message_id"] == 400
    else:
        assert "telegram_message_id" not in meta
    assert meta["selector_revision"] == 1


@pytest.mark.parametrize("method", ["_handle_where", "_handle_leave", "_on_session", "_on_restart"])
async def test_command_sync_remaining_direct_acknowledgements(tmp_path, method):
    from ductor_bot.chat_log.events import EventHub
    from ductor_bot.chat_log.history import HistoryStore
    from ductor_bot.chat_log.recorder import HistoryRecorder

    bot, _ = _make_tg_bot()
    orch = _make_orchestrator()
    store = HistoryStore(tmp_path / "history")
    orch._history_recorder = HistoryRecorder(store, EventHub())
    bot._orchestrator = orch
    bot._format_where = MagicMock(return_value="Where")
    bot._build_session_help = MagicMock(return_value="Session help")
    bot._dp.stop_polling = AsyncMock()
    msg = _make_message(text="/session", topic_thread_id=7)
    with (
        patch("ductor_bot.messenger.telegram.app.send_rich", new_callable=AsyncMock) as send,
        patch(
            "ductor_bot.messenger.telegram.app.leave_chat_response", AsyncMock(return_value="Left")
        ),
        patch(
            "ductor_bot.messenger.telegram.app.prepare_restart_response",
            AsyncMock(return_value="Restarting"),
        ),
    ):
        if method.startswith("_handle_"):
            await getattr(bot, method)(1, msg)
        else:
            await getattr(bot, method)(msg)
    rows = await store.read("1.7")
    assert len(rows) == 1
    assert rows[0].text == send.call_args.args[2]


@pytest.mark.parametrize("failure", ["screen", "binding"])
async def test_command_sync_usage_recording_failures_do_not_replace_telegram_reply(
    usage_bot, tmp_path, monkeypatch, failure
):
    from ductor_bot.chat_log.events import EventHub
    from ductor_bot.chat_log.history import HistoryStore
    from ductor_bot.chat_log.recorder import HistoryRecorder

    path = usage_bot
    store = HistoryStore(tmp_path / "history")
    path.bot._orchestrator._history_recorder = HistoryRecorder(store, EventHub())
    method = "record_selector_response" if failure == "screen" else "bind_telegram_message"
    monkeypatch.setattr(store, method, AsyncMock(side_effect=OSError("disk offline")))
    await path.bot._on_usage(usage_contract.message("/usage"))
    assert path.api.edit_message_text.await_count == 1
    call = path.api.edit_message_text.call_args.kwargs
    assert call["reply_markup"].inline_keyboard[0][0].callback_data == "usg:refresh"
    assert call["text"] != usage_contract.t("usage.error")


@pytest.mark.parametrize("full", [False, True])
async def test_named_callback_full_reply_file_delivery(tmp_path, full):
    from types import SimpleNamespace

    from ductor_bot.messenger.telegram.sender import send_rich
    from ductor_bot.orchestrator.registry import OrchestratorResult
    from ductor_bot.session.key import SessionKey

    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    for path in (a, b):
        path.write_text(path.name)
    bot, api = _make_tg_bot()
    bot._orchestrator = _make_orchestrator()
    bot.file_roots = MagicMock(return_value=[tmp_path])
    sent = SimpleNamespace(message_id=123)
    api.send_message.return_value = sent
    api.edit_message_reply_markup.return_value = sent
    api.send_document = AsyncMock(return_value=sent)
    tag = "**[worker | claude]**\n"
    text = f"{tag}Final. <file:{b}><file:{b}> [button:New]"
    full_text = (
        f"{tag}Before <file:{a}>\n\nFinal. <file:{b}><file:{b}> [button:New]" if full else ""
    )
    result = OrchestratorResult(text=text, full_text=full_text)
    key = SessionKey.telegram(1, 7)
    with (
        patch(
            "ductor_bot.orchestrator.flows.named_session_streaming", AsyncMock(return_value=result)
        ) as named,
        patch("ductor_bot.messenger.telegram.app.send_rich", wraps=send_rich) as rich,
    ):
        await bot._handle_ns_callback(key, "ns:worker:Yes", thread_id=7)
    named.assert_awaited_once_with(bot._orch, key, "worker", "Yes")
    rich.assert_awaited_once()
    assert rich.await_args.args[2] == (tag + "Final.  [button:New]" if full else text)
    assert [Path(call.kwargs["document"].path) for call in api.send_document.await_args_list] == (
        [a, b] if full else [b, b]
    )
    assert all(call.kwargs["message_thread_id"] == 7 for call in api.send_document.await_args_list)
    assert api.send_message.await_args.kwargs["text"] == "<b>[worker | claude]</b>\nFinal."
    keyboard = api.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert [
        (button.text, button.callback_data) for row in keyboard.inline_keyboard for button in row
    ] == [("New", "New")]
