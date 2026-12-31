"""Async wrapper around the Claude Code CLI."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
import tempfile
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache, partial
from pathlib import Path
from shutil import which
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ductor_bot.cli.autocompact import (
    autocompact_env,
    claude_autocompact_flag_supported,
    claude_settings_use_file,
    merge_claude_settings,
)
from ductor_bot.cli.base import (
    BaseCLI,
    CLIConfig,
    add_cli_opt,
    format_cli_cmd,
    write_private_temp_file,
)
from ductor_bot.cli.claude_accounts import (
    DEFAULT_SLOT,
    SlotRegistry,
    detect_auth_failure_kind,
    detect_rate_limit,
    resolve_ductor_home,
    slot_is_api_key,
)
from ductor_bot.cli.claude_usage import UsageStore, extract_usage_events, usage_file_path
from ductor_bot.cli.executor import (
    PostHandler,
    SubprocessResult,
    SubprocessSpec,
    _default_post_handler,
    run_oneshot_subprocess,
    run_streaming_subprocess,
)
from ductor_bot.cli.gemini_utils import create_system_prompt_file
from ductor_bot.cli.slot_rotation import (
    UNPARSABLE_RESET_COOLDOWN_SECONDS,
    AttemptOutcome,
    RotationResult,
    build_auth_fallback_prefix,
    build_fallback_prefix,
    build_reauth_notice,
    build_unparsable_prefix,
    clear_auth_failure,
    current_slot_candidates,
    hot_slots,
    make_registry,
    parse_reset_from_text,
    record_auth_failure,
    record_cooldown,
    record_subscription_retry_failure,
    reserve_probe,
    reserve_slot,
    run_with_rotation,
    slot_extra_env,
)
from ductor_bot.cli.stream_events import (
    AssistantTextDelta,
    ModelFallbackEvent,
    ResultEvent,
    StreamEvent,
    ToolUseEvent,
    parse_model_fallback,
    parse_stream_line,
)
from ductor_bot.cli.types import (
    CLIResponse,
    ExitAfterAnswer,
    ModelFallback,
    make_exit_after_answer,
)
from ductor_bot.config import resolve_user_timezone

if TYPE_CHECKING:
    from ductor_bot.cli.timeout_controller import TimeoutController

logger = logging.getLogger(__name__)

# System prompts go to the CLI as 0600 temp files and the user prompt over stdin,
# so neither shows up in the process list (``ps``) or hits the argv size cap.
_SYSTEM_PREFIX = "ductor_system_"
_APPEND_PREFIX = "ductor_append_"
_ACCOUNT_SWITCH_FLAG = "--allow-account-switch"

# Allow for split deltas across the longest fixed auth phrase, about 86 characters.
_DIAGNOSTIC_CHECK_CHARS = 120
# The observed subscription error is about 230 characters and fits in one short message.
_MAX_PENDING_DIAGNOSTIC_CHARS = 600


@dataclass(slots=True)
class _PromptFiles:
    """Temp files carrying the configured system prompts for one CLI run."""

    system: str | None = None
    append: str | None = None
    settings: str | None = None
    settings_dir: str | None = None
    parameters: list[str] | None = None


@dataclass(slots=True)
class _StreamAnswer:
    """Track only events emitted by the stdout line handler."""

    text: list[str] = field(default_factory=list)
    answer: str | None = None
    model_fallback: ModelFallback | None = None

    def observe(self, event: StreamEvent) -> None:
        if isinstance(event, AssistantTextDelta):
            self.text.append(event.text)
        elif isinstance(event, ModelFallbackEvent):
            self.model_fallback = event.model_fallback
        elif isinstance(event, ResultEvent):
            event.model_fallback = self.model_fallback
            self.answer = None if event.is_error else (event.result or "".join(self.text))

    def exit_after_answer(self, code: int | None) -> ExitAfterAnswer | None:
        return make_exit_after_answer(code, self.answer)


@dataclass(slots=True)
class _StreamPassOutcome:
    """Buffered result of one streaming pass (used to decide fallback)."""

    events: list[StreamEvent] = field(default_factory=list)
    final_result: ResultEvent | None = None
    stderr_text: str = ""
    returncode: int | None = None
    rate_limit_events: list[object] = field(default_factory=list)
    stream_answer: _StreamAnswer = field(default_factory=_StreamAnswer)
    stale_killed: bool = False


def _account_switch_flag_supported(cli: str) -> bool:
    """Omit the flag when a help probe fails, allowing the next call to retry."""
    try:
        return _probe_account_switch_flag(cli)
    except (OSError, subprocess.SubprocessError):
        return False


@lru_cache(maxsize=8)
def _probe_account_switch_flag(cli: str) -> bool:
    """Cache completed --help probes only; never invoke a model."""
    result = subprocess.run(
        [cli, "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
        check=True,
    )
    return _ACCOUNT_SWITCH_FLAG.encode() in result.stdout + result.stderr


def _resume_args(cli: str, session_id: str) -> list[str]:
    """Let a resumed session continue under the account now in use when the CLI allows it."""
    flag = [_ACCOUNT_SWITCH_FLAG] if _account_switch_flag_supported(cli) else []
    return [*flag, "--resume", session_id]


class ClaudeCodeCLI(BaseCLI):
    """Async wrapper around the Claude Code CLI."""

    def __init__(self, config: CLIConfig) -> None:
        self._config = config
        self._working_dir = Path(config.working_dir).resolve()
        self._cli = self._find_cli()
        self._registry: SlotRegistry | None = None
        self._usage_store = UsageStore(usage_file_path(Path(config.ductor_home) / "workspace"))
        home = Path(config.ductor_home).expanduser()
        slot_workspace = home / "workspace"
        if config.claude_accounts or resolve_ductor_home(slot_workspace) != home:
            self._registry = make_registry(working_dir=slot_workspace)
        logger.info("CLI wrapper: cwd=%s, model=%s", self._working_dir, config.model)

    @staticmethod
    def _find_cli() -> str:
        path = which("claude")
        if not path:
            msg = (
                "claude CLI not found on PATH. "
                "Install via: npm install -g @anthropic-ai/claude-code"
            )
            raise FileNotFoundError(msg)
        return path

    def _build_command(
        self,
        resume_session: str | None = None,
        continue_session: bool = False,
        *,
        prompt_files: _PromptFiles | None = None,
    ) -> list[str]:
        """Build the CLI argv. The user prompt is never part of it (stdin only)."""
        cfg = self._config
        files = prompt_files or _PromptFiles()
        cmd = [self._cli, "-p", "--output-format", "json"]

        add_cli_opt(cmd, "--permission-mode", cfg.permission_mode)
        add_cli_opt(cmd, "--model", cfg.model)
        if cfg.reasoning_effort and cfg.reasoning_effort != "default":
            cmd += ["--effort", cfg.reasoning_effort]
        add_cli_opt(cmd, "--system-prompt-file", files.system)
        add_cli_opt(cmd, "--append-system-prompt-file", files.append)
        add_cli_opt(
            cmd,
            "--max-turns",
            str(cfg.max_turns) if cfg.max_turns is not None else None,
        )
        add_cli_opt(
            cmd,
            "--max-budget-usd",
            str(cfg.max_budget_usd) if cfg.max_budget_usd is not None else None,
        )

        if cfg.allowed_tools:
            cmd += ["--allowedTools", *cfg.allowed_tools]
        if cfg.disallowed_tools:
            cmd += ["--disallowedTools", *cfg.disallowed_tools]

        if resume_session:
            cmd += _resume_args(self._cli, resume_session)
        elif continue_session:
            cmd.append("--continue")

        # Add extra CLI parameters before the separator
        if files.parameters is None:
            if cfg.autocompact != "default" and claude_settings_use_file(cfg.cli_parameters):
                raise ValueError("File settings require per-attempt private settings preparation")
            parameters = merge_claude_settings(
                cfg.cli_parameters, cfg.autocompact, self._working_dir
            )
        else:
            parameters = files.parameters
        cmd.extend(parameters)
        if isinstance(cfg.autocompact, int) and claude_autocompact_flag_supported(self._cli):
            cmd += ["--autocompact", str(cfg.autocompact)]

        if "--verbose" not in cmd:
            cmd.insert(1, "--verbose")
        return cmd

    # ------------------------------------------------------------------
    # Slot selection helpers
    # ------------------------------------------------------------------

    def _slot_extra_env(self, slot_name: str) -> dict[str, str]:
        """Return the env overrides that pin the CLI to *slot_name*."""
        return {
            **slot_extra_env(
                slot_name,
                working_dir=str(Path(self._config.ductor_home) / "workspace"),
            ),
            **autocompact_env("claude", self._config.autocompact),
        }

    def _default_timezone(self) -> ZoneInfo:
        return resolve_user_timezone(self._config.user_timezone)

    # ------------------------------------------------------------------
    # send() — non-streaming
    # ------------------------------------------------------------------

    async def send(
        self,
        prompt: str,
        resume_session: str | None = None,
        continue_session: bool = False,
        timeout_seconds: float | None = None,
        timeout_controller: TimeoutController | None = None,
    ) -> CLIResponse:
        """Send a prompt and return the final result (with optional fallback)."""

        async def _attempt(slot: str | None) -> tuple[AttemptOutcome, CLIResponse]:
            response, rate_limit_events = await self._send_once(
                prompt,
                resume_session=resume_session,
                continue_session=continue_session,
                timeout_seconds=timeout_seconds,
                timeout_controller=timeout_controller,
                slot_name=slot,
            )
            outcome = AttemptOutcome(
                returncode=response.returncode,
                is_error=response.is_error,
                stderr=response.stderr,
                result_text=response.result or "",
                rate_limit_events=rate_limit_events,
            )
            return outcome, response.model_copy(update={"stderr": response.stderr[:2000]})

        accounts = await current_slot_candidates(
            Path(self._config.ductor_home), self._config.claude_accounts
        )
        rotation = await run_with_rotation(
            accounts=accounts,
            registry=self._registry,
            default_tz=self._default_timezone(),
            attempt=_attempt,
            model=self._config.model or "",
        )
        return self._apply_send_prefix(rotation)

    def _apply_send_prefix(self, rotation: RotationResult[CLIResponse]) -> CLIResponse:
        """Turn a :class:`RotationResult` into the final CLIResponse."""
        assert rotation.payload is not None  # accounts empty path still attempts once
        payload = rotation.payload

        if rotation.reauth_required:
            return payload.model_copy(
                update={"result": (payload.result or payload.stderr) + build_reauth_notice()}
            )
        if rotation.first_auth_slot is not None and rotation.slot is not None:
            prefix = build_auth_fallback_prefix(rotation.first_auth_slot, rotation.slot)
            return payload.model_copy(update={"result": prefix + (payload.result or "")})

        if rotation.unparsable_stderr is not None:
            prefix = build_unparsable_prefix(rotation.unparsable_stderr)
            return payload.model_copy(update={"result": prefix + (payload.result or "")})

        # Fallback prefix applies only when an earlier slot was rate-limited
        # *and* a later slot actually succeeded (all_rate_limited=False).
        if (
            rotation.first_rl_slot is not None
            and rotation.first_rl_reset is not None
            and rotation.slot is not None
            and not rotation.all_rate_limited
        ):
            prefix = build_fallback_prefix(
                rotation.first_rl_slot,
                rotation.slot,
                rotation.first_rl_reset,
                self._default_timezone(),
                reset_estimated=rotation.first_rl_reset_estimated,
            )
            return payload.model_copy(update={"result": prefix + (payload.result or "")})

        return payload

    async def _send_once(  # noqa: PLR0913
        self,
        prompt: str,
        *,
        resume_session: str | None,
        continue_session: bool,
        timeout_seconds: float | None,
        timeout_controller: TimeoutController | None,
        slot_name: str | None,
    ) -> tuple[CLIResponse, list[object]]:
        """Execute one non-streaming pass using *slot_name* (or CLI default)."""
        prompt_files = self._write_prompt_files()
        usage_output = b""

        def parse_output(stdout: bytes, stderr: bytes, returncode: int | None) -> CLIResponse:
            nonlocal usage_output
            usage_output = stdout
            return _parse_response(
                stdout,
                stderr,
                returncode,
                private_output=self._config.private_task_question,
                truncate_stderr=False,
            )

        try:
            cmd = await asyncio.to_thread(
                self._build_command, resume_session, continue_session, prompt_files=prompt_files
            )
            extra_env = self._slot_extra_env(slot_name or "claude")
            exec_cmd, use_cwd = cmd, str(self._working_dir)
            _log_cmd(exec_cmd)
            captured_at = int(time.time())
            response = await run_oneshot_subprocess(
                config=self._config,
                spec=SubprocessSpec(
                    exec_cmd,
                    use_cwd,
                    prompt,
                    timeout_seconds,
                    timeout_controller,
                    stdin_text=prompt,
                    extra_env=extra_env or None,
                ),
                parse_output=parse_output,
                provider_label="CLI",
            )
            await self._capture_usage(usage_output, slot_name, captured_at=captured_at)
            return response, extract_usage_events(usage_output)
        finally:
            await _cleanup_prompt_files(prompt_files)

    # ------------------------------------------------------------------
    # send_streaming()
    # ------------------------------------------------------------------

    def _build_command_streaming(
        self,
        resume_session: str | None = None,
        continue_session: bool = False,
        *,
        prompt_files: _PromptFiles | None = None,
    ) -> list[str]:
        """Build CLI command with --output-format stream-json."""
        cmd = self._build_command(resume_session, continue_session, prompt_files=prompt_files)
        try:
            idx = cmd.index("json")
            cmd[idx] = "stream-json"
        except ValueError:
            pass
        if "--verbose" not in cmd:
            cmd.insert(1, "--verbose")
        if self._config.include_partial_messages:
            cmd.append("--include-partial-messages")
        return cmd

    async def send_streaming(  # noqa: C901, PLR0912, PLR0915 -- live auth/quota rotation
        self,
        prompt: str,
        resume_session: str | None = None,
        continue_session: bool = False,
        timeout_seconds: float | None = None,
        timeout_controller: TimeoutController | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Send a prompt and yield stream events live as they arrive.

        Hold opening text for diagnostic detection across deltas. Release prose
        at the check threshold and hold matching diagnostics up to the length limit.
        """
        accounts = await current_slot_candidates(
            Path(self._config.ductor_home), self._config.claude_accounts
        )
        model = self._config.model or ""
        hot = await hot_slots(self._registry, accounts, model=model) if accounts else []

        first_auth_slot: str | None = None
        first_rl_slot: str | None = None
        first_rl_reset = None
        first_rl_reset_estimated = False

        attempted = False
        last_error: ResultEvent | None = None
        pending: list[StreamEvent] = []
        for slot in hot:
            with reserve_slot(self._registry, slot) as reserved:
                if not reserved:
                    continue
                pending.clear()
                opening_text = ""
                diagnostic_matched = False
                body_started = False
                attempted = True
                capture = _StreamPassOutcome()
                mtimes = (
                    await asyncio.to_thread(self._registry.credential_mtimes, slot)
                    if self._registry
                    else {}
                )
                auth_prefix = (
                    build_auth_fallback_prefix(first_auth_slot, slot)
                    if first_auth_slot is not None
                    else ""
                )
                quota_prefix = (
                    build_fallback_prefix(
                        first_rl_slot,
                        slot,
                        first_rl_reset,
                        self._default_timezone(),
                        reset_estimated=first_rl_reset_estimated,
                    )
                    if first_rl_slot is not None and first_rl_reset is not None
                    else ""
                )
                notice = auth_prefix or quota_prefix

                stream = self._stream_attempt(
                    prompt,
                    resume_session=resume_session,
                    continue_session=continue_session,
                    timeout_seconds=timeout_seconds,
                    timeout_controller=timeout_controller,
                    slot_name=slot,
                    capture=capture,
                )
                async with contextlib.aclosing(stream):
                    async for event in stream:
                        if isinstance(event, ResultEvent):
                            # Defer final result emission until we decide on retry.
                            continue
                        if not body_started:
                            if isinstance(event, AssistantTextDelta):
                                opening_text += event.text
                            tool_started = isinstance(event, ToolUseEvent)
                            if not diagnostic_matched and (
                                tool_started
                                or len(opening_text.lstrip()) >= _DIAGNOSTIC_CHECK_CHARS
                            ):
                                diagnostic_matched = _matches_rotation_diagnostic(opening_text)
                                body_started = not diagnostic_matched
                            if tool_started or (
                                diagnostic_matched
                                and len(opening_text) > _MAX_PENDING_DIAGNOSTIC_CHARS
                            ):
                                body_started = True
                            if not body_started and (
                                pending or isinstance(event, AssistantTextDelta)
                            ):
                                pending.append(event)
                                continue
                        if notice and (
                            opening_text.strip()
                            or (isinstance(event, AssistantTextDelta) and event.text.strip())
                        ):
                            yield AssistantTextDelta(type="assistant", text=notice)
                            notice = ""
                        for held in pending:
                            yield held
                        pending.clear()
                        yield event

                final = capture.final_result
                returncode = capture.returncode
                if returncode is None and final is not None:
                    returncode = final.returncode
                attempt = AttemptOutcome(
                    returncode=returncode,
                    is_error=bool(final.is_error) if final is not None else False,
                    stderr=capture.stderr_text,
                    result_text=final.result if final is not None else "",
                )

                if (
                    not (
                        self._registry and slot_is_api_key(self._registry.state_path.parent / slot)
                    )
                    and (
                        failure_kind := detect_auth_failure_kind(
                            returncode=attempt.returncode,
                            is_error=attempt.is_error,
                            stderr=attempt.stderr,
                            result=attempt.result_text,
                        )
                    )
                    is not None
                ):
                    await record_auth_failure(self._registry, slot, mtimes, kind=failure_kind)
                    if first_auth_slot is None:
                        first_auth_slot = slot
                    if final is not None:
                        last_error = final.model_copy(
                            update={
                                "result": (final.result or capture.stderr_text)
                                + build_reauth_notice()
                            }
                        )
                    continue

                retry_failed = False
                if returncode == 0 and not attempt.is_error:
                    await clear_auth_failure(self._registry, slot, mtimes)
                elif returncode not in (0, None) or attempt.is_error:
                    retry_failed = await record_subscription_retry_failure(
                        self._registry, slot, mtimes
                    )

                is_rl = detect_rate_limit(
                    returncode=attempt.returncode,
                    is_error=attempt.is_error,
                    stderr=attempt.stderr,
                    result=attempt.result_text,
                )

                if not is_rl:
                    if retry_failed:
                        last_error = final
                        continue
                    result_prefix = auth_prefix if returncode == 0 and not attempt.is_error else ""
                    result_prefix = (result_prefix or quota_prefix) if final is not None else ""
                    if notice and result_prefix and opening_text.strip():
                        yield AssistantTextDelta(type="assistant", text=result_prefix)
                    for event in pending:
                        yield event
                    if final is not None:
                        yield (
                            final.model_copy(
                                update={"result": result_prefix + (final.result or "")}
                            )
                            if result_prefix
                            else final
                        )
                    return

                reset_dt = parse_reset_from_text(
                    attempt.stderr + "\n" + attempt.result_text,
                    self._default_timezone(),
                )
                reset_estimated = reset_dt is None
                if reset_dt is None:
                    logger.warning(
                        "Claude slot=%s reset time unparsable — cooling down for 1 hour",
                        slot,
                    )
                    reset_dt = datetime.fromtimestamp(
                        time.time() + UNPARSABLE_RESET_COOLDOWN_SECONDS, tz=self._default_timezone()
                    )

                await record_cooldown(
                    self._registry,
                    slot,
                    reset_dt.timestamp(),
                    model=model,
                    estimated=reset_estimated,
                    events=capture.rate_limit_events,
                )
                if first_rl_slot is None:
                    first_rl_slot = slot
                    first_rl_reset = reset_dt
                    first_rl_reset_estimated = reset_estimated
                logger.info("Claude slot=%s rate-limited (reset %s)", slot, reset_dt.isoformat())
                last_error = final
                if final is not None and first_auth_slot is not None:
                    last_error = final.model_copy(
                        update={
                            "result": (final.result or capture.stderr_text) + build_reauth_notice()
                        }
                    )

        if last_error is not None:
            # Let the messenger send the final error without marking text as streamed.
            yield last_error
        else:
            for event in pending:
                yield event
        if attempted:
            return

        remaining = [slot for slot in accounts if slot not in hot]
        if remaining:
            logger.info("Claude: no hot slot available; probing one slot")
            async with reserve_probe(self._registry, remaining) as top:
                stream = self._stream_single_attempt_with_cooldown(
                    prompt,
                    resume_session=resume_session,
                    continue_session=continue_session,
                    timeout_seconds=timeout_seconds,
                    timeout_controller=timeout_controller,
                    slot_name=top,
                    record_on_rate_limit=True,
                )
                async with contextlib.aclosing(stream):
                    async for event in stream:
                        yield event
            return

        stream = self._send_streaming_once(
            prompt,
            resume_session=resume_session,
            continue_session=continue_session,
            timeout_seconds=timeout_seconds,
            timeout_controller=timeout_controller,
            slot_name=None,
        )
        async with contextlib.aclosing(stream):
            async for event in stream:
                yield event

    async def _stream_attempt(  # noqa: PLR0913
        self,
        prompt: str,
        *,
        resume_session: str | None,
        continue_session: bool,
        timeout_seconds: float | None,
        timeout_controller: TimeoutController | None,
        slot_name: str,
        capture: _StreamPassOutcome,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Run one streaming pass live, capturing stderr/result for rotation decisions.

        Events are yielded live as they arrive from the subprocess. The
        first ``ResultEvent`` is additionally stashed in *capture* so the
        caller can inspect it for rate-limit detection without buffering
        the whole stream.
        """
        prompt_files = self._write_prompt_files()
        usage_events: list[tuple[object, int]] = []
        try:
            cmd = await asyncio.to_thread(
                self._build_command_streaming,
                resume_session,
                continue_session,
                prompt_files=prompt_files,
            )
            extra_env = self._slot_extra_env(slot_name)
            exec_cmd, use_cwd = cmd, str(self._working_dir)
            _log_cmd(exec_cmd, streaming=True)

            stream = run_streaming_subprocess(
                config=self._config,
                spec=SubprocessSpec(
                    exec_cmd,
                    use_cwd,
                    prompt,
                    timeout_seconds,
                    timeout_controller,
                    stdin_text=prompt,
                    extra_env=extra_env or None,
                    terminate_on_close=slot_name != DEFAULT_SLOT,
                ),
                line_handler=partial(
                    self._usage_line_handler,
                    usage_events=usage_events,
                    stream_answer=capture.stream_answer,
                ),
                provider_label="CLI",
                post_handler=_make_capturing_post_handler(capture),
            )
            async with contextlib.aclosing(stream):
                async for event in stream:
                    if isinstance(event, ResultEvent) and capture.final_result is None:
                        capture.final_result = event
                    yield event
            if capture.final_result is not None and not capture.stale_killed:
                capture.final_result = capture.final_result.model_copy(
                    update={
                        "exit_after_answer": capture.stream_answer.exit_after_answer(
                            capture.returncode
                        ),
                    }
                )
        finally:
            capture.rate_limit_events = [event for event, _ in usage_events]
            try:
                await self._save_usage_events(usage_events, slot_name)
            finally:
                await _cleanup_prompt_files(prompt_files)

    async def _stream_single_attempt_with_cooldown(  # noqa: C901, PLR0913 -- auth/quota probe
        self,
        prompt: str,
        *,
        resume_session: str | None,
        continue_session: bool,
        timeout_seconds: float | None,
        timeout_controller: TimeoutController | None,
        slot_name: str,
        record_on_rate_limit: bool,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream a single slot live; update cooldown if result is rate-limited.

        Used for the "all slots cooling down" fallback path where we still
        want to attempt the top slot for user feedback and record any new
        cooldown we observe, but we do NOT retry on other slots.
        """
        capture = _StreamPassOutcome()
        mtimes = (
            await asyncio.to_thread(self._registry.credential_mtimes, slot_name)
            if self._registry
            else {}
        )
        stream = self._stream_attempt(
            prompt,
            resume_session=resume_session,
            continue_session=continue_session,
            timeout_seconds=timeout_seconds,
            timeout_controller=timeout_controller,
            slot_name=slot_name,
            capture=capture,
        )
        async with contextlib.aclosing(stream):
            async for event in stream:
                if not isinstance(event, ResultEvent):
                    yield event

        if not record_on_rate_limit:
            if capture.final_result is not None:
                yield capture.final_result
            return

        final = capture.final_result
        returncode = capture.returncode
        if returncode is None and final is not None:
            returncode = final.returncode
        failure_kind = (
            None
            if (self._registry and slot_is_api_key(self._registry.state_path.parent / slot_name))
            else detect_auth_failure_kind(
                returncode=returncode,
                is_error=bool(final.is_error) if final is not None else False,
                stderr=capture.stderr_text,
                result=final.result if final is not None else "",
            )
        )
        is_auth_failure = failure_kind is not None
        if failure_kind is not None:
            await record_auth_failure(self._registry, slot_name, mtimes, kind=failure_kind)
        elif returncode == 0 and final is not None and not final.is_error:
            await clear_auth_failure(self._registry, slot_name, mtimes)
        elif returncode not in (0, None) or (final is not None and final.is_error):
            await record_subscription_retry_failure(self._registry, slot_name, mtimes)
        if final is not None:
            if is_auth_failure:
                final = final.model_copy(
                    update={"result": (final.result or capture.stderr_text) + build_reauth_notice()}
                )
            yield final

        if not is_auth_failure and detect_rate_limit(
            returncode=returncode,
            is_error=bool(final.is_error) if final is not None else False,
            stderr=capture.stderr_text,
            result=final.result if final is not None else "",
        ):
            reset_dt = parse_reset_from_text(
                capture.stderr_text + "\n" + (final.result if final else ""),
                self._default_timezone(),
            )
            reset_estimated = reset_dt is None
            if reset_dt is None:
                logger.warning(
                    "Claude slot=%s reset time unparsable — cooling down for 1 hour", slot_name
                )
                reset_dt = datetime.fromtimestamp(
                    time.time() + UNPARSABLE_RESET_COOLDOWN_SECONDS, tz=self._default_timezone()
                )
            await record_cooldown(
                self._registry,
                slot_name,
                reset_dt.timestamp(),
                model=self._config.model or "",
                estimated=reset_estimated,
                events=capture.rate_limit_events,
            )

    async def _send_streaming_once(  # noqa: PLR0913
        self,
        prompt: str,
        *,
        resume_session: str | None,
        continue_session: bool,
        timeout_seconds: float | None,
        timeout_controller: TimeoutController | None,
        slot_name: str | None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Run one streaming pass, yielding events as they are parsed."""
        prompt_files = self._write_prompt_files()
        usage_events: list[tuple[object, int]] = []
        stream_answer = _StreamAnswer()

        async def post_handler(result: SubprocessResult) -> AsyncGenerator[StreamEvent, None]:
            async for event in _default_post_handler(result):
                out = event
                if isinstance(event, ResultEvent):
                    out = event.model_copy(
                        update={
                            "exit_after_answer": stream_answer.exit_after_answer(
                                result.process.returncode
                            ),
                            "model_fallback": stream_answer.model_fallback,
                        }
                    )
                yield out

        try:
            cmd = await asyncio.to_thread(
                self._build_command_streaming,
                resume_session,
                continue_session,
                prompt_files=prompt_files,
            )
            extra_env = self._slot_extra_env(slot_name or "claude")
            exec_cmd, use_cwd = cmd, str(self._working_dir)
            _log_cmd(exec_cmd, streaming=True)

            stream = run_streaming_subprocess(
                config=self._config,
                spec=SubprocessSpec(
                    exec_cmd,
                    use_cwd,
                    prompt,
                    timeout_seconds,
                    timeout_controller,
                    stdin_text=prompt,
                    extra_env=extra_env or None,
                ),
                line_handler=partial(
                    self._usage_line_handler, usage_events=usage_events, stream_answer=stream_answer
                ),
                provider_label="CLI",
                post_handler=post_handler,
            )
            async with contextlib.aclosing(stream):
                async for event in stream:
                    yield event
        finally:
            try:
                await self._save_usage_events(usage_events, slot_name)
            finally:
                await _cleanup_prompt_files(prompt_files)

    async def _capture_usage(
        self, output: str | bytes, slot_name: str | None, *, captured_at: int
    ) -> None:
        events = [(event, captured_at) for event in extract_usage_events(output)]
        await self._save_usage_events(events, slot_name)

    async def _save_usage_events(
        self, events: list[tuple[object, int]], slot_name: str | None
    ) -> None:
        for event, captured_at in events:
            try:
                await asyncio.to_thread(
                    self._usage_store.record, slot_name or "claude", event, captured_at=captured_at
                )
            except Exception as exc:
                logger.warning("Claude usage save failed: %s", type(exc).__name__)

    async def _usage_line_handler(
        self,
        line: str,
        *,
        usage_events: list[tuple[object, int]],
        stream_answer: _StreamAnswer | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        if '"rate_limit_event"' in line:
            captured_at = int(time.time())
            usage_events.extend((event, captured_at) for event in extract_usage_events(line))
        async for event in _claude_line_handler(
            line, include_partial_messages=self._config.include_partial_messages
        ):
            if stream_answer is not None:
                stream_answer.observe(event)
            yield event

    def _write_prompt_files(self) -> _PromptFiles:
        """Write the configured system prompts to private temp files (always)."""
        cfg = self._config
        files = _PromptFiles()
        try:
            files.parameters = merge_claude_settings(
                cfg.cli_parameters, cfg.autocompact, self._working_dir
            )
            if cfg.autocompact != "default" and claude_settings_use_file(cfg.cli_parameters):
                files.settings_dir = tempfile.mkdtemp(prefix="ductor_settings_")
                settings_index = files.parameters.index("--settings") + 1
                files.settings = write_private_temp_file(
                    files.parameters[settings_index],
                    prefix="settings_",
                    suffix=".json",
                    directory=files.settings_dir,
                )
                files.parameters[settings_index] = files.settings
            if cfg.system_prompt:
                files.system = create_system_prompt_file(cfg.system_prompt, prefix=_SYSTEM_PREFIX)
            if cfg.append_system_prompt:
                files.append = create_system_prompt_file(
                    cfg.append_system_prompt, prefix=_APPEND_PREFIX
                )
        except BaseException:
            _unlink_prompt_files(files)
            raise
        return files


def _unlink_prompt_files(files: _PromptFiles) -> None:
    for path in (files.system, files.append, files.settings):
        if path:
            with contextlib.suppress(OSError):
                Path(path).unlink(missing_ok=True)
    if files.settings_dir:
        with contextlib.suppress(OSError):
            Path(files.settings_dir).rmdir()


async def _cleanup_prompt_files(files: _PromptFiles) -> None:
    """Delete both temp files in one worker call (best effort, cancel-safe)."""
    await asyncio.to_thread(_unlink_prompt_files, files)


def _matches_rotation_diagnostic(text: str) -> bool:
    """Check a delta for the same text patterns used to classify failed attempts."""
    return detect_auth_failure_kind(
        returncode=1, is_error=True, stderr="", result=text
    ) is not None or detect_rate_limit(returncode=1, is_error=True, stderr="", result=text)


def _make_capturing_post_handler(
    outcome: _StreamPassOutcome,
) -> PostHandler:
    """Build an executor post-handler that captures full stderr into *outcome*.

    Mirrors the executor's default post handler (yielding a synthetic
    ``ResultEvent`` on non-zero exit), but additionally stashes the full
    stderr and returncode in *outcome* so the fallback layer can parse the
    reset time accurately.
    """

    async def _post(result: SubprocessResult) -> AsyncGenerator[StreamEvent, None]:
        outcome.stderr_text = (
            result.stderr_bytes.decode(errors="replace") if result.stderr_bytes else ""
        )
        outcome.returncode = result.process.returncode
        outcome.stale_killed = result.stale_killed
        # Claude CLI emits a rich final `result` event on rate limits
        # (is_error=true, result="You've hit your limit ..."); only synthesize
        # a placeholder when the stream did NOT already produce one, so we
        # don't clobber the real haystack that detect_rate_limit() needs.
        if result.process.returncode != 0 and outcome.final_result is None:
            yield ResultEvent(
                type="result",
                result=outcome.stderr_text[:500],
                is_error=True,
                returncode=result.process.returncode,
            )

    return _post


async def _claude_line_handler(
    line: str, *, include_partial_messages: bool = False
) -> AsyncGenerator[StreamEvent, None]:
    """Parse a single Claude stream-json line into stream events."""
    for event in parse_stream_line(line, include_partial_messages=include_partial_messages):
        yield event


def _log_cmd(cmd: list[str], *, streaming: bool = False) -> None:
    """Log the Claude CLI command with redacted, truncated long values."""
    kind = "stream cmd" if streaming else "cmd"
    logger.info("CLI %s: %s", kind, format_cli_cmd(cmd))


def _parse_response(
    stdout: bytes,
    stderr: bytes,
    returncode: int | None,
    *,
    private_output: bool = False,
    truncate_stderr: bool = True,
) -> CLIResponse:
    """Parse CLI subprocess output into a CLIResponse."""
    stderr_text = stderr.decode(errors="replace") if stderr else ""
    if truncate_stderr:
        stderr_text = stderr_text[:2000]
    if stderr_text:
        logger.warning(
            "CLI stderr: %s",
            f"private exit={returncode} bytes={len(stderr)}"
            if private_output
            else stderr_text[:500],
        )

    raw = stdout.decode().strip()
    if not raw:
        logger.error("CLI returned empty output (exit=%s)", returncode)
        return CLIResponse(
            result=stderr_text[:2000].strip(),
            is_error=True,
            returncode=returncode,
            stderr=stderr_text,
        )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.exception(
            "Failed to parse CLI JSON: %s",
            f"private exit={returncode} bytes={len(stdout)}" if private_output else raw[:500],
            exc_info=not private_output,
        )
        return CLIResponse(result=raw, is_error=True, returncode=returncode, stderr=stderr_text)

    # When --verbose is combined with --output-format json, Claude CLI emits a
    # JSON array of events (system init, assistant messages, rate-limit, result)
    # instead of a single dict. Extract the final 'result' entry so downstream
    # code still receives a dict.
    model_fallback = None
    if isinstance(data, list):
        model_fallback = next(
            (
                found
                for evt in reversed(data)
                if isinstance(evt, dict) and (found := parse_model_fallback(evt))
            ),
            None,
        )
        result_entry = next(
            (
                evt
                for evt in reversed(data)
                if isinstance(evt, dict) and evt.get("type") == "result"
            ),
            None,
        )
        if result_entry is None:
            logger.error(
                "CLI returned array without a 'result' event: %s",
                f"private exit={returncode} bytes={len(stdout)}" if private_output else raw[:500],
            )
            return CLIResponse(result=raw, is_error=True, returncode=returncode, stderr=stderr_text)
        data = result_entry

    response = CLIResponse(
        session_id=data.get("session_id"),
        result=data.get("result", ""),
        is_error=data.get("is_error", False),
        returncode=returncode,
        stderr=stderr_text,
        duration_ms=data.get("duration_ms"),
        duration_api_ms=data.get("duration_api_ms"),
        num_turns=data.get("num_turns"),
        model_fallback=model_fallback,
    )

    if response.is_error:
        logger.error(
            "CLI error: %s",
            f"private exit={returncode} chars={len(response.result)}"
            if private_output
            else response.result[:200],
        )
    else:
        if data.get("type") == "result":
            response.exit_after_answer = make_exit_after_answer(returncode, response.result)
        logger.info(
            "CLI done session=%s turns=%s duration_ms=%.0f",
            (response.session_id or "?")[:8],
            response.num_turns,
            response.duration_ms or 0,
        )

    return response
