"""Web turns sharing Telegram session identities and locks."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import tempfile
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ductor_bot.chat_log.history import Entry
from ductor_bot.chat_log.ids import from_tid, history_filename, new_id, timestamp, to_tid
from ductor_bot.chat_log.recorder import ChatLogTurn, chat_log_source, chat_log_turn
from ductor_bot.files.tags import dedupe_file_tags
from ductor_bot.i18n import LANGUAGES
from ductor_bot.i18n.loader import TranslationStore
from ductor_bot.infra.atomic_io import complete_write
from ductor_bot.infra.file_lock import exclusive_file_lock
from ductor_bot.infra.input_context import received_at
from ductor_bot.infra.secret_runtime import get_secret_vault
from ductor_bot.infra.secret_store import store_path
from ductor_bot.infra.secret_vault import VaultError
from ductor_bot.text.response_format import normalize_tool_name, system_status_label
from ductor_bot.text.tool_detail import build_detail, redact_tool_name

if TYPE_CHECKING:
    from ductor_bot.chat_log.recorder import TurnStatus
    from ductor_bot.chat_log.runtime import ChatLogRuntime
    from ductor_bot.cli.stream_events import ToolUseEvent
    from ductor_bot.messenger.telegram.app import TelegramBot
    from ductor_bot.orchestrator.flows import StreamingCallbacks
    from ductor_bot.orchestrator.registry import OrchestratorResult
    from ductor_bot.session.key import SessionKey
    from ductor_bot.text.tool_detail import ToolDetail
    from ductor_bot.webchat.attachments import AttachmentMessage

logger = logging.getLogger(__name__)
_MAX_ACTIVITIES = 200
_MAX_ACTIVITY_BYTES = 64 * 1024


def user_mirror_fields(text: str, strings: TranslationStore) -> tuple[str, str]:
    """Return rollback-safe mirror text and its literal-delivery origin."""
    mirror_text = strings.chat("chat_log.mirror_user", text=text)
    # Older drainers parse file/button tags regardless of the item's origin.
    mirror_text = html.escape(mirror_text).replace("[", "&#91;").replace("]", "&#93;")
    return mirror_text, "web_user_text"


@dataclass
class _QueuedTurn:
    tid: str
    text: str
    identity: ChatLogTurn
    mirror_user: bool = True
    display_text: str | None = None
    attachments: tuple[dict[str, Any], ...] = ()
    received: str = field(default_factory=timestamp)
    phase: str = "queued"
    started_at: str | None = None
    activity: dict[str, Any] | None = None
    activity_seq: int = 0
    activities: list[dict[str, Any]] = field(default_factory=list)
    activities_bytes: int = 2
    prepared: asyncio.Event = field(default_factory=asyncio.Event)
    cancellation: asyncio.Task[None] | None = None
    transition: asyncio.Lock = field(default_factory=asyncio.Lock)

    def _drop_oldest_activity(self) -> None:
        removed = self.activities.pop(0)
        self.activities_bytes -= len(json.dumps(removed)) + (2 if self.activities else 0)

    def add_activity(self, activity: dict[str, Any]) -> None:
        # Match the default JSON encoder used by snapshots, including list separators.
        self.activities_bytes += len(json.dumps(activity)) + (2 if self.activities else 0)
        self.activities.append(activity)
        while len(self.activities) > _MAX_ACTIVITIES:
            self._drop_oldest_activity()
        for i, previous in enumerate(self.activities):
            if self.activities_bytes <= _MAX_ACTIVITY_BYTES:
                break
            if "detail" in previous:
                reduced = previous.copy()
                reduced.pop("detail")
                self.activities[i] = reduced
                self.activities_bytes -= len(json.dumps(previous)) - len(json.dumps(reduced))
        while self.activities_bytes > _MAX_ACTIVITY_BYTES:
            self._drop_oldest_activity()


class _QueueJournal:
    """Private append-only admission receipts, independent of history/outbox formats."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._conflicting: list[dict[str, str]] = []

    def _clean_temporary(self) -> None:
        removed = False
        for temporary in self.path.parent.glob(self.path.name + ".*.tmp"):
            if not temporary.is_symlink():
                temporary.unlink(missing_ok=True)
                removed = True
        if removed:
            self._sync_directory()

    def _sync_directory(self) -> None:
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _append(self, event: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        self._sync_directory()

    def accept(self, state: _QueuedTurn) -> None:
        with exclusive_file_lock(self.path):
            self._clean_temporary()
            self._sweep()
            self._append_admission(state)

    def _append_admission(self, state: _QueuedTurn) -> None:
        self._append(
            {
                "event": "accepted",
                "turn_id": state.identity["turn_id"],
                "user_entry_id": state.identity["user_entry_id"],
                "tid": state.tid,
                "text": state.text,
                "ts": state.received,
            }
        )

    def mark(self, turn_id: str, event: Literal["started", "cancelled", "completed"]) -> None:
        with exclusive_file_lock(self.path):
            self._clean_temporary()
            self._append({"event": event, "turn_id": turn_id, "ts": timestamp()})
            self._sweep()

    @staticmethod
    def _decode(line: bytes) -> dict[str, str]:
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("event") not in {
            "accepted",
            "started",
            "cancelled",
            "completed",
        }:
            raise ValueError("Unsupported queue event")
        keys = ["event", "turn_id", "ts"]
        if row["event"] == "accepted":
            keys += ["user_entry_id", "tid", "text"]
        if not all(isinstance(row.get(key), str) for key in keys):
            raise ValueError("Invalid queue event fields")
        if datetime.fromisoformat(row["ts"]).tzinfo is None:
            raise ValueError("Queue timestamps require a timezone")
        if re.fullmatch(r"[0-9a-f]{12}", row["turn_id"]) is None:
            raise ValueError("Invalid queue turn identifier")
        if row["event"] == "accepted":
            from_tid(row["tid"])
            if re.fullmatch(r"[0-9a-f]{12}", row["user_entry_id"]) is None:
                raise ValueError("Invalid queue user identifier")
        return {key: row[key] for key in keys}

    def read(self) -> dict[str, tuple[dict[str, str], set[str]]]:
        if not self.path.exists():
            return {}
        with exclusive_file_lock(self.path):
            self._clean_temporary()
            return self._read()

    def _read(self) -> dict[str, tuple[dict[str, str], set[str]]]:
        if self.path.is_symlink():
            raise OSError("Queue journal must be a regular file")
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        self._conflicting = []
        admissions: dict[str, dict[str, str]] = {}
        events: dict[str, set[str]] = {}
        conflicting: set[str] = set()
        for number, line in enumerate(content.splitlines(), 1):
            try:
                row = self._decode(line)
            except (ValueError, TypeError, UnicodeError):
                logger.warning("Skipping corrupt web queue journal line %s", number)
                continue
            turn_id = row["turn_id"]
            if row["event"] == "accepted":
                previous = admissions.get(turn_id)
                if previous is not None and previous != row:
                    conflicting.add(turn_id)
                    for version in (previous, row):
                        if version not in self._conflicting:
                            self._conflicting.append(version)
                    logger.warning("Retaining conflicting web queue journal admission")
                admissions[turn_id] = row
            else:
                events.setdefault(turn_id, set()).add(row["event"])
        self._conflicting = [
            row
            for row in self._conflicting
            if not events.get(row["turn_id"], set()) & {"started", "cancelled", "completed"}
        ]
        return {
            identity: (row, events.get(identity, set()))
            for identity, row in admissions.items()
            if identity not in conflicting
        }

    def _compact(self, admissions: list[dict[str, str]]) -> None:
        # Every caller holds the fixed sidecar lock across read-modify-replace.
        if not self.path.exists():
            return
        fd, name = tempfile.mkstemp(
            dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp"
        )
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                for row in [*admissions, *self._conflicting]:
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            self._sync_directory()
        finally:
            temporary.unlink(missing_ok=True)

    def _sweep(self, *, retired: set[str] | None = None, tid: str | None = None) -> int:
        states = self._read()
        retired = retired or set()
        remaining = [
            row
            for identity, (row, events) in states.items()
            if identity not in retired
            and row["tid"] != tid
            and not events & {"started", "cancelled", "completed"}
        ]
        self._conflicting = [
            row for row in self._conflicting if row["turn_id"] not in retired and row["tid"] != tid
        ]
        before = self.path.stat().st_size if self.path.exists() else 0
        self._compact(remaining)
        return max(0, before - (self.path.stat().st_size if self.path.exists() else 0))

    def sweep(self, *, dry_run: bool = False) -> int:
        """Drop settled receipts; all unstarted admissions remain recoverable regardless of age."""
        if not self.path.exists():
            return 0
        if dry_run:
            states = self._read()
            rows = [
                row
                for row, events in states.values()
                if not events & {"started", "cancelled", "completed"}
            ]
            size = sum(
                len((json.dumps(row, ensure_ascii=False) + "\n").encode())
                for row in [*rows, *self._conflicting]
            )
            return max(0, self.path.stat().st_size - size)
        with exclusive_file_lock(self.path):
            self._clean_temporary()
            return self._sweep()

    def retire(self, identities: set[str]) -> None:
        if not self.path.exists():
            return
        with exclusive_file_lock(self.path):
            self._clean_temporary()
            self._sweep(retired=identities)

    def drop_topic(self, tid: str) -> None:
        if self.path.exists():
            with exclusive_file_lock(self.path):
                self._clean_temporary()
                self._sweep(tid=tid)


class WebTurns:
    def __init__(self, bot: TelegramBot, runtime: ChatLogRuntime) -> None:
        self.bot = bot
        self.runtime = runtime
        self.blocked: set[str] = set()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._started: set[str] = set()
        self._settled: set[str] = set()
        self._turns: dict[str, _QueuedTurn] = {}
        self._memory_activity: OrderedDict[tuple[str, str], list[dict[str, Any]]] = OrderedDict()
        self._queues: dict[str, list[str]] = {}
        self._preparation_locks: dict[str, asyncio.Lock] = {}
        self._fifo_locks: dict[str, asyncio.Lock] = {}
        self._admission_lock = asyncio.Lock()
        self._strings = TranslationStore(bot.config.language)
        self._journal = _QueueJournal(bot._orch.paths.webchat_dir / "queue_journal.jsonl")

    def busy(self, tid: str) -> bool:
        return bool(self.snapshot(tid))

    def active_turn_id(self, tid: str) -> str | None:
        queued = self.snapshot(tid)
        running = next((turn for turn in queued if turn["phase"] == "started"), None)
        return (running or queued[0])["turn_id"] if queued else None

    def snapshot(self, tid: str) -> list[dict[str, Any]]:
        return [
            {
                "turn_id": turn_id,
                "phase": state.phase,
                "text": state.text if state.display_text is None else state.display_text,
                "attachments": [dict(item) for item in state.attachments],
                "user_entry_id": state.identity["user_entry_id"],
                "received": state.received,
                "started_at": state.started_at,
                "activity": state.activity,
                "activities": state.activities.copy(),
            }
            for turn_id in self._queues.get(tid, [])
            if (state := self._turns.get(turn_id)) is not None
            and state.phase != "cancelled"
            and (task := self._tasks.get(turn_id)) is not None
            and not task.done()
        ]

    def _publish(self, tid: str, turn_id: str, phase: str) -> None:
        if tid not in self.blocked:
            self.runtime.events.publish(
                {
                    "type": "turn",
                    "tid": tid,
                    "turn_id": turn_id,
                    "phase": phase,
                    "started_at": state.started_at if (state := self._turns.get(turn_id)) else None,
                }
            )

    def _activity(
        self,
        state: _QueuedTurn,
        kind: str,
        *,
        offset: int = 0,
        detail: ToolDetail | None = None,
        **fields: str | None,
    ) -> None:
        if state.tid in self.blocked:
            return
        state.activity_seq += 1
        activity: dict[str, Any] = {"type": kind, "seq": state.activity_seq, **fields}
        state.activity = None if fields.get("status", "present") is None else activity
        if kind == "tool":
            if detail is not None:
                activity = {**activity, "detail": detail}
            state.add_activity({**activity, "offset": offset})
        self.runtime.events.publish(
            {"tid": state.tid, "turn_id": state.identity["turn_id"], **activity}
        )

    async def submit(  # noqa: PLR0913 -- optional turn identity and delivery fields
        self,
        tid: str,
        text: str,
        *,
        session_name: str | None = None,
        turn: ChatLogTurn | None = None,
        attachments: AttachmentMessage | None = None,
        mirror_user: bool = True,
    ) -> str:
        turn = turn or {
            "turn_id": new_id(),
            "user_entry_id": new_id(),
            "reply_entry_id": new_id(),
        }
        state = _QueuedTurn(
            tid,
            text,
            turn,
            display_text=attachments.caption if attachments is not None else None,
            mirror_user=mirror_user,
        )
        if attachments is not None:
            state.attachments = tuple(
                {key: item[key] for key in ("name", "size", "mime")} for item in attachments.files
            )
        async with self._admission_lock:
            if tid in self.blocked:
                raise OSError("Topic no longer accepts turns")
            try:
                await complete_write(self._journal.accept, state)
            except asyncio.CancelledError:
                await complete_write(self._journal.retire, {turn["turn_id"]})
                raise
            if tid in self.blocked:
                await complete_write(self._journal.retire, {turn["turn_id"]})
                raise OSError("Topic no longer accepts turns")
            queue = self._queues.setdefault(tid, [])
            self._preparation_locks.setdefault(tid, asyncio.Lock())
            self._fifo_locks.setdefault(tid, asyncio.Lock())
            turn_id = turn["turn_id"]
            self._turns[turn_id] = state
            work = self._run(tid, text, turn, session_name=session_name, attachments=attachments)
            task = asyncio.create_task(work, name="webchat-turn")
            self._tasks[turn_id] = task
            queue.append(turn_id)
            task.add_done_callback(lambda completed: self._finished(turn_id, completed))
            return turn_id

    def _finished(self, turn_id: str, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("Web turn failed: reason=%s", type(error).__name__)
        state = self._turns.get(turn_id)
        self._tasks.pop(turn_id, None)
        self._started.discard(turn_id)
        self._settled.discard(turn_id)
        if state is not None:
            queue = self._queues.get(state.tid, [])
            if turn_id in queue:
                queue.remove(turn_id)
            if not queue:
                self._queues.pop(state.tid, None)
                self._preparation_locks.pop(state.tid, None)
                self._fifo_locks.pop(state.tid, None)
            if state.phase != "cancelled":
                self._turns.pop(turn_id, None)

    async def _recorded_phase(
        self, tid: str, turn_id: str, *, reply_only: bool = False
    ) -> str | None:
        before = None
        while True:
            entries, more = await self.runtime.history.read_page(tid, before=before, limit=200)
            for entry in entries:
                if entry.turn_id == turn_id and (not reply_only or entry.role == "bot"):
                    return "cancelled" if entry.status == "cancelled" else "turn_started"
            if not more or not entries:
                return None
            before = entries[0].seq

    async def cancel(
        self, tid: str, turn_id: str
    ) -> Literal["cancelled", "turn_started", "unknown_turn"]:
        state = self._turns.get(turn_id)
        if state is None:
            phase = await self._recorded_phase(tid, turn_id)
            return (
                "cancelled" if phase == "cancelled" else "turn_started" if phase else "unknown_turn"
            )
        if state.tid != tid:
            return "unknown_turn"
        async with state.transition:
            task = self._tasks.get(turn_id)
            if state.phase != "cancelled":
                if state.phase != "queued" or task is None or task.done():
                    return "turn_started"
                state.phase = "cancelled"
        if state.cancellation is None or (
            state.cancellation.done()
            and (state.cancellation.cancelled() or state.cancellation.exception() is not None)
        ):
            state.cancellation = asyncio.create_task(
                self._finish_cancel(state), name="webchat-cancel"
            )
            state.cancellation.add_done_callback(self._cancel_finished)
        # A disconnected request must not interrupt the history/outbox write sequence.
        await asyncio.shield(state.cancellation)
        return "cancelled"

    @staticmethod
    def _cancel_finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("Web turn cancellation failed: reason=%s", type(error).__name__)

    async def _finish_cancel(self, state: _QueuedTurn) -> None:
        await state.prepared.wait()
        turn = state.identity
        task = self._tasks.get(turn["turn_id"])
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        key = from_tid(state.tid)
        async with self.runtime.outbox.delivery_lock:
            if state.tid in self.blocked:
                self._turns.pop(turn["turn_id"], None)
                return
            if state.mirror_user and (
                await self.runtime.outbox.mirror_state(turn["user_entry_id"]) is None
            ):
                mirror_text, origin = user_mirror_fields(state.text, self._strings)
                await self.runtime.outbox.enqueue(
                    kind="user_mirror",
                    chat_id=key.chat_id,
                    topic_id=key.topic_id,
                    text=mirror_text,
                    origin=origin,
                    history_id=turn["user_entry_id"],
                )
            await self._save_cancelled(
                state.tid, turn["turn_id"], turn["user_entry_id"], state.text, state.received
            )
        self.runtime.drainer.wake()
        self._publish(state.tid, turn["turn_id"], "cancelled")
        self._turns.pop(turn["turn_id"], None)

    async def _save_cancelled(
        self, tid: str, turn_id: str, user_id: str, text: str, received: str
    ) -> None:
        entry = await self.runtime.history.get_entry(tid, user_id)
        if entry is None:
            await self.runtime.history.append(
                from_tid(tid),
                Entry(
                    role="user",
                    source="web",
                    text=text,
                    id=user_id,
                    turn_id=turn_id,
                    status="cancelled",
                    ts=received,
                ),
            )
        notices = {
            TranslationStore(language).chat("notice.queue_cancelled") for language in LANGUAGES
        }
        retained = await self.runtime.outbox.retained_items()
        sent = any(
            item.tid == tid
            and item.history_id == user_id
            and item.kind == "user_mirror"
            and (item.origin == "web_queue_cancelled" or item.text in notices)
            for item in retained
        )
        if not sent:
            key = from_tid(tid)
            await self.runtime.outbox.enqueue(
                kind="user_mirror",
                chat_id=key.chat_id,
                topic_id=key.topic_id,
                history_id=user_id,
                origin="web_queue_cancelled",
                text=self._strings.chat("notice.queue_cancelled"),
            )
        await complete_write(self._journal.mark, turn_id, "cancelled")

    async def _recover_admission(self, row: dict[str, str]) -> bool:
        """Return false only when conflicting history requires retaining the admission."""
        tid, turn_id, user_id = row["tid"], row["turn_id"], row["user_entry_id"]
        async with self.runtime.outbox.delivery_lock:
            if await self._recorded_phase(tid, turn_id, reply_only=True) is not None:
                return True
            entry = await self.runtime.history.get_entry(tid, user_id)
            if entry is not None:
                if not (
                    entry.role == "user"
                    and entry.source == "web"
                    and entry.turn_id == turn_id
                    and entry.text == row["text"]
                ):
                    logger.warning("Web queue admission has conflicting history")
                    return False
                if entry.status != "cancelled":
                    return True
            await self._save_cancelled(tid, turn_id, user_id, row["text"], row["ts"])
        return True

    async def recover_pending(self) -> None:
        """Cancel admissions orphaned by a previous process, before delivery/retention."""
        from ductor_bot.webchat.topics import WebTopics

        try:
            states = await complete_write(self._journal.read)
        except (OSError, ValueError):
            logger.warning("Web queue journal unavailable during startup")
            return
        deleted = WebTopics._read_deleted(self.bot._orch.paths.webchat_dir / "deleted_topics.json")
        keep = []
        for row, events in states.values():
            # A durable start belongs to inflight recovery, never queue cancellation.
            if events & {"started", "cancelled", "completed"}:
                continue
            if from_tid(row["tid"]).lock_key in deleted:
                continue
            try:
                if not await self._recover_admission(row):
                    keep.append(row)
            except (OSError, ValueError):
                keep.append(row)
                logger.warning("Web queue startup cancellation could not be persisted")
        try:
            await complete_write(
                self._journal.retire, set(states) - {row["turn_id"] for row in keep}
            )
        except OSError:
            logger.warning("Web queue journal compaction failed")

    async def _status(self, tid: str, reply_id: str, *, aborted: bool = False) -> str | None:
        try:
            history = self.runtime.history
            async with history._lock(tid):
                entries = await asyncio.to_thread(
                    history._read, history.directory / history_filename(tid)
                )
            for entry in reversed(entries):
                if entry.id == reply_id:
                    return entry.status or "ok"
        except Exception as exc:
            reason = type(exc).__name__
            logger.warning(
                "Web turn status unavailable: session=%s reason=%s",
                from_tid(tid).storage_key,
                reason,
            )
            return "ok"
        if not aborted:
            logger.warning(
                "Web turn status unavailable: session=%s reason=reply_missing",
                from_tid(tid).storage_key,
            )
        return None

    async def _reply(  # noqa: PLR0913 -- turn identity, status and named destination
        self,
        key: SessionKey,
        tid: str,
        text: str,
        turn: ChatLogTurn,
        status: str,
        *,
        session_name: str | None = None,
    ) -> None:
        if tid in self.blocked or status == "error":
            return
        if status == "aborted":
            if await self._status(tid, turn["reply_entry_id"], aborted=True) is None:
                await self.runtime.history.append(
                    key,
                    Entry(
                        role="bot",
                        source="web",
                        text=text,
                        id=turn["reply_entry_id"],
                        turn_id=turn["turn_id"],
                        status="aborted",
                    ),
                )
            if text:
                text += "\n\n" + self._strings.chat("chat_log.mirror_aborted")
        if not text:
            return
        routing: dict[str, Any] = (
            {"buttons_session": session_name} if session_name is not None else {}
        )
        async with self.runtime.outbox.delivery_lock:
            if tid in self.blocked:
                return
            await self.runtime.outbox.enqueue(
                kind="reply_mirror",
                chat_id=key.chat_id,
                topic_id=key.topic_id,
                text=text,
                history_id=turn["reply_entry_id"],
                **routing,
            )
        self.runtime.drainer.wake()

    async def _named_response(
        self,
        key: SessionKey,
        text: str,
        session_name: str,
        callbacks: StreamingCallbacks,
    ) -> OrchestratorResult:
        """Keep a named callback in its foreground session and record its web turn."""
        from ductor_bot.messenger.telegram.buttons import extract_button_rows
        from ductor_bot.orchestrator.core import _MessageDispatch
        from ductor_bot.orchestrator.flows import named_session_streaming

        registry = self.bot._orch._process_registry
        registry.clear_abort(key.chat_id)
        registry.clear_topic_abort(key.chat_id, key.topic_id)

        dispatch = _MessageDispatch(
            key=key, text=text, cmd=text.strip().lower(), transport_override="api"
        )
        result = None
        status: TurnStatus = "error"
        await self.runtime.recorder.begin(dispatch)
        try:
            result = await named_session_streaming(
                self.bot._orch, key, session_name, text, cbs=callbacks, transport_override="api"
            )
            status = "ok"
        except asyncio.CancelledError:
            status = "aborted"
            raise
        else:
            return result
        finally:
            await self.runtime.recorder.finish(dispatch, result, status=status)
            if result is not None and result._chat_log_entry_id is not None:
                _, rows = extract_button_rows(result.text, session_name=session_name)
                if rows is not None:
                    await self.runtime.history.record_buttons(
                        to_tid(key), result._chat_log_entry_id, rows
                    )

    async def _mirror_user(
        self, tid: str, text: str, turn: ChatLogTurn, attachments: AttachmentMessage | None
    ) -> None:
        key = from_tid(tid)
        async with self.runtime.outbox.delivery_lock:
            if tid in self.blocked:
                return
            mirror_text, origin = user_mirror_fields(
                attachments.caption if attachments else text, self._strings
            )
            await self.runtime.outbox.enqueue(
                kind="user_mirror",
                chat_id=key.chat_id,
                topic_id=key.topic_id,
                text=mirror_text,
                origin=origin,
                history_id=turn["user_entry_id"],
            )
            if attachments is not None:
                for item in attachments.files:
                    path = self.bot._orch.paths.workspace / item["path"]
                    await self.runtime.outbox.enqueue(
                        kind="user_mirror",
                        chat_id=key.chat_id,
                        topic_id=key.topic_id,
                        text=f"<file:{path}>",
                        origin="web_attachment",
                        title=item["name"],
                        history_id=turn["user_entry_id"],
                    )
        self.runtime.drainer.wake()

    async def _save_activity(self, state: _QueuedTurn) -> None:
        config = self.bot.config.webchat
        if config.tool_details == "off" or not state.activities or state.tid in self.blocked:
            return
        tid = state.tid
        reply_id = state.identity["reply_entry_id"]
        history = self.runtime.history
        try:
            if config.tool_details == "memory":
                reply = await history.get_entry(tid, reply_id)
                if reply is None or reply.role != "bot" or reply.imported or tid in self.blocked:
                    return
                self._memory_activity[(tid, reply_id)] = state.activities.copy()
                while len(self._memory_activity) > config.tool_details_memory_limit:
                    self._memory_activity.popitem(last=False)
            else:
                await history.record_activity(tid, reply_id, state.activities)
        except (OSError, UnicodeError) as exc:
            logger.warning("Web turn activity could not be retained: %s", type(exc).__name__)

    def activity_for_reply(self, tid: str, entry_id: str) -> list[dict[str, Any]] | None:
        """Return the activity retained in memory for a recorded reply."""
        return self._memory_activity.get((tid, entry_id))

    async def _run(  # noqa: C901, PLR0912, PLR0915 -- turn lifecycle, FIFO admission and named target
        self,
        tid: str,
        text: str,
        turn: ChatLogTurn,
        *,
        session_name: str | None = None,
        attachments: AttachmentMessage | None = None,
    ) -> None:
        key = from_tid(tid)
        state = self._turns[turn["turn_id"]]
        fifo = self._fifo_locks[tid]
        owns_fifo = False
        partial = ""
        status = "ok"
        try:
            if tid in self.blocked:
                return
            # A turn that skips mirroring must take its place behind earlier admissions.
            async with self._preparation_locks[tid]:
                if state.mirror_user:
                    await self._mirror_user(tid, text, turn, attachments)
            state.prepared.set()
            if state.phase == "cancelled":
                return
            self._publish(tid, turn["turn_id"], "queued")
            await fifo.acquire()
            owns_fifo = True
            pool = self.bot._orch._lock_pool
            assert pool is not None
            lock = pool.get(key.lock_key)
            async with lock:
                async with state.transition:
                    if tid in self.blocked or state.phase == "cancelled":
                        return
                    await complete_write(self._journal.mark, turn["turn_id"], "started")
                    state.phase = "started"
                    state.started_at = timestamp()
                    self._started.add(turn["turn_id"])
                    self._publish(tid, turn["turn_id"], "started")

                tool_details = self.bot.config.webchat.tool_details

                async def delta(value: str) -> None:
                    nonlocal partial
                    partial += value
                    state.activity = None
                    if tid not in self.blocked:
                        self.runtime.events.publish(
                            {"type": "delta", "tid": tid, "turn_id": turn["turn_id"], "text": value}
                        )

                async def tool(event: ToolUseEvent) -> None:
                    offset = len(partial)
                    name = (
                        normalize_tool_name(event.tool_name) if event.kind is not None else "tool"
                    )
                    detail = None
                    try:
                        vault = get_secret_vault(store_path(self.bot._orch.paths.ductor_home))
                        if event.kind is None:
                            name = await redact_tool_name(
                                normalize_tool_name(event.tool_name), vault
                            )
                        elif tool_details != "off" and vault is not None:
                            detail = await build_detail(event, vault)
                    except (VaultError, OSError):
                        pass
                    self._activity(state, "tool", name=name, offset=offset, detail=detail)

                async def system_status(value: str | None) -> None:
                    # Fixed status enums only: never stream arbitrary provider status values.
                    if value is None or system_status_label(value) is not None:
                        self._activity(state, "system_status", status=value)

                thinking_sent = False

                async def reasoning(value: str) -> None:
                    nonlocal thinking_sent
                    # Match Telegram's indicator-only reasoning mode; do not retain its text.
                    if not thinking_sent and value.strip():
                        thinking_sent = True
                        await system_status("thinking")

                source_token = chat_log_source.set("web")
                turn_token = chat_log_turn.set(turn)
                try:
                    with received_at():
                        if session_name is None:
                            result = await self.bot._orch.handle_message_streaming(
                                key,
                                text,
                                include_partial_messages=True,
                                on_text_delta=delta,
                                on_tool_activity=tool,
                                on_system_status=system_status,
                                on_reasoning_delta=reasoning,
                            )
                        else:
                            from ductor_bot.orchestrator.flows import StreamingCallbacks

                            result = await self._named_response(
                                key,
                                text,
                                session_name,
                                StreamingCallbacks(
                                    include_partial_messages=True,
                                    on_text_delta=delta,
                                    on_tool_activity=tool,
                                    on_system_status=system_status,
                                    on_reasoning_delta=reasoning,
                                ),
                            )
                    self._settled.add(turn["turn_id"])
                    registry = self.bot._orch._process_registry
                    aborted = registry.was_aborted(key.chat_id) or registry.was_aborted_topic(
                        key.chat_id, key.topic_id
                    )
                    status = (
                        await self._status(tid, turn["reply_entry_id"], aborted=aborted) or "ok"
                    )
                    if status != "error" and aborted:
                        status = "aborted"
                    partial = (
                        dedupe_file_tags(result.full_text)
                        if status == "ok" and result.full_text
                        else result.text or partial
                    )
                finally:
                    chat_log_turn.reset(turn_token)
                    chat_log_source.reset(source_token)
                await self._reply(key, tid, partial, turn, status, session_name=session_name)
                if (
                    status == "ok"
                    and partial
                    and result.exit_notice
                    and result._exit_notice_entry_id is not None
                ):
                    try:
                        async with self.runtime.outbox.delivery_lock:
                            if tid not in self.blocked:
                                await self.runtime.outbox.enqueue(
                                    kind="reply_mirror",
                                    chat_id=key.chat_id,
                                    topic_id=key.topic_id,
                                    text=result.exit_notice,
                                    history_id=result._exit_notice_entry_id,
                                )
                        self.runtime.drainer.wake()
                    except Exception:
                        logger.warning("Exit notice delivery failed", exc_info=True)
        except asyncio.CancelledError:
            status = "aborted"
            if state.phase == "started":
                await self._reply(key, tid, partial, turn, status, session_name=session_name)
            raise
        except Exception as exc:
            status = "error"
            logger.warning(
                "Web turn failed: session=%s reason=%s", key.storage_key, type(exc).__name__
            )
        finally:
            state.prepared.set()
            if owns_fifo:
                fifo.release()
            self._started.discard(turn["turn_id"])
            if state.phase == "started":
                try:
                    await complete_write(self._journal.mark, turn["turn_id"], "completed")
                except OSError:
                    logger.warning("Web queue completion receipt could not be persisted")
                await self._save_activity(state)
            if state.phase != "cancelled":
                self._publish(tid, turn["turn_id"], "done" if status == "ok" else status)

    async def cancel_pending(self, chat_id: int) -> None:
        """Cancel all queued web turns for a chat without touching its active turn."""
        pending = [
            (state.tid, turn_id)
            for turn_id, state in self._turns.items()
            if from_tid(state.tid).chat_id == chat_id and state.phase == "queued"
        ]
        for tid, turn_id in pending:
            await self.cancel(tid, turn_id)

    async def abort(self, tid: str, *, deleting: bool = False) -> int:
        active = next(
            (turn_id for turn_id in self._queues.get(tid, []) if turn_id in self._started), None
        )
        task = self._tasks.get(active) if active else None
        if deleting:
            tasks = [
                self._tasks[turn_id]
                for turn_id in self._queues.get(tid, [])
                if turn_id in self._tasks and turn_id != active
            ]
            for queued in tasks:
                queued.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        key = from_tid(tid)
        killed = await self.bot._orch._process_registry.kill_by_chat_topic(
            key.chat_id, key.topic_id
        )
        if (
            task is not None
            and not task.done()
            and (deleting or (killed == 0 and active not in self._settled))
        ):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return killed

    async def discard_topic(self, tid: str) -> None:
        for key in list(self._memory_activity):
            if key[0] == tid:
                del self._memory_activity[key]
        await complete_write(self._journal.drop_topic, tid)

    async def stop(self) -> None:
        tasks = list(self._tasks.items())
        for turn_id, task in tasks:
            state = self._turns.get(turn_id)
            if turn_id not in self._settled and (state is None or state.cancellation is None):
                task.cancel()
        await asyncio.gather(*(task for _turn_id, task in tasks), return_exceptions=True)
        cancellations = [
            state.cancellation for state in self._turns.values() if state.cancellation is not None
        ]
        await asyncio.gather(*cancellations, return_exceptions=True)
