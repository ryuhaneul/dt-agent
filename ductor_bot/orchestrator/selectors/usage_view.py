"""Localized usage text and refresh buttons, independent of command handlers."""

from __future__ import annotations

import time
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from ductor_bot.cli.claude_accounts import (
    host_slot_config_dir,
    resolve_ductor_home,
    slot_kind,
)
from ductor_bot.config import AgentConfig, resolve_user_timezone
from ductor_bot.i18n import t
from ductor_bot.orchestrator.selectors.models import (
    SELECTOR_MSG_LIMIT,
    Button,
    ButtonGrid,
    utf16_length,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from zoneinfo import ZoneInfo

    from ductor_bot.cli.claude_usage import SlotUsage
    from ductor_bot.cli.codex_usage import CodexUsage


_FABLE_WINDOW = "seven_day_overage_included"
_WINDOW_LABELS = {"five_hour": "5h", "seven_day": "7d", _FABLE_WINDOW: "Fbl"}


def _half_up(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def usage_bar(utilization: float) -> str:
    """Render ten cells using half-up rounding, clipping only the bar."""
    filled = max(0, min(10, _half_up(Decimal(str(utilization)) * 10)))
    return "█" * filled + "░" * (10 - filled)


def window_label(minutes: int | None) -> str:
    """Format the server's duration without assuming a fixed pair of windows."""
    if minutes is None:
        return "?"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def _clock(epoch: float, now: float, timezone: ZoneInfo) -> str:
    try:
        value = datetime.fromtimestamp(epoch, timezone)
        today = datetime.fromtimestamp(now, timezone).date()
        return value.strftime("%H:%M" if value.date() == today else "%m/%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return "?"


def _older_fable_capture(
    usage: SlotUsage, captured: str, now: float, timezone: ZoneInfo
) -> str | None:
    fable = usage.windows.get(_FABLE_WINDOW)
    if fable is None or fable.captured_at >= usage.captured_at:
        return None
    fable_time = _clock(fable.captured_at, now, timezone)
    return fable_time if fable_time != captured else None


def _window_text(
    label: str,
    utilization: float,
    reset: int | None,
    *,
    now: float,
    timezone: ZoneInfo,
) -> str:
    prefix = f"{label:>3}"
    if reset is not None and now >= reset:
        return f"{prefix} " + t("usage.reset", time=_clock(reset, now, timezone))
    percent = _half_up(Decimal(str(utilization)) * 100)
    suffix = f"  {_clock(reset, now, timezone)}" if reset is not None else ""
    return f"{prefix} {usage_bar(utilization)} {percent:>3}%{suffix}"


def render_account_usage_lines(
    usage: SlotUsage | None,
    config: AgentConfig,
    *,
    now: float | None = None,
) -> list[str]:
    """Render saved Claude slot windows followed by the capture time."""
    if usage is None or not usage.windows:
        return []
    current = time.time() if now is None else now
    timezone = resolve_user_timezone(config.user_timezone)
    lines = [
        _window_text(
            label,
            window.utilization,
            window.resets_at,
            now=current,
            timezone=timezone,
        )
        for name, label in _WINDOW_LABELS.items()
        if (window := usage.windows.get(name)) is not None
    ]
    captured = _clock(usage.captured_at, current, timezone)
    capture_line = t("usage.captured", time=captured)
    if (fable_time := _older_fable_capture(usage, captured, current, timezone)) is not None:
        capture_line += f" · {_WINDOW_LABELS[_FABLE_WINDOW]} {fable_time}"
    lines.append(capture_line)
    return lines


def slot_omission(
    lengths: list[int],
    total: int,
    remaining: int,
    key: str,
    *,
    line_length: Callable[[str], int] = utf16_length,
) -> tuple[int, str]:
    """Drop trailing sections only if their omission notice needs more room."""
    shown = len(lengths)
    while shown < total:
        notice = t(key, n=total - shown)
        if 1 + line_length(notice) <= remaining or shown == 0:
            return shown, notice
        shown -= 1
        remaining += lengths[shown]
    return shown, ""


def _claude_slot_lines(
    title: str, usage: SlotUsage | None, now: float, timezone: ZoneInfo
) -> list[str]:
    if usage is None:
        return [title, t("usage.empty")]
    limited = usage.windows.get(usage.rate_limit_type or "")
    if usage.status == "rejected" and limited is not None and now < limited.resets_at:
        title += " ⛔"
    captured = _clock(usage.captured_at, now, timezone)
    title += " · " + t("usage.captured", time=captured)
    if not usage.windows:
        return [title, t("usage.empty")]
    lines = [
        title,
        *(
            _window_text(label, window.utilization, window.resets_at, now=now, timezone=timezone)
            for key, label in _WINDOW_LABELS.items()
            if (window := usage.windows.get(key)) is not None
        ),
    ]
    if (fable_time := _older_fable_capture(usage, captured, now, timezone)) is not None:
        lines.append(f"{_WINDOW_LABELS[_FABLE_WINDOW]:>3} " + t("usage.captured", time=fable_time))
    return lines


def render_usage(
    config: AgentConfig,
    slots: dict[str, SlotUsage],
    codex: CodexUsage | None,
    *,
    now: float | None = None,
) -> str:
    """Build only the fixed-width block's body; callers choose transport wrapping."""
    current = time.time() if now is None else now
    timezone = resolve_user_timezone(config.user_timezone)
    heading = t("usage.title", time=_clock(current, current, timezone))
    codex_lines: list[str] = []
    if codex is None:
        codex_lines.append("Codex  " + t("usage.loading"))
    elif codex.error is not None:
        reason = "invalid_response" if codex.error == "chatgpt_auth_required" else codex.error
        codex_lines.append("Codex  " + t("usage.failed", reason=t(f"usage.{reason}")))
    else:
        title = "Codex"
        if codex.captured_at is not None:
            title += " · " + t("usage.queried", time=_clock(codex.captured_at, current, timezone))
        codex_lines.append(title)
        codex_lines.extend(
            _window_text(
                window_label(window.window_minutes),
                window.used_percent / 100,
                window.resets_at,
                now=current,
                timezone=timezone,
            )
            for window in codex.windows
        )
        if not codex.windows:
            codex_lines.append(t("usage.empty"))
    # Telegram leaves the newline before the closing code fence visible.
    remaining = SELECTOR_MSG_LIMIT - utf16_length("\n".join([heading, *codex_lines, ""]))
    sections: list[list[str]] = []
    lengths: list[int] = []
    names = config.claude_accounts or ["claude"]
    home = resolve_ductor_home(config.ductor_home)
    for name in names:
        title = f"Claude · {name}"
        kind = slot_kind(host_slot_config_dir(home, name))
        section = (
            [title, t(f"accounts.{kind}")]
            if kind in {"api_key", "api_key_detached"}
            else _claude_slot_lines(title, slots.get(name), current, timezone)
        )
        length = 1 + utf16_length("\n".join(section))
        if length > remaining:
            break
        sections.append(section)
        lengths.append(length)
        remaining -= length

    shown, notice = slot_omission(lengths, len(names), remaining, "usage.slots_more")
    lines = [heading]
    for section in sections[:shown]:
        lines.extend(section)
    if notice:
        lines.append(notice)
    lines.extend(codex_lines)
    return "\n".join(lines)


def usage_buttons() -> ButtonGrid:
    """Create the refresh callback without registering a transport handler."""
    return ButtonGrid(rows=[[Button(text=t("usage.refresh"), callback_data="usg:refresh")]])
