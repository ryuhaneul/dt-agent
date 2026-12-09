"""Telegram delivery adapter for the MessageBus.

Translates :class:`Envelope` instances into Telegram messages using
the formatting logic that was previously spread across
``bot/result_delivery.py``.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramRetryAfter

from ductor_bot.bus.cron_sanitize import sanitize_cron_result_text
from ductor_bot.bus.envelope import IA_CHUNK_SCHEMES, Envelope, Origin
from ductor_bot.bus.failure_reason import display_reason
from ductor_bot.chat_log.ids import new_id, to_tid
from ductor_bot.i18n import t
from ductor_bot.messenger.telegram.callbacks import recorded_keyboard_observer
from ductor_bot.messenger.telegram.sender import (
    SendRichOpts,
    send_rich,
    send_rich_progress_detailed,
)
from ductor_bot.messenger.telegram.typing import TypingContext
from ductor_bot.session.key import SessionKey
from ductor_bot.text.response_format import (
    SEP,
    fmt,
    show_run_result,
    show_run_status,
    show_task_error,
)

if TYPE_CHECKING:
    from aiogram.types import InlineKeyboardMarkup

    from ductor_bot.chat_log.history import HistoryStore
    from ductor_bot.chat_log.outbox import Outbox
    from ductor_bot.messenger.telegram.app import TelegramBot

logger = logging.getLogger(__name__)


def _target_label(chat_id: int, topic_id: int | None) -> str:
    """Where a delivery was meant to go, for the fallback notices."""
    if topic_id:
        return t("notice.target_topic", chat=chat_id, topic=topic_id)
    return t("notice.target", chat=chat_id)


def _cron_body(status: str, result: str) -> str:
    """The result of a cron or webhook run for the chat; its status when it has no text."""
    return show_run_result(status, result) if result else f"_{show_run_status(status)}_"


# ---------------------------------------------------------------------------
# Transport adapter
# ---------------------------------------------------------------------------


class TelegramTransport:
    """Implements the ``TransportAdapter`` protocol for Telegram delivery."""

    def __init__(self, bot: TelegramBot) -> None:
        self._bot = bot
        self._outbox: Outbox | None = None
        self._history: HistoryStore | None = None
        self._on_failure: Callable[[], None] | None = None
        self._on_retry_after: Callable[[float], None] | None = None
        self._is_blocked: Callable[[str], bool] | None = None

    def set_outbox(
        self,
        outbox: Outbox | None,
        *,
        history: HistoryStore | None = None,
        on_failure: Callable[[], None] | None = None,
        on_retry_after: Callable[[float], None] | None = None,
        is_blocked: Callable[[str], bool] | None = None,
    ) -> None:
        self._outbox = outbox
        self._history = history if outbox is not None else None
        self._on_failure = on_failure if outbox is not None else None
        self._on_retry_after = on_retry_after if outbox is not None else None
        self._is_blocked = is_blocked if outbox is not None else None

    # -- Protocol methods ---------------------------------------------------

    @property
    def transport_name(self) -> str:
        return "tg"

    def injection_typing(self, envelope: Envelope) -> TypingContext:
        """Show typing in the conversation receiving an injected result."""
        return TypingContext(
            self._bot.bot_instance,
            envelope.chat_id,
            thread_id=envelope.topic_id,
        )

    async def deliver(self, envelope: Envelope) -> None:
        """Deliver a unicast envelope to the target chat_id."""
        handler = _HANDLERS.get(envelope.origin)
        if handler is not None:
            await handler(self, envelope)
        else:
            logger.warning("No handler for origin=%s", envelope.origin.value)

    async def deliver_broadcast(self, envelope: Envelope) -> None:
        """Deliver an envelope to all allowed users."""
        handler = _BROADCAST_HANDLERS.get(envelope.origin)
        if handler is not None:
            await handler(self, envelope)
        else:
            logger.warning("No broadcast handler for origin=%s", envelope.origin.value)

    # -- Internal helpers ---------------------------------------------------

    def _roots(self) -> list[Path] | None:
        return self._bot.file_roots(self._bot._orch.paths)

    def _opts(self, envelope: Envelope) -> SendRichOpts:
        return SendRichOpts(
            reply_to_message_id=envelope.reply_to_message_id,
            allowed_roots=self._roots(),
            thread_id=envelope.topic_id or envelope.thread_id,
            on_keyboard=self._keyboard_observer(
                envelope, envelope.chat_id, envelope.topic_id or envelope.thread_id
            ),
            on_file=self._history.file_observer(
                SessionKey.telegram(envelope.chat_id, envelope.topic_id or envelope.thread_id),
                envelope.metadata.setdefault("chat_log_entry_id", new_id()),
            )
            if self._history is not None
            else None,
        )

    def _keyboard_observer(
        self,
        envelope: Envelope,
        chat_id: int,
        topic_id: int | None,
    ) -> Callable[[int, InlineKeyboardMarkup, str | None], Awaitable[None]] | None:
        if self._history is None:
            return None
        history = self._history
        entry_id = envelope.metadata.setdefault("chat_log_entry_id", new_id())
        tid = to_tid(SessionKey.telegram(chat_id, topic_id))

        observer = recorded_keyboard_observer(
            history, self._bot.bot_instance, SessionKey.telegram(chat_id, topic_id), entry_id
        )

        async def record(
            message_id: int, markup: InlineKeyboardMarkup, html_text: str | None = None
        ) -> None:
            if self._is_blocked is None or not self._is_blocked(tid):
                await observer(message_id, markup, html_text)

        return record

    async def _send_part(self, env: Envelope, chat_id: int, text: str, opts: SendRichOpts) -> None:
        opts = replace(
            opts,
            on_keyboard=self._keyboard_observer(env, chat_id, opts.thread_id),
            on_file=self._history.file_observer(
                SessionKey.telegram(chat_id, opts.thread_id),
                env.metadata.setdefault("chat_log_entry_id", new_id()),
            )
            if self._history is not None
            else None,
        )
        if self._outbox is None:
            await send_rich(self._bot.bot_instance, chat_id, text, opts)
            return
        if not text.strip():
            return

        async with self._outbox.delivery_lock:
            sent_chunks = 0
            transient_failure = False
            if not env.metadata.get("chat_log_queued") and not await self._outbox.has_pending():
                progress = await send_rich_progress_detailed(
                    self._bot.bot_instance,
                    chat_id,
                    text,
                    replace(opts, skip_unavailable_files=True, outbox_chunk_layout=True),
                    start_chunk=0,
                )
                if progress.delivered:
                    return
                if progress.failure == "permanent":
                    if progress.exception is not None:
                        raise progress.exception
                    return
                if (
                    isinstance(progress.exception, TelegramRetryAfter)
                    and self._on_retry_after is not None
                ):
                    self._on_retry_after(progress.exception.retry_after)
                sent_chunks = progress.sent_chunks
                transient_failure = True

            tid = to_tid(SessionKey.telegram(chat_id, opts.thread_id))
            if self._is_blocked is not None and self._is_blocked(tid):
                return
            history_id = env.metadata.setdefault("chat_log_entry_id", new_id())
            await self._outbox.enqueue(
                kind="bus",
                chat_id=chat_id,
                topic_id=opts.thread_id,
                text=text,
                origin=env.origin.value,
                title=env.metadata.get("name") or env.metadata.get("title"),
                history_id=history_id,
                buttons_session=(
                    env.session_name
                    if env.origin == Origin.BACKGROUND and env.session_name
                    else None
                ),
                sent_chunks=sent_chunks,
            )
            env.metadata["chat_log_queued"] = True
            env.delivered = True
            env.delivery_error = ""
            if transient_failure and self._on_failure is not None:
                self._on_failure()

    # -- Origin handlers (unicast) -----------------------------------------

    async def _deliver_background(self, env: Envelope) -> None:
        """Deliver background session / stateless task result."""
        elapsed = t("age.s", n=f"{env.elapsed_seconds:.0f}")

        if env.session_name:
            text = self._format_named_session(env, elapsed)
            from ductor_bot.messenger.telegram.buttons import extract_buttons_for_session

            cleaned, markup = extract_buttons_for_session(text, env.session_name)
            opts = self._opts(env)
            opts.reply_markup = markup
            await self._send_part(
                env, env.chat_id, text if self._outbox is not None else cleaned, opts
            )
        else:
            text = self._format_stateless(env, elapsed)
            await self._send_part(env, env.chat_id, text, self._opts(env))

    @staticmethod
    def _format_named_session(env: Envelope, elapsed: str) -> str:
        name = env.session_name
        if env.status == "aborted":
            return fmt(t("notice.session_cancelled", name=name), SEP, f"_{env.prompt_preview}_")
        if env.is_error:
            body = (
                show_run_result(env.status, env.result_text[:2000])
                if env.result_text
                else t("notice.no_output")
            )
            return fmt(t("notice.session_failed", name=name, elapsed=elapsed), SEP, body)
        return fmt(
            t("notice.session_complete", name=name, elapsed=elapsed),
            SEP,
            env.result_text or t("notice.no_output"),
        )

    @staticmethod
    def _format_stateless(env: Envelope, elapsed: str) -> str:
        task_id = env.metadata.get("task_id", "?")
        if env.status == "aborted":
            return fmt(
                t("notice.bg_cancelled"),
                SEP,
                t("notice.bg_cancelled_body", task_id=task_id, prompt=env.prompt_preview),
            )
        if env.is_error:
            output = (
                show_run_result(env.status, env.result_text[:2000])
                if env.result_text
                else t("notice.no_output")
            )
            return fmt(
                t("notice.bg_failed", elapsed=elapsed),
                SEP,
                t(
                    "notice.bg_failed_body",
                    task_id=task_id,
                    status=show_run_status(env.status),
                    prompt=env.prompt_preview,
                )
                + f"\n\n{output}",
            )
        return fmt(
            t("notice.bg_complete", elapsed=elapsed),
            SEP,
            env.result_text or t("notice.no_output"),
        )

    async def _deliver_heartbeat(self, env: Envelope) -> None:
        """Deliver heartbeat to chat/topic. Falls back to main user on failure."""
        from aiogram.exceptions import TelegramAPIError

        opts = SendRichOpts(allowed_roots=self._roots(), thread_id=env.topic_id)
        if env.metadata.get("exit_notice"):
            if "heartbeat_fallback_chat_id" in env.metadata:
                await send_rich(
                    self._bot.bot_instance,
                    env.metadata["heartbeat_fallback_chat_id"],
                    env.result_text,
                    SendRichOpts(allowed_roots=self._roots()),
                )
            else:
                await self._send_part(env, env.chat_id, env.result_text, opts)
            return
        try:
            await self._send_part(env, env.chat_id, env.result_text, opts)
            logger.info("Heartbeat delivered")
        except TelegramAPIError:
            logger.warning(
                "Heartbeat delivery failed for chat %s topic %s, falling back to main user",
                env.chat_id,
                env.topic_id,
            )
            fallback_text = t(
                "notice.heartbeat_failed",
                target=_target_label(env.chat_id, env.topic_id),
                text=env.result_text,
            )
            fallback_id = self._bot._config.allowed_user_ids[0]
            env.metadata["heartbeat_fallback_chat_id"] = fallback_id
            await send_rich(
                self._bot.bot_instance,
                fallback_id,
                fallback_text,
                SendRichOpts(allowed_roots=self._roots()),
            )

    async def _deliver_interagent(self, env: Envelope) -> None:
        """Deliver inter-agent result (error notification or injected response)."""
        env.chunk_scheme = IA_CHUNK_SCHEMES["tg"]
        opts = self._opts(env)
        opts.ia_task_id = env.metadata.get("ia_task_id", "")

        text = env.result_text
        if env.is_error:
            session_info = t("notice.ia_session", name=env.session_name) if env.session_name else ""
            text = t(
                "notice.ia_failed",
                agent=env.metadata.get("recipient", "?"),
                session=session_info,
                error=(
                    display_reason(str(env.metadata["error"]))
                    if "error" in env.metadata
                    else t("notice.unknown")
                ),
                request=env.prompt_preview,
            )
            env.delivered_text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        else:
            await self._deliver_interagent_provider_notice(env, opts)

        if text.strip():
            progress = await send_rich_progress_detailed(
                self._bot.bot_instance, env.chat_id, text, opts, start_chunk=env.start_chunk
            )
            env.delivered = progress.delivered
            env.delivered_chunks = progress.sent_chunks
            env.delivery_failure = progress.failure
        else:
            env.delivered = False
        if not env.delivered:
            env.delivery_error = "telegram send failed"

    async def _deliver_interagent_provider_notice(self, env: Envelope, opts: SendRichOpts) -> None:
        notice = env.metadata.get("provider_switch_notice", "")
        if notice:
            try:
                notice_sent = bool(
                    await send_rich(
                        self._bot.bot_instance,
                        env.chat_id,
                        t("notice.provider_switch", notice=notice),
                        opts,
                    )
                )
            except Exception as exc:
                logger.warning("Provider switch notice failed: %s", type(exc).__name__)
            else:
                if not notice_sent:
                    logger.warning("Provider switch notice was not delivered")

    async def _deliver_task_result(self, env: Envelope) -> None:
        """Deliver task result notification + injected response."""
        opts = self._opts(env)
        name = env.metadata.get("name", env.metadata.get("task_id", "?"))

        # 1. Notification (skip "waiting" — question already shown)
        note = ""
        if env.status == "done":
            duration = t("age.s", n=f"{env.elapsed_seconds:.0f}")
            target = f"{env.provider}/{env.model}" if env.provider else ""
            detail = f"{duration}, {target}" if target else duration
            note = t("notice.task_done", name=name, detail=detail)
        elif env.status == "cancelled":
            note = t("notice.task_cancelled", name=name)
        elif env.status == "failed":
            reason = (
                show_task_error(str(env.metadata["error"]))
                if "error" in env.metadata
                else t("notice.unknown")
            )
            note = t("notice.task_failed", name=name, reason=reason)

        if note:
            await self._send_part(env, env.chat_id, note, opts)

        # 2. Injected response (filled by bus injection for done/failed)
        if env.needs_injection and env.result_text:
            await self._send_part(env, env.chat_id, env.result_text, opts)

    async def _deliver_task_question(self, env: Envelope) -> None:
        """Deliver task question notification + injected agent response."""
        opts = self._opts(env)
        task_id = env.metadata.get("task_id", "?")

        if self._outbox is not None:
            env.metadata.setdefault("chat_log_entry_id", new_id())

        # 1. Notification
        note = t("notice.task_question", task_id=task_id, question=env.prompt)
        await self._send_part(env, env.chat_id, note, opts)

        # 2. Agent response (filled by bus injection)
        if env.result_text:
            if self._outbox is None:
                await self._send_part(env, env.chat_id, env.result_text, opts)
            else:
                question_id = env.metadata["chat_log_entry_id"]
                reply_id = env.metadata.setdefault("chat_log_reply_entry_id", new_id())
                env.metadata["chat_log_entry_id"] = reply_id
                try:
                    await self._send_part(env, env.chat_id, env.result_text, opts)
                finally:
                    env.metadata["chat_log_entry_id"] = question_id

    async def send_exit_notice(
        self,
        chat_id: int,
        notice: str,
        *,
        topic_id: int | None = None,
        history_id: str | None = None,
    ) -> None:
        """Use the same ordered delivery path as a webhook/report answer."""
        if not notice:
            return
        from ductor_bot.bus.adapters import from_webhook_wake

        env = from_webhook_wake(chat_id, "")
        env.topic_id = topic_id
        env.result_text = notice
        if history_id is not None:
            env.metadata["chat_log_entry_id"] = history_id
        try:
            await self._send_part(env, chat_id, notice, SendRichOpts(thread_id=topic_id))
        except Exception:
            logger.warning("Exit notice delivery failed", exc_info=True)

    async def _deliver_webhook_wake(self, env: Envelope) -> None:
        """Deliver webhook wake result."""
        if env.result_text:
            await self._send_part(env, env.chat_id, env.result_text, self._opts(env))

    async def _deliver_cron(self, env: Envelope) -> None:
        """Deliver cron result to a specific chat/topic (unicast).

        Falls back to the main agent when delivery fails.
        """
        from aiogram.exceptions import TelegramAPIError

        title = env.metadata.get("title", "?")
        clean_result = sanitize_cron_result_text(env.result_text)
        if env.result_text and not clean_result and env.status == "success":
            logger.debug(
                "Cron result only had transport confirmations; skipping unicast task=%s",
                title,
            )
            return
        shown = _cron_body(env.status, clean_result)
        text = f"{t('notice.task_header', title=title)}\n\n{shown}"
        opts = SendRichOpts(
            allowed_roots=self._roots(),
            thread_id=env.topic_id,
        )
        try:
            if self._outbox is None:
                delivered = await send_rich(self._bot.bot_instance, env.chat_id, text, opts)
            else:
                await self._send_part(env, env.chat_id, text, opts)
                delivered = True
        except TelegramAPIError as exc:
            logger.warning(
                "Cron '%s' delivery failed for chat %d, falling back to main agent",
                title,
                env.chat_id,
            )
            env.delivered = False
            env.delivery_error = type(exc).__name__
            fallback_text = t(
                "notice.cron_delivery_failed",
                title=title,
                target=_target_label(env.chat_id, env.topic_id),
                text=shown,
            )
            fallback_id = self._bot._config.allowed_user_ids[0]
            await send_rich(
                self._bot.bot_instance,
                fallback_id,
                fallback_text,
                SendRichOpts(allowed_roots=self._roots()),
            )
        else:
            if not delivered:
                # send_rich swallowed a network error (#160) — record the miss
                # so the cron observer can persist the result for resend.
                env.delivered = False
                env.delivery_error = "TelegramNetworkError"

    # -- Origin handlers (broadcast) ----------------------------------------

    async def _broadcast_cron(self, env: Envelope) -> None:
        title = env.metadata.get("title", "?")
        clean_result = sanitize_cron_result_text(env.result_text)
        if env.result_text and not clean_result and env.status == "success":
            logger.debug(
                "Cron result only had transport confirmations; skipping broadcast task=%s", title
            )
            return
        text = f"{t('notice.task_header', title=title)}\n\n{_cron_body(env.status, clean_result)}"
        opts = SendRichOpts(allowed_roots=self._roots())
        if self._outbox is None:
            await self._bot.broadcast(text, opts)
        else:
            for chat_id in self._bot._config.allowed_user_ids:
                await self._send_part(env, chat_id, text, opts)

    async def _broadcast_interagent(self, env: Envelope) -> None:
        """Send the injected report to the same users as a cron broadcast."""
        # A single offset cannot represent multiple recipient deliveries.
        env.start_chunk = 0
        env.delivered_chunks = 0
        env.chunk_scheme = ""
        recipients = self._bot._config.allowed_user_ids
        if not recipients or not env.result_text.strip():
            env.delivered = False
            env.delivery_error = "telegram broadcast has no recipients or report"
            return
        opts = SendRichOpts(
            allowed_roots=self._roots(),
            ia_task_id=env.metadata.get("ia_task_id", ""),
        )
        outcomes = env.telegram_broadcast_outcomes.copy()
        transient_failure = False
        for chat_id in recipients:
            recipient = str(chat_id)
            if recipient in outcomes:
                continue
            try:
                progress = await send_rich_progress_detailed(
                    self._bot.bot_instance,
                    chat_id,
                    env.result_text,
                    replace(opts, on_keyboard=self._keyboard_observer(env, chat_id, None)),
                    start_chunk=0,
                )
            except Exception as exc:
                logger.warning("Telegram IA broadcast recipient failed: %s", type(exc).__name__)
                transient_failure = True
            else:
                if progress.delivered:
                    outcomes[recipient] = "delivered"
                elif progress.failure == "permanent":
                    outcomes[recipient] = "permanent"
                else:
                    transient_failure = True
        env.telegram_broadcast_outcomes = outcomes
        all_permanent = all(outcomes.get(str(chat_id)) == "permanent" for chat_id in recipients)
        env.delivered = not (transient_failure or all_permanent)
        if all_permanent:
            env.delivery_failure = "permanent"
        if not env.delivered:
            env.delivery_error = "telegram broadcast send failed"

    async def _broadcast_webhook_cron(self, env: Envelope) -> None:
        title = env.metadata.get("hook_title", "?")
        header = t("notice.webhook_header", title=title)
        text = f"{header}\n\n{_cron_body(env.status, env.result_text)}"
        opts = SendRichOpts(allowed_roots=self._roots())
        if self._outbox is None:
            await self._bot.broadcast(text, opts)
        else:
            for chat_id in self._bot._config.allowed_user_ids:
                await self._send_part(env, chat_id, text, opts)


# ---------------------------------------------------------------------------
# Handler dispatch tables
# ---------------------------------------------------------------------------

_Handler = Callable[[TelegramTransport, Envelope], Awaitable[None]]

_HANDLERS: dict[Origin, _Handler] = {
    Origin.BACKGROUND: TelegramTransport._deliver_background,
    Origin.CRON: TelegramTransport._deliver_cron,
    Origin.HEARTBEAT: TelegramTransport._deliver_heartbeat,
    Origin.INTERAGENT: TelegramTransport._deliver_interagent,
    Origin.TASK_RESULT: TelegramTransport._deliver_task_result,
    Origin.TASK_QUESTION: TelegramTransport._deliver_task_question,
    Origin.WEBHOOK_WAKE: TelegramTransport._deliver_webhook_wake,
}

_BROADCAST_HANDLERS: dict[Origin, _Handler] = {
    Origin.INTERAGENT: TelegramTransport._broadcast_interagent,
    Origin.CRON: TelegramTransport._broadcast_cron,
    Origin.WEBHOOK_CRON: TelegramTransport._broadcast_webhook_cron,
}
