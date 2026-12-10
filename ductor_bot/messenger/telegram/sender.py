"""Send utilities: rich text with file references, file sending."""

from __future__ import annotations

import asyncio
import html as html_mod
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, cast

from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import FSInputFile, InlineKeyboardMarkup, ReplyParameters

from ductor_bot.bus.envelope import DeliveryFailure as SendFailure
from ductor_bot.files.tags import FILE_PATH_RE, extract_file_paths, guess_mime, path_from_file_tag
from ductor_bot.i18n import t
from ductor_bot.messenger.send_opts import BaseSendOpts
from ductor_bot.messenger.telegram.buttons import extract_buttons, strip_button_syntax
from ductor_bot.messenger.telegram.formatting import (
    markdown_to_telegram_html,
    split_html_message,
)
from ductor_bot.security.paths import is_path_safe

if TYPE_CHECKING:
    from aiogram import Bot
    from aiogram.types import Message


@dataclass(slots=True)
class SendRichOpts(BaseSendOpts):
    """Optional parameters for :func:`send_rich`."""

    reply_to_message_id: int | None = None
    reply_markup: InlineKeyboardMarkup | None = None
    thread_id: int | None = None
    ia_task_id: str = ""
    skip_unavailable_files: bool = False
    web_attachment_name: str | None = None
    literal_text: bool = False
    # Outbox records can already contain offsets from the original token layout.
    outbox_chunk_layout: bool = False
    on_keyboard: Callable[[int, InlineKeyboardMarkup, str | None], Awaitable[None]] | None = None
    on_file: Callable[[Path], Awaitable[None]] | None = None


@dataclass(frozen=True, slots=True)
class SendProgress:
    delivered: bool
    sent_chunks: int
    failure: SendFailure | None
    error: str
    exception: BaseException | None
    telegram_message_id: int | None = None
    telegram_html_text: str | None = None


@dataclass(frozen=True, slots=True)
class _ChunkOutcome:
    ok: bool
    message_id: int | None = None
    html_text: str | None = None
    failure: SendFailure | None = None
    error: str = ""
    exception: BaseException | None = None


def _classify(exc: Exception) -> SendFailure:
    if isinstance(
        exc,
        (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNotFound,
            TelegramUnauthorizedError,
            TelegramConflictError,
            TelegramEntityTooLarge,
        ),
    ):
        return "permanent"
    return "transient"


def _exception_outcome(exc: Exception) -> _ChunkOutcome:
    failure = _classify(exc)
    return _ChunkOutcome(
        ok=False,
        failure=failure,
        error=type(exc).__name__,
        exception=exc if failure == "permanent" or isinstance(exc, TelegramRetryAfter) else None,
    )


def message_html_text(message: object) -> str | None:
    """Read the text message's actual rendered HTML; captions keep keyboard-only fallback."""
    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return None
    rendered = getattr(message, "html_text", None)
    return rendered if isinstance(rendered, str) else html_mod.escape(text)


def _response_outcome(response: object) -> _ChunkOutcome:
    return (
        _ChunkOutcome(
            ok=True,
            message_id=cast("Message", response).message_id,
            html_text=message_html_text(response),
        )
        if _has_message_id(response)
        else _ChunkOutcome(ok=False, failure="transient", error="no_message_id")
    )


class _MarkupKwargs(TypedDict, total=False):
    reply_markup: InlineKeyboardMarkup


class _DocumentKwargs(_MarkupKwargs):
    chat_id: int
    document: FSInputFile
    message_thread_id: int | None


class _TextKwargs(_MarkupKwargs, total=False):
    chat_id: int
    message_thread_id: int | None
    reply_parameters: ReplyParameters


logger = logging.getLogger(__name__)

_PHOTO_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})
# aiogram 3.31.0: methods/send_photo.py:34 (10 MB), send_document.py:24 (50 MB).
# Use conservative decimal MB for multipart uploads to the default cloud Bot API.
_WEB_PHOTO_BYTES = 10_000_000
_WEB_DOCUMENT_BYTES = 50_000_000
_WEB_PHOTO_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_VIDEO_SUFFIXES = frozenset({".mp4"})
_AUDIO_SUFFIXES = frozenset({".mp3", ".m4a"})

# Reports select the first token at each original position; nested syntax is literal.
_RICH_TOKENS = r"<file:(?P<file>[^>]+)>|\[button:(?P<button>[^\]]+)\]"
_OUTBOX_TOKEN_RE = re.compile(_RICH_TOKENS)
_IA_TOKEN_RE = re.compile(
    r"(?P<code>^[ \t]*(?P<backtick_fence>`{3,})[^`\n]*\n"
    r"[\s\S]*?(?:^[ \t]*(?P=backtick_fence)`*[ \t]*\r?$|\Z)"
    r"|^[ \t]*(?P<tilde_fence>~{3,})[^\n]*\n"
    r"[\s\S]*?(?:^[ \t]*(?P=tilde_fence)~*[ \t]*\r?$|\Z)"
    r"|(?<![\\`])(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n)[\s\S])+?(?<!`)(?P=ticks)(?!`))|"
    + _RICH_TOKENS,
    re.MULTILINE,
)


def _select_telegram_upload_mode(path: Path, mime: str) -> str:
    """Return best Telegram upload mode for this file.

    Non-matching or unsupported formats are sent as document.
    """
    suffix = path.suffix.lower()
    if mime.startswith("image/") and suffix in _PHOTO_SUFFIXES:
        return "photo"
    if mime.startswith("video/") and suffix in _VIDEO_SUFFIXES:
        return "video"
    if mime.startswith("audio/") and suffix in _AUDIO_SUFFIXES:
        return "audio"
    return "document"


async def _send_document(  # noqa: PLR0913 -- document routing and display filename
    bot: Bot,
    chat_id: int,
    path: Path,
    thread_id: int | None,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    filename: str | None = None,
) -> Message:
    kwargs: _DocumentKwargs = {
        "chat_id": chat_id,
        "document": FSInputFile(path, filename=filename),
        "message_thread_id": thread_id,
    }
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    return await bot.send_document(**kwargs)


async def _send_by_mode(  # noqa: PLR0913 -- upload routing and markup options
    bot: Bot,
    chat_id: int,
    path: Path,
    *,
    upload_mode: str,
    thread_id: int | None,
    reply_markup: InlineKeyboardMarkup | None = None,
    filename: str | None = None,
) -> Message:
    if upload_mode == "document":
        return await _send_document(bot, chat_id, path, thread_id, reply_markup, filename=filename)

    input_file = FSInputFile(path, filename=filename)
    markup_kwargs: _MarkupKwargs = (
        {"reply_markup": reply_markup} if reply_markup is not None else {}
    )

    try:
        if upload_mode == "photo":
            return await bot.send_photo(
                chat_id=chat_id,
                photo=input_file,
                message_thread_id=thread_id,
                **markup_kwargs,
            )
        if upload_mode == "video":
            return await bot.send_video(
                chat_id=chat_id,
                video=input_file,
                message_thread_id=thread_id,
                **markup_kwargs,
            )
        if upload_mode == "audio":
            return await bot.send_audio(
                chat_id=chat_id,
                audio=input_file,
                message_thread_id=thread_id,
                **markup_kwargs,
            )
        return await _send_document(bot, chat_id, path, thread_id, reply_markup, filename=filename)
    except TelegramBadRequest:
        logger.info(
            "%s upload rejected, retrying as document: %s",
            upload_mode.capitalize(),
            path.name,
        )
        return await _send_document(bot, chat_id, path, thread_id, reply_markup, filename=filename)


async def send_files_from_text(  # noqa: PLR0913 -- optional delivery observer
    bot: Bot,
    chat_id: int,
    text: str,
    *,
    allowed_roots: Sequence[Path] | None = None,
    thread_id: int | None = None,
    on_file: Callable[[Path], Awaitable[None]] | None = None,
) -> None:
    """Extract ``<file:/path>`` tags from *text* and send each file.

    Use after streaming, where text was already sent but file tags need
    separate handling.
    """
    file_options: dict[str, Any] = {"on_file": on_file} if on_file else {}
    for fp in extract_file_paths(text):
        await send_file(
            bot,
            chat_id,
            path_from_file_tag(fp),
            allowed_roots=allowed_roots,
            thread_id=thread_id,
            **file_options,
        )


async def _send_text_chunks(
    bot: Bot,
    chat_id: int,
    clean_text: str,
    *,
    reply_to_message_id: int | None = None,
    thread_id: int | None = None,
) -> tuple[Message | None, bool]:
    """Send *clean_text* as HTML chunks, falling back to plain text on error.

    Returns ``(last_message, delivered)`` — *delivered* is ``False`` when a
    network error cut the send short (#160).
    """
    last_msg: Message | None = None
    html_text = markdown_to_telegram_html(clean_text)
    chunks = split_html_message(html_text)
    for i, chunk in enumerate(chunks):
        try:
            if reply_to_message_id and i == 0:
                last_msg = await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                    reply_parameters=ReplyParameters(
                        message_id=reply_to_message_id,
                        allow_sending_without_reply=True,
                    ),
                    message_thread_id=thread_id,
                )
            else:
                last_msg = await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                    message_thread_id=thread_id,
                )
        except TelegramNetworkError:
            logger.warning("Network error sending chunk %d/%d, retrying once", i + 1, len(chunks))
            await asyncio.sleep(1)
            try:
                last_msg = await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                    message_thread_id=thread_id,
                )
            except (TelegramNetworkError, TelegramBadRequest):
                logger.exception("Retry failed for chunk %d/%d, message lost", i + 1, len(chunks))
                return last_msg, False
        except TelegramBadRequest:
            logger.warning(
                "HTML send failed at chunk %d/%d, falling back to plain text", i, len(chunks)
            )
            # Only resend unsent chunks (i onwards) to avoid duplicating
            # content that was already delivered as HTML.
            remaining = "\n\n".join(chunks[i:])
            plain = html_mod.unescape(re.sub(r"<[^>]+>", "", remaining))
            for pc in split_html_message(plain, html=False):
                last_msg = await bot.send_message(
                    chat_id=chat_id,
                    text=pc,
                    parse_mode=None,
                    message_thread_id=thread_id,
                )
            break
    return last_msg, True


async def report_keyboard(
    observer: Callable[[int, InlineKeyboardMarkup, str | None], Awaitable[None]] | None,
    message_id: int,
    markup: InlineKeyboardMarkup,
    html_text: str | None = None,
) -> None:
    """Observe a successful attachment without changing Telegram delivery behavior."""
    if observer is not None:
        try:
            await observer(message_id, markup, html_text)
        except Exception:
            logger.exception("Failed to record Telegram keyboard metadata")


async def report_file(observer: Callable[[Path], Awaitable[None]] | None, path: Path) -> None:
    if observer is not None:
        try:
            await observer(path)
        except Exception:
            logger.exception("Failed to record delivered file metadata")


async def send_exit_notice(
    bot: Bot, chat_id: int, notice: str, *, thread_id: int | None = None
) -> None:
    if notice:
        try:
            await send_rich(bot, chat_id, notice, SendRichOpts(thread_id=thread_id))
        except Exception:
            logger.warning("Exit notice delivery failed", exc_info=True)


async def send_rich(
    bot: Bot,
    chat_id: int,
    text: str,
    opts: SendRichOpts | None = None,
) -> bool:
    """Parse <file:/path> tags, send text first, then files.

    When *opts.reply_markup* is provided it is used directly; otherwise buttons
    are extracted from ``[button:...]`` markers in the text.

    Returns ``True`` when the text was fully delivered, ``False`` when a
    network error cut it short (#160). File/button failures do not affect
    the return value.
    """
    o = opts or SendRichOpts()
    file_paths = FILE_PATH_RE.findall(text)
    clean_text = FILE_PATH_RE.sub("", text).strip()
    logger.debug("Sending rich text chars=%d files=%d", len(clean_text), len(file_paths))

    button_markup = o.reply_markup if o.reply_markup is not None else extract_buttons(clean_text)[1]
    last_msg: Message | None = None
    delivered = True

    if clean_text:
        last_msg, delivered = await _send_text_chunks(
            bot,
            chat_id,
            clean_text,
            reply_to_message_id=o.reply_to_message_id,
            thread_id=o.thread_id,
        )

    if button_markup is not None and last_msg is not None:
        try:
            attached = await bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=last_msg.message_id,
                reply_markup=button_markup,
            )
        except TelegramNetworkError:
            logger.debug("Network error attaching keyboard (likely shutdown)")
        except TelegramBadRequest:
            logger.warning("Failed to attach button keyboard in send_rich")
        else:
            await report_keyboard(
                o.on_keyboard,
                last_msg.message_id,
                button_markup,
                message_html_text(attached) or message_html_text(last_msg),
            )

    file_options: dict[str, Any] = {"on_file": o.on_file} if o.on_file else {}
    for fp in file_paths:
        await send_file(
            bot,
            chat_id,
            path_from_file_tag(fp),
            allowed_roots=o.allowed_roots,
            thread_id=o.thread_id,
            **file_options,
        )

    return delivered


def _ia_text_chunks(text: str) -> list[str]:
    """Split source text before formatting so fallback cannot change offsets."""
    chunks: list[str] = []
    while text:
        size = min(len(text), 4096)
        while len(markdown_to_telegram_html(text[:size])) > 4096:
            size = max(1, size // 2)
        chunks.append(text[:size])
        text = text[size:]
    return chunks


def _has_message_id(response: object) -> bool:
    message_id = getattr(response, "message_id", None)
    return type(message_id) is int and message_id > 0


def _is_html_parse_error(exc: TelegramBadRequest) -> bool:
    """Only a confirmed entity/HTML rejection can safely use plain fallback."""
    message = exc.message.lower()
    return any(
        term in message
        for term in (
            "can't parse entities",
            "can't parse entity",
            "unsupported start tag",
            "can't find end tag",
            "bad html",
        )
    )


async def _send_ia_text_chunk_outcome(  # noqa: PLR0913 -- sender and chunk options are independent
    bot: Bot,
    chat_id: int,
    raw: str,
    opts: SendRichOpts,
    index: int,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> _ChunkOutcome:
    kwargs: _TextKwargs = {
        "chat_id": chat_id,
        "message_thread_id": opts.thread_id,
    }
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if index == 0 and opts.reply_to_message_id:
        kwargs["reply_parameters"] = ReplyParameters(
            message_id=opts.reply_to_message_id,
            allow_sending_without_reply=True,
        )
    try:
        response = await bot.send_message(
            **kwargs,
            text=raw if opts.literal_text else markdown_to_telegram_html(raw),
            parse_mode=None if opts.literal_text else ParseMode.HTML,
        )
    except TelegramBadRequest as exc:
        rejection = exc
    except Exception as exc:
        # A timeout can follow server acceptance. Retrying later may duplicate this chunk.
        logger.warning(
            "Telegram IA chunk outcome uncertain task=%s chunk=%d error=%s; "
            "duplicate possible on retry",
            opts.ia_task_id,
            index,
            type(exc).__name__,
        )
        return _exception_outcome(exc)
    else:
        # Some test callers return an exception object in place of raising it.
        if not isinstance(response, TelegramBadRequest):
            return _response_outcome(response)
        rejection = response

    if opts.literal_text or not _is_html_parse_error(rejection):
        logger.warning(
            "Telegram IA HTML chunk rejected task=%s chunk=%d error=%s",
            opts.ia_task_id,
            index,
            type(rejection).__name__,
        )
        return _exception_outcome(rejection)
    logger.warning(
        "Telegram IA HTML parse rejected task=%s chunk=%d; using plain text",
        opts.ia_task_id,
        index,
    )

    try:
        response = await bot.send_message(
            **kwargs,
            text=strip_button_syntax(raw),
            parse_mode=None,
        )
        return _response_outcome(response)
    except Exception as exc:
        logger.warning(
            "Telegram IA plain chunk failed task=%s chunk=%d error=%s; duplicate possible on retry",
            opts.ia_task_id,
            index,
            type(exc).__name__,
        )
        return _exception_outcome(exc)


async def _send_ia_file_chunk_outcome(
    bot: Bot,
    chat_id: int,
    file_tag: str,
    opts: SendRichOpts,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> _ChunkOutcome:
    try:
        path = path_from_file_tag(file_tag)
        blocked = opts.allowed_roots is not None and not is_path_safe(path, opts.allowed_roots)
        if blocked or not await asyncio.to_thread(path.is_file):
            if not opts.skip_unavailable_files:
                return _ChunkOutcome(ok=False, failure="permanent", error="file_unavailable")
            response = await bot.send_message(
                chat_id=chat_id,
                text=(
                    t("notice.file_outside", name=path.name)
                    if blocked
                    else t("notice.file_not_found", name=path.name, path=path)
                ),
                parse_mode="HTML" if blocked else None,
                message_thread_id=opts.thread_id,
                reply_markup=reply_markup,
            )
            return _response_outcome(response)
        mime = guess_mime(path)
        mode = _select_telegram_upload_mode(path, mime)
        if opts.web_attachment_name is not None:
            mode = "photo" if mime in _WEB_PHOTO_MIMES else "document"
            size = (await asyncio.to_thread(path.stat)).st_size
            limit = _WEB_PHOTO_BYTES if mode == "photo" else _WEB_DOCUMENT_BYTES
            if size > limit:
                response = await bot.send_message(
                    chat_id=chat_id,
                    text=t(
                        "chat_log.mirror_attachment",
                        name=opts.web_attachment_name,
                        size=f"{size / 1_000_000:.1f} MB",
                    ),
                    parse_mode=None,
                    message_thread_id=opts.thread_id,
                    reply_markup=reply_markup,
                )
                return _response_outcome(response)
        response = await _send_by_mode(
            bot,
            chat_id,
            path,
            upload_mode=mode,
            thread_id=opts.thread_id,
            reply_markup=reply_markup,
            filename=opts.web_attachment_name,
        )
        if _response_outcome(response).ok:
            await report_file(opts.on_file, path)
        return _response_outcome(response)
    except Exception as exc:
        logger.warning("Telegram IA file chunk failed: %s", type(exc).__name__)
        return _exception_outcome(exc)


async def _send_ia_text_chunk(  # noqa: PLR0913 -- sender and chunk options are independent
    bot: Bot,
    chat_id: int,
    raw: str,
    opts: SendRichOpts,
    index: int,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    return (
        await _send_ia_text_chunk_outcome(bot, chat_id, raw, opts, index, reply_markup=reply_markup)
    ).ok


async def _send_ia_file_chunk(
    bot: Bot,
    chat_id: int,
    file_tag: str,
    opts: SendRichOpts,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    return (
        await _send_ia_file_chunk_outcome(bot, chat_id, file_tag, opts, reply_markup=reply_markup)
    ).ok


def _parse_ia_report(
    text: str, *, outbox_chunk_layout: bool = False
) -> tuple[str, list[str], InlineKeyboardMarkup | None]:
    """Extract IA files and buttons without interpreting tokens inside tokens."""
    pattern = _OUTBOX_TOKEN_RE if outbox_chunk_layout else _IA_TOKEN_RE
    tokens = [
        token
        for token in pattern.finditer(text)
        if token.group("file") is not None or token.group("button") is not None
    ]
    files: list[str] = []
    display_parts: list[str] = []
    visible_prefix = ""
    cursor = 0
    for index, token in enumerate(tokens):
        segment = text[cursor : token.start()]
        visible_prefix += segment
        display_parts.append(segment)

        next_start = tokens[index + 1].start() if index + 1 < len(tokens) else len(text)
        next_segment = text[token.end() : next_start]
        candidate = visible_prefix + next_segment
        boundary = len(visible_prefix)
        # Removing a token must not join fragments into a new file/button token.
        separator = (
            " "
            if any(match.start() < boundary < match.end() for match in pattern.finditer(candidate))
            else ""
        )
        visible_prefix += separator
        if token.group("file") is not None:
            files.append(token.group("file"))
            display_parts.append(separator)
        else:
            # Keep selected buttons for the existing row/callback parser.
            display_parts.append(separator + token.group(0))
        cursor = token.end()

    display_parts.append(text[cursor:])
    clean_text, markup = extract_buttons("".join(display_parts).strip())
    return clean_text, files, markup


async def send_rich_progress_detailed(  # noqa: PLR0913 -- resumable send and progress callback
    bot: Bot,
    chat_id: int,
    text: str,
    opts: SendRichOpts | None = None,
    *,
    start_chunk: int = 0,
    on_chunk: Callable[[int], Awaitable[None]] | None = None,
) -> SendProgress:
    """Send IA text and files in fixed chunks, stopping at the first failure."""
    o = opts or SendRichOpts()
    # The bus hashes the original report; IA-only display parsing is stable.
    clean_text, files, extracted_markup = (
        (text, [], None)
        if o.literal_text
        else _parse_ia_report(text, outbox_chunk_layout=o.outbox_chunk_layout)
    )
    markup = o.reply_markup if o.reply_markup is not None else extracted_markup
    if not clean_text and not files and markup is not None:
        # Telegram cannot attach a keyboard without a message.
        clean_text = t("telegram.choose_option")
    chunks = [
        chunk
        for chunk in _ia_text_chunks(clean_text)
        if (chunk.strip() if o.literal_text else markdown_to_telegram_html(chunk).strip())
    ]
    total = len(chunks) + len(files)
    if total == 0 or start_chunk < 0 or start_chunk > total:
        return SendProgress(
            delivered=False,
            sent_chunks=start_chunk,
            failure="permanent",
            error="invalid_chunk_range",
            exception=None,
        )

    keyboard_message_id = None
    keyboard_html_text = None
    for index in range(start_chunk, total):
        last_markup = markup if index == total - 1 else None
        if index < len(chunks):
            outcome = await _send_ia_text_chunk_outcome(
                bot,
                chat_id,
                chunks[index],
                o,
                index,
                reply_markup=last_markup,
            )
        else:
            outcome = await _send_ia_file_chunk_outcome(
                bot,
                chat_id,
                files[index - len(chunks)],
                o,
                reply_markup=last_markup,
            )
        if not outcome.ok:
            return SendProgress(
                delivered=False,
                sent_chunks=index,
                failure=outcome.failure,
                error=outcome.error,
                exception=outcome.exception,
            )
        if last_markup is not None and outcome.message_id is not None:
            keyboard_message_id = outcome.message_id
            keyboard_html_text = outcome.html_text
            await report_keyboard(
                o.on_keyboard, keyboard_message_id, last_markup, keyboard_html_text
            )
        if on_chunk is not None:
            await on_chunk(index + 1)
    return SendProgress(
        delivered=True,
        sent_chunks=total,
        failure=None,
        error="",
        exception=None,
        telegram_message_id=keyboard_message_id,
        telegram_html_text=keyboard_html_text,
    )


async def send_rich_checked_progress(
    bot: Bot,
    chat_id: int,
    text: str,
    opts: SendRichOpts | None = None,
    *,
    start_chunk: int = 0,
) -> tuple[bool, int]:
    """Keep the legacy IA progress contract."""
    progress = await send_rich_progress_detailed(bot, chat_id, text, opts, start_chunk=start_chunk)
    return progress.delivered, progress.sent_chunks


async def send_file(  # noqa: PLR0913 -- optional delivery observer
    bot: Bot,
    chat_id: int,
    path: Path,
    *,
    allowed_roots: Sequence[Path] | None = None,
    thread_id: int | None = None,
    on_file: Callable[[Path], Awaitable[None]] | None = None,
) -> None:
    """Send a local file with Telegram media/document routing."""
    if allowed_roots is not None and not is_path_safe(path, allowed_roots):
        logger.warning("File path blocked (outside allowed roots): %s", path)
        await bot.send_message(
            chat_id=chat_id,
            text=t("notice.file_outside", name=path.name),
            parse_mode="HTML",
            message_thread_id=thread_id,
        )
        return

    if not await asyncio.to_thread(path.exists):
        logger.warning("File not found, skipping: %s", path)
        await bot.send_message(
            chat_id=chat_id,
            text=t("notice.file_not_found", name=path.name, path=path),
            parse_mode=None,
            message_thread_id=thread_id,
        )
        return

    try:
        mime = guess_mime(path)
        upload_mode = _select_telegram_upload_mode(path, mime)
        response = await _send_by_mode(
            bot,
            chat_id,
            path,
            upload_mode=upload_mode,
            thread_id=thread_id,
        )

        if _response_outcome(response).ok:
            await report_file(on_file, path)

        logger.info("Sent file: %s (%s)", path.name, mime)
    except TelegramNetworkError:
        logger.debug("Network error sending file (likely shutdown), skipping: %s", path)
    except OSError:
        logger.exception("Failed to send file: %s", path)
        await bot.send_message(
            chat_id=chat_id,
            text=t("notice.file_send_failed", name=path.name),
            parse_mode=None,
            message_thread_id=thread_id,
        )
    except TelegramBadRequest:
        logger.exception("Telegram rejected file upload: %s", path)
        await bot.send_message(
            chat_id=chat_id,
            text=t("notice.file_send_failed", name=path.name),
            parse_mode=None,
            message_thread_id=thread_id,
        )
