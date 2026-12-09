"""Message and command handler functions for the Telegram bot."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from ductor_bot.i18n import t
from ductor_bot.messenger.telegram.buttons import serialize_keyboard
from ductor_bot.messenger.telegram.callbacks import (
    button_grid_to_markup,
    recorded_keyboard_observer,
)
from ductor_bot.messenger.telegram.sender import SendRichOpts, send_exit_notice, send_rich
from ductor_bot.messenger.telegram.topic import (
    TopicNameCache,
    get_session_key,
    get_thread_id,
)
from ductor_bot.messenger.telegram.typing import TypingContext
from ductor_bot.session.key import SessionKey
from ductor_bot.text.response_format import new_session_text, stop_text

if TYPE_CHECKING:
    from aiogram import Bot
    from aiogram.types import InlineKeyboardMarkup, Message

    from ductor_bot.chat_log.recorder import HistoryRecorder
    from ductor_bot.orchestrator.core import Orchestrator

logger = logging.getLogger(__name__)


async def record_command_reply(
    orchestrator: Orchestrator | None,
    key: SessionKey,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> str | None:
    """Optional history failures must not replace a native Telegram command reply."""
    from ductor_bot.chat_log.ids import to_tid

    recorder: HistoryRecorder | None = getattr(orchestrator, "_history_recorder", None)
    try:
        if recorder is None or to_tid(key) in recorder.blocked:
            return None
        entry = await recorder.direct_result(
            key, text, serialize_keyboard(markup) if markup is not None else None
        )
    except Exception as exc:
        logger.warning("Native command history failed: %s", type(exc).__name__)
        return None
    else:
        return entry.id


async def command_reply_options(  # noqa: PLR0913 -- native delivery context and existing entry
    orchestrator: Orchestrator | None,
    bot: Bot,
    key: SessionKey,
    text: str,
    opts: SendRichOpts,
    *,
    entry_id: str | None = None,
) -> SendRichOpts:
    recorder: HistoryRecorder | None = getattr(orchestrator, "_history_recorder", None)
    if recorder is None:
        return opts
    if not isinstance(entry_id, str):
        entry_id = await record_command_reply(orchestrator, key, text, opts.reply_markup)
    if entry_id is None:
        return opts
    observer = recorded_keyboard_observer(recorder._history, bot, key, entry_id)

    async def record(
        message_id: int, markup: InlineKeyboardMarkup, html_text: str | None = None
    ) -> None:
        from ductor_bot.chat_log.ids import to_tid

        if to_tid(key) not in recorder.blocked:
            await observer(message_id, markup, html_text)

    return replace(opts, on_keyboard=record, on_file=recorder._history.file_observer(key, entry_id))


def interrupt_response(orchestrator: Orchestrator, chat_id: int) -> str:
    """Interrupt active processes and return feedback without sending it."""
    interrupted = orchestrator.interrupt(chat_id)
    logger.info("Interrupt requested interrupted=%d", interrupted)
    return t("interrupt.done", count=interrupted) if interrupted else t("interrupt.nothing")


async def abort_all_response(
    orchestrator: Orchestrator,
    abort_all_callback: Callable[[], Awaitable[int]] | None = None,
) -> str:
    """Stop this agent and its peers, returning feedback without sending it."""
    # Kill all local processes (across all chats/transports)
    killed = await orchestrator.abort_all()

    # Kill processes on all other agents via the supervisor callback
    if abort_all_callback is not None:
        killed += await abort_all_callback()

    logger.info("Abort ALL requested killed=%d", killed)
    return t("abort_all.done", count=killed) if killed else t("abort_all.nothing")


async def new_session_response(
    reset_provider: Callable[[SessionKey], Awaitable[str]],
    key: SessionKey,
    text: str,
    topic_names: TopicNameCache | None = None,
) -> str:
    """Resolve /new's optional topic, reset it, and return feedback without sending it.

    The caller supplies the reset operation so Telegram can retain its typing
    indicator around the reset alone. Unknown topics never start that operation.
    """
    parts = text.split(None, 1)
    topic_arg = parts[1].strip() if len(parts) > 1 else ""
    if topic_arg.startswith("@") and topic_names is not None:
        topic_name = topic_arg[1:]
        topic_id = topic_names.find_by_name(key.chat_id, topic_name)
        if topic_id is None:
            return t("new.topic_not_found", name=topic_name)
        target = SessionKey(chat_id=key.chat_id, topic_id=topic_id)
        resolved_name = topic_names.get(key.chat_id, topic_id) or t(
            "sessions.topic_fallback", id=topic_id
        )
        provider = await reset_provider(target)
        return t("new.topic_reset", name=resolved_name, provider=provider)
    provider = await reset_provider(key)
    return new_session_text(provider)


async def handle_interrupt(
    orchestrator: Orchestrator | None,
    bot: Bot,
    *,
    chat_id: int,
    message: Message,
) -> bool:
    """Send SIGINT to active CLI processes (soft interrupt, like pressing ESC).

    Returns True if handled, False if orchestrator not ready.
    """
    if orchestrator is None:
        return False

    msg = interrupt_response(orchestrator, chat_id)
    await send_rich(
        bot,
        chat_id,
        msg,
        await command_reply_options(
            orchestrator,
            bot,
            SessionKey.telegram(chat_id, get_thread_id(message)),
            msg,
            SendRichOpts(reply_to_message_id=message.message_id, thread_id=get_thread_id(message)),
        ),
    )
    return True


async def handle_abort(
    orchestrator: Orchestrator | None,
    bot: Bot,
    *,
    chat_id: int,
    message: Message,
    discard_queue: Callable[[], Awaitable[int]] | None = None,
) -> bool:
    """Discard the topic's queued messages, kill its active CLI processes and send feedback.

    *discard_queue* drops the messages waiting in this topic and returns how many. It runs
    first: killing the running turn frees the session lock, which would start the next
    waiting message.

    Returns True if handled, False if orchestrator not ready.
    """
    if orchestrator is None:
        return False

    thread_id = get_thread_id(message)
    discarded = await discard_queue() if discard_queue is not None else 0
    killed = await orchestrator.abort(chat_id, topic_id=thread_id)
    logger.info(
        "Abort requested chat=%d topic=%s killed=%d discarded=%d",
        chat_id,
        thread_id,
        killed,
        discarded,
    )
    text = stop_text(bool(killed), orchestrator.active_provider_name, discarded)
    await send_rich(
        bot,
        chat_id,
        text,
        await command_reply_options(
            orchestrator,
            bot,
            SessionKey.telegram(chat_id, get_thread_id(message)),
            text,
            SendRichOpts(reply_to_message_id=message.message_id, thread_id=get_thread_id(message)),
        ),
    )
    return True


async def handle_abort_all(
    orchestrator: Orchestrator | None,
    bot: Bot,
    *,
    chat_id: int,
    message: Message,
    abort_all_callback: Callable[[], Awaitable[int]] | None = None,
) -> bool:
    """Kill active CLI processes on THIS agent AND all other agents.

    Returns True if handled, False if orchestrator not ready.
    """
    if orchestrator is None:
        return False

    text = await abort_all_response(orchestrator, abort_all_callback)
    await send_rich(
        bot,
        chat_id,
        text,
        await command_reply_options(
            orchestrator,
            bot,
            SessionKey.telegram(chat_id, get_thread_id(message)),
            text,
            SendRichOpts(reply_to_message_id=message.message_id, thread_id=get_thread_id(message)),
        ),
    )
    return True


async def handle_command(orchestrator: Orchestrator, bot: Bot, message: Message) -> None:
    """Route an orchestrator command (e.g. /status, /model)."""
    if not message.text:
        return
    key = get_session_key(message)
    chat_id = key.chat_id
    thread_id = get_thread_id(message)
    logger.info("Command dispatched cmd=%s", message.text.strip()[:40])
    async with TypingContext(bot, chat_id, thread_id=thread_id):
        result = await orchestrator.handle_message(key, message.text.strip())
    try:
        markup = button_grid_to_markup(result.buttons) if result.buttons else None
        await send_rich(
            bot,
            chat_id,
            result.text,
            await command_reply_options(
                orchestrator,
                bot,
                SessionKey.telegram(chat_id, get_thread_id(message)),
                result.text,
                SendRichOpts(
                    reply_to_message_id=message.message_id,
                    reply_markup=markup,
                    thread_id=thread_id,
                ),
                entry_id=getattr(result, "_chat_log_entry_id", None),
            ),
        )
    finally:
        await send_exit_notice(bot, chat_id, result.exit_notice, thread_id=thread_id)


async def handle_new_session(
    orchestrator: Orchestrator,
    bot: Bot,
    message: Message,
    topic_names: TopicNameCache | None = None,
) -> None:
    """Handle ``/new`` and ``/new @topicname``.

    Plain ``/new`` resets the current session (the topic session if sent
    inside a topic, the main session otherwise).

    ``/new @topicname`` resets the named topic's session without entering
    the topic.  The topic is resolved via ``TopicNameCache``.
    """
    logger.info("Session reset requested")
    chat_id = message.chat.id
    thread_id = get_thread_id(message)
    text = (message.text or "").strip()

    async def reset_provider(key: SessionKey) -> str:
        async with TypingContext(bot, chat_id, thread_id=thread_id):
            return await orchestrator.reset_active_provider_session(key)

    response = await new_session_response(
        reset_provider, get_session_key(message), text, topic_names
    )
    await send_rich(
        bot,
        chat_id,
        response,
        await command_reply_options(
            orchestrator,
            bot,
            SessionKey.telegram(chat_id, get_thread_id(message)),
            response,
            SendRichOpts(reply_to_message_id=message.message_id, thread_id=thread_id),
        ),
    )


def strip_mention(text: str, bot_username: str | None) -> str:
    """Remove @botusername from message text (case-insensitive)."""
    if not bot_username:
        return text
    tag = f"@{bot_username}"
    lower = text.lower()
    if tag in lower:
        idx = lower.index(tag)
        stripped = (text[:idx] + text[idx + len(tag) :]).strip()
        return stripped or text
    return text


def build_reply_prompt(message: Message, user_text: str) -> str:
    """Prefix *user_text* with the cited message of a Telegram reply (#135).

    When the user replies to a message, the quoted text is prepended with
    explicit labels so the agent can tell the citation from the new message::

        The user is replying to this quoted message:
        > <quoted text>

        The user's message:
        <user_text>

    Prefers the user-selected quote fragment (Bot API 7.0+) over the full
    replied-to body. Returns *user_text* unchanged when the message is not a
    reply or the cited message carries no text — e.g. forum-topic service
    messages or media-only replies without a caption.
    """
    cited = _cited_reply_text(message)
    if cited is None:
        return user_text
    quoted = "\n".join(f"> {line}" for line in cited.splitlines())
    return (
        f"The user is replying to this quoted message:\n{quoted}\n\n"
        f"The user's message:\n{user_text}"
    )


def prepend_reply_to_media(message: Message, media_prompt: str) -> str:
    """Prefix a media prompt with the cited reply message (#135).

    For non-text replies (voice/photo/video/...), the user's actual reply is the
    attachment, so the quoted text plus an explicit attachment-type note is
    prepended ahead of the ``[INCOMING FILE]`` block — e.g. a voicemail reply to
    a cron brief. Returns *media_prompt* unchanged when the message is not a
    reply or the cited message has no text (forum-topic service messages).
    """
    cited = _cited_reply_text(message)
    if cited is None:
        return media_prompt
    quoted = "\n".join(f"> {line}" for line in cited.splitlines())
    label = _reply_attachment_label(message)
    return (
        f"The user is replying to this quoted message:\n{quoted}\n\n"
        f"Their reply is {label} (the attached file below).\n\n{media_prompt}"
    )


def _cited_reply_text(message: Message) -> str | None:
    """Return the cited text of a Telegram reply, or ``None`` when absent.

    Prefers the user-selected quote fragment over the full replied-to body
    (text or caption); returns ``None`` for non-replies and text-less cited
    messages (forum-topic service messages, media-only replies).
    """
    quote = message.quote
    cited: str | None
    if quote is not None and quote.text:
        cited = quote.text
    else:
        replied = message.reply_to_message
        cited = (replied.text or replied.caption) if replied is not None else None
    if not cited or not cited.strip():
        return None
    return cited.strip()


def _reply_attachment_label(message: Message) -> str:
    """Human-readable label for the attachment type, matching ``_resolve_media``."""
    labels = (
        (message.photo, "an image"),
        (message.document, "a document"),
        (message.voice, "a voice message"),
        (message.audio, "an audio file"),
        (message.video, "a video"),
        (message.video_note, "a video note"),
        (message.sticker, "a sticker"),
    )
    return next((label for value, label in labels if value), "a file")
