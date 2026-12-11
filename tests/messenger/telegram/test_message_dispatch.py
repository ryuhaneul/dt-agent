"""Unit tests for Telegram message dispatch helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ductor_bot.messenger.telegram.message_dispatch import (
    _REACTION_DEFAULT,
    _REACTION_SYSTEM,
    _REACTION_THINKING,
    NonStreamingDispatch,
    ReactionTracker,
    StreamingDispatch,
    run_non_streaming_message,
    run_streaming_message,
)
from ductor_bot.orchestrator.registry import OrchestratorResult
from ductor_bot.session.key import SessionKey


def _make_bot() -> MagicMock:
    bot = MagicMock()
    bot.set_message_reaction = AsyncMock()
    return bot


def _emitted_emojis(bot: MagicMock) -> list[str | None]:
    """Extract the emoji arg from each set_message_reaction call.

    Returns None for "clear" calls (empty reaction list) and the emoji
    string otherwise. Assumes every call had exactly one ReactionTypeEmoji.
    """
    out: list[str | None] = []
    for call in bot.set_message_reaction.call_args_list:
        reactions = call.kwargs.get("reaction", [])
        if not reactions:
            out.append(None)
        else:
            out.append(reactions[0].emoji)
    return out


async def test_reaction_tracker_disabled_is_noop() -> None:
    bot = _make_bot()
    tracker = ReactionTracker(bot, chat_id=1, message_id=42, enabled=False)

    await tracker.set_thinking()
    await tracker.set_tool("Read")
    await tracker.set_system()
    await tracker.clear()

    bot.set_message_reaction.assert_not_awaited()


async def test_reaction_tracker_stages_map_to_emoji() -> None:
    bot = _make_bot()
    tracker = ReactionTracker(bot, chat_id=1, message_id=42, enabled=True)

    await tracker.set_thinking()
    await tracker.set_tool("Read")  # 👀
    await tracker.set_tool("Edit")  # ✍️
    await tracker.set_tool("Bash")  # 👨‍💻
    await tracker.set_tool("UnknownTool")  # fallback → default (🤔)
    await tracker.set_system()
    await tracker.clear()

    emitted = _emitted_emojis(bot)
    assert emitted == [
        _REACTION_THINKING,
        "\U0001f440",
        "✍️",
        "\U0001f468‍\U0001f4bb",
        _REACTION_DEFAULT,
        _REACTION_SYSTEM,
        None,  # clear emits empty reaction list
    ]


async def test_reaction_tracker_dedups_consecutive_same_stage() -> None:
    bot = _make_bot()
    tracker = ReactionTracker(bot, chat_id=1, message_id=42, enabled=True)

    await tracker.set_thinking()
    await tracker.set_thinking()  # dedup: no second call
    await tracker.set_thinking()  # dedup: no third call

    assert bot.set_message_reaction.await_count == 1


async def test_reaction_tracker_swallows_errors() -> None:
    bot = _make_bot()
    bot.set_message_reaction.side_effect = RuntimeError("bad request")
    tracker = ReactionTracker(bot, chat_id=1, message_id=42, enabled=True)

    # Must not raise despite the underlying call raising.
    await tracker.set_thinking()
    await tracker.set_tool("Edit")
    await tracker.clear()

    # Every call still attempted the bot API — it just did not propagate.
    assert bot.set_message_reaction.await_count >= 1


async def test_non_streaming_reacts_on_trigger_message_not_reply_to() -> None:
    """Reaction tracking anchors on the current user trigger in both streaming and non-streaming paths."""
    bot = _make_bot()

    trigger = MagicMock()
    trigger.message_id = 777  # user's current message

    replied_to = MagicMock()
    replied_to.message_id = 123  # prior bot message the user replied to

    scene = MagicMock()
    scene.status_reaction = True
    scene.technical_footer = False

    orchestrator = MagicMock()
    result = MagicMock()
    result.text = "reply"
    result.model_name = None
    orchestrator.handle_message = AsyncMock(return_value=result)

    dispatch = NonStreamingDispatch(
        bot=bot,
        orchestrator=orchestrator,
        key=SessionKey(chat_id=1),
        text="hello",
        allowed_roots=[Path("/tmp")],
        message=trigger,
        reply_to=replied_to,
        scene_config=scene,
    )

    with (
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_rich",
            new_callable=AsyncMock,
        ),
        patch("ductor_bot.messenger.telegram.message_dispatch.TypingContext") as typing_ctx,
    ):
        typing_ctx.return_value.__aenter__ = AsyncMock()
        typing_ctx.return_value.__aexit__ = AsyncMock()
        await run_non_streaming_message(dispatch)

    # Every reaction call must target the trigger message, never reply_to.
    assert bot.set_message_reaction.await_count >= 1
    for call in bot.set_message_reaction.call_args_list:
        assert call.kwargs["message_id"] == 777, (
            f"expected reaction on trigger (777), got {call.kwargs['message_id']}"
        )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))


async def test_streaming_reasoning_only_still_sends_final_answer() -> None:
    """Reasoning text must never suppress the final Telegram answer."""
    from ductor_bot.config import StreamingConfig

    bot = _make_bot()
    bot.send_message = AsyncMock(return_value=MagicMock())
    message = MagicMock()
    message.message_id = 55

    editor = MagicMock()
    editor.has_content = False
    editor.append_text = AsyncMock()
    editor.append_tool = AsyncMock()
    editor.append_system = AsyncMock()
    editor.finalize = AsyncMock()

    orch = MagicMock()

    async def _handle_streaming(*_args, **kwargs):
        await kwargs["on_reasoning_delta"]("I am thinking through the patch")
        return OrchestratorResult(text="Final answer delivered")

    orch.handle_message_streaming = AsyncMock(side_effect=_handle_streaming)

    dispatch = StreamingDispatch(
        bot=bot,
        orchestrator=orch,
        message=message,
        key=SessionKey(chat_id=1),
        text="hello",
        streaming_cfg=StreamingConfig(
            show_reasoning_stream=True,
            show_tool_progress=True,
            show_thinking_indicator=False,
        ),
        allowed_roots=[Path("/tmp")],
    )

    with (
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.create_stream_editor",
            return_value=editor,
        ),
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_rich",
            new_callable=AsyncMock,
        ) as send_rich_mock,
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_files_from_text",
            new_callable=AsyncMock,
        ) as send_files_mock,
        patch("ductor_bot.messenger.telegram.message_dispatch.TypingContext") as typing_ctx,
    ):
        typing_ctx.return_value.__aenter__ = AsyncMock()
        typing_ctx.return_value.__aexit__ = AsyncMock()

        result = await run_streaming_message(dispatch)

    assert result == "Final answer delivered"
    send_rich_mock.assert_awaited_once()
    assert send_rich_mock.await_args.args[2] == "Final answer delivered"
    send_files_mock.assert_not_awaited()


async def test_streaming_tool_progress_can_be_disabled() -> None:
    from ductor_bot.config import StreamingConfig

    bot = _make_bot()
    message = MagicMock()
    message.message_id = 77

    editor = MagicMock()
    editor.has_content = False
    editor.append_text = AsyncMock()
    editor.append_tool = AsyncMock()
    editor.append_system = AsyncMock()
    editor.finalize = AsyncMock()

    orch = MagicMock()

    async def _handle_streaming(*_args, **kwargs):
        await kwargs["on_tool_activity"]("Read")
        return OrchestratorResult(text="done", stream_fallback=True)

    orch.handle_message_streaming = AsyncMock(side_effect=_handle_streaming)

    dispatch = StreamingDispatch(
        bot=bot,
        orchestrator=orch,
        message=message,
        key=SessionKey(chat_id=1),
        text="hello",
        streaming_cfg=StreamingConfig(show_tool_progress=False),
        allowed_roots=[Path("/tmp")],
    )

    with (
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.create_stream_editor",
            return_value=editor,
        ),
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_rich",
            new_callable=AsyncMock,
        ),
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_files_from_text",
            new_callable=AsyncMock,
        ),
        patch("ductor_bot.messenger.telegram.message_dispatch.TypingContext") as typing_ctx,
    ):
        typing_ctx.return_value.__aenter__ = AsyncMock()
        typing_ctx.return_value.__aexit__ = AsyncMock()
        await run_streaming_message(dispatch)

    editor.append_tool.assert_not_awaited()


@pytest.mark.parametrize("append_mode", [False, True], ids=["edit", "append"])
@pytest.mark.parametrize(
    ("named", "outcome"),
    [
        (False, "error"),
        (True, "error"),
        (False, "success"),
        (True, "success"),
        (False, "empty_error"),
        (True, "empty_error"),
        (False, "sigkill"),
        (False, "exit_after_answer"),
        (True, "exit_after_answer"),
    ],
)
async def test_streaming_final_delivery(append_mode: bool, named: bool, outcome: str) -> None:
    from ductor_bot.config import StreamingConfig

    bot = _make_bot()
    sent = MagicMock(message_id=123)
    bot.send_message = AsyncMock(return_value=sent)
    bot.edit_message_text = AsyncMock(return_value=sent)
    message = MagicMock(message_id=55)
    message.answer = AsyncMock(return_value=sent)
    orch = MagicMock()
    tag = "**[named | claude]**\n" if named else ""
    streamed = outcome != "empty_error"
    error = outcome in {"error", "empty_error"}
    fallback = outcome == "sigkill"
    notice = "CLI exited after answer" if outcome == "exit_after_answer" else ""
    text = tag + ("Error details" if error or fallback else "Answer")

    async def handle_streaming(*_args, **kwargs):
        if streamed:
            await kwargs["on_text_delta"](tag + "Answer")
            await kwargs["on_tool_activity"]("Read")
            message.answer.assert_awaited_once()
        return OrchestratorResult(
            text=text, error_reply=error, stream_fallback=fallback, exit_notice=notice
        )

    orch.handle_message_streaming = AsyncMock(side_effect=handle_streaming)
    dispatch = StreamingDispatch(
        bot=bot,
        orchestrator=orch,
        message=message,
        key=SessionKey(chat_id=1),
        text="@named hello" if named else "hello",
        streaming_cfg=StreamingConfig(append_mode=append_mode, show_tool_progress=False),
        allowed_roots=[Path("/tmp")],
    )

    with (
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_rich",
            new_callable=AsyncMock,
        ) as send_rich_mock,
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_files_from_text",
            new_callable=AsyncMock,
        ) as send_files_mock,
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_exit_notice",
            new_callable=AsyncMock,
        ) as send_notice_mock,
        patch("ductor_bot.messenger.telegram.message_dispatch.TypingContext") as typing_ctx,
    ):
        typing_ctx.return_value.__aenter__ = AsyncMock()
        typing_ctx.return_value.__aexit__ = AsyncMock()
        assert await run_streaming_message(dispatch) == text

    if error or fallback:
        send_rich_mock.assert_awaited_once()
        assert send_rich_mock.await_args.args[2] == text
        send_files_mock.assert_not_awaited()
    else:
        send_rich_mock.assert_not_awaited()
        send_files_mock.assert_awaited_once()
        assert send_files_mock.await_args.args[2] == text
    send_notice_mock.assert_awaited_once_with(bot, 1, notice, thread_id=None)


@pytest.mark.parametrize(
    "outcome",
    ["error", "empty_error", "sigkill", "retry_success", "retry_exit_after_answer", "success"],
)
async def test_edit_streaming_completion_marker(outcome: str) -> None:
    from ductor_bot.config import StreamingConfig
    from ductor_bot.messenger.telegram.sender import send_rich

    bot = _make_bot()
    sent = MagicMock(message_id=123)
    bot.send_message = AsyncMock(return_value=sent)
    bot.edit_message_text = AsyncMock(return_value=sent)
    message = MagicMock(message_id=55)
    message.answer = AsyncMock(return_value=sent)
    orch = MagicMock()
    error = outcome in {"error", "empty_error", "sigkill"}
    fallback = outcome in {"sigkill", "retry_success", "retry_exit_after_answer"}
    notice = "CLI exited after answer" if outcome == "retry_exit_after_answer" else ""
    text = "Error details" if error else "Answer"
    if outcome == "sigkill":
        text = "Execution was interrupted. Please send the same request again."
    if outcome in {"retry_success", "retry_exit_after_answer"}:
        text = "Recovered answer"

    async def handle_streaming(*_args, **kwargs):
        if outcome != "empty_error":
            await kwargs["on_text_delta"]("Answer")
        return OrchestratorResult(
            text=text, error_reply=error, stream_fallback=fallback, exit_notice=notice
        )

    orch.handle_message_streaming = AsyncMock(side_effect=handle_streaming)
    dispatch = StreamingDispatch(
        bot=bot,
        orchestrator=orch,
        message=message,
        key=SessionKey(chat_id=1),
        text="hello",
        streaming_cfg=StreamingConfig(append_mode=False, show_tool_progress=False),
        allowed_roots=[Path("/tmp")],
    )

    with (
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_rich",
            new_callable=AsyncMock,
            wraps=send_rich if outcome == "sigkill" else None,
        ) as send_rich_mock,
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_files_from_text",
            new_callable=AsyncMock,
        ) as send_files_mock,
        patch(
            "ductor_bot.messenger.telegram.message_dispatch.send_exit_notice",
            new_callable=AsyncMock,
        ) as send_notice_mock,
        patch("ductor_bot.messenger.telegram.message_dispatch.TypingContext") as typing_ctx,
    ):
        typing_ctx.return_value.__aenter__ = AsyncMock()
        typing_ctx.return_value.__aexit__ = AsyncMock()
        assert await run_streaming_message(dispatch) == text

    if outcome == "sigkill":
        bot.send_message.assert_awaited_once()
        assert bot.send_message.await_args.kwargs["text"] == text
    elif error:
        bot.send_message.assert_not_awaited()
    else:
        bot.send_message.assert_awaited_once()
        assert bot.send_message.await_args.kwargs["text"].startswith("✓ Done")

    if error or fallback:
        send_rich_mock.assert_awaited_once()
        assert send_rich_mock.await_args.args[2] == text
        send_files_mock.assert_not_awaited()
    else:
        send_rich_mock.assert_not_awaited()
        send_files_mock.assert_awaited_once()
        assert send_files_mock.await_args.args[2] == text
    send_notice_mock.assert_awaited_once_with(bot, 1, notice, thread_id=None)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
async def test_streaming_full_reply_file_delivery(tmp_path, full, fallback):
    from ductor_bot.config import StreamingConfig
    from ductor_bot.messenger.telegram.sender import send_rich

    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    for path in (a, b):
        path.write_text(path.name)
    bot = _make_bot()
    sent = MagicMock(message_id=123)
    bot.send_message = AsyncMock(return_value=sent)
    bot.edit_message_text = AsyncMock(return_value=sent)
    bot.edit_message_reply_markup = AsyncMock(return_value=sent)
    bot.send_document = AsyncMock(return_value=sent)
    message = MagicMock(message_id=55)
    message.answer = AsyncMock(return_value=sent)
    orch = MagicMock()
    text = f"Final. <file:{b}><file:{b}> [button:New]"
    prefix = f"Before <file:{a}>"
    observer = AsyncMock()

    async def handle_streaming(*_args, **kwargs):
        if not fallback:
            await kwargs["on_text_delta"](prefix)
            await kwargs["on_tool_activity"]("Read")
            await kwargs["on_text_delta"](text)
        return OrchestratorResult(text=text, full_text=f"{prefix}\n\n{text}" if full else "")

    orch.handle_message_streaming = AsyncMock(side_effect=handle_streaming)
    dispatch = StreamingDispatch(
        bot=bot,
        orchestrator=orch,
        message=message,
        key=SessionKey.telegram(1, 7),
        text="hello",
        streaming_cfg=StreamingConfig(show_tool_progress=False),
        allowed_roots=[tmp_path],
        thread_id=7,
    )
    with (
        patch("ductor_bot.messenger.telegram.message_dispatch.send_rich", wraps=send_rich) as rich,
        patch(
            "ductor_bot.messenger.telegram.message_dispatch._file_observer", return_value=observer
        ),
        patch("ductor_bot.messenger.telegram.message_dispatch.TypingContext") as typing_ctx,
    ):
        typing_ctx.return_value.__aenter__ = AsyncMock()
        typing_ctx.return_value.__aexit__ = AsyncMock()
        assert await run_streaming_message(dispatch) == text
    expected = [a, b] if full else [b, b]
    assert [
        Path(call.kwargs["document"].path) for call in bot.send_document.await_args_list
    ] == expected
    assert [call.args[0] for call in observer.await_args_list] == expected
    assert all(call.kwargs["message_thread_id"] == 7 for call in bot.send_document.await_args_list)
    if fallback:
        rich.assert_awaited_once()
        assert rich.await_args.args[2] == ("Final.  [button:New]" if full else text)
        assert bot.send_message.await_args.kwargs["text"] == "Final."
        keyboard = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        assert [
            (button.text, button.callback_data)
            for row in keyboard.inline_keyboard
            for button in row
        ] == [("New", "New")]
    else:
        rich.assert_not_awaited()
