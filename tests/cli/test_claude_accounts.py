"""Tests for the Claude Code multi-slot account registry."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ductor_bot.cli.claude_accounts import (
    DEFAULT_SLOT,
    SlotRegistry,
    SlotSnapshot,
    container_slot_config_dir,
    detect_rate_limit,
    host_slot_config_dir,
    parse_reset_time,
    pick_slot,
    resolve_ductor_home,
    slot_is_authenticated,
    state_file_path,
)


class TestResolveDuctorHome:
    def test_workspace_leaf(self, tmp_path: Path) -> None:
        ws = tmp_path / "workspace"
        ws.mkdir()
        assert resolve_ductor_home(str(ws)) == tmp_path

    def test_non_workspace_leaf(self, tmp_path: Path) -> None:
        assert resolve_ductor_home(str(tmp_path)) == tmp_path


class TestSlotPaths:
    def test_host_slot_default(self, tmp_path: Path) -> None:
        assert host_slot_config_dir(tmp_path, "claude") == tmp_path / ".cli-auth" / "claude"

    def test_host_slot_alt(self, tmp_path: Path) -> None:
        assert host_slot_config_dir(tmp_path, "claude-alt") == tmp_path / ".cli-auth" / "claude-alt"

    def test_container_slot_default(self) -> None:
        assert container_slot_config_dir("claude") == "/ductor/.cli-auth/claude"

    def test_container_slot_alt(self) -> None:
        assert container_slot_config_dir("claude-work") == "/ductor/.cli-auth/claude-work"

    def test_state_file_location(self, tmp_path: Path) -> None:
        assert state_file_path(tmp_path) == tmp_path / ".cli-auth" / "_claude-slots.json"


class TestDetectRateLimit:
    def test_zero_returncode_never_matches(self) -> None:
        assert (
            detect_rate_limit(
                returncode=0,
                is_error=False,
                stderr="rate limit exhausted",
            )
            is False
        )

    def test_none_returncode_never_matches(self) -> None:
        # Treat None (timeout) as non-rate-limit
        assert (
            detect_rate_limit(
                returncode=None,
                is_error=True,
                stderr="quota exhausted",
            )
            is False
        )

    def test_rate_keyword_in_stderr(self) -> None:
        assert detect_rate_limit(
            returncode=1,
            is_error=True,
            stderr="Error: rate limit reached, resets 3pm",
        )

    def test_429_token(self) -> None:
        assert detect_rate_limit(
            returncode=2,
            is_error=True,
            stderr="HTTP 429 Too Many Requests",
        )

    def test_quota_token(self) -> None:
        assert detect_rate_limit(
            returncode=1,
            is_error=True,
            stderr="",
            result="quota exhausted, resets 15:00",
        )

    def test_benign_stderr_not_matched(self) -> None:
        assert (
            detect_rate_limit(
                returncode=1,
                is_error=True,
                stderr="Error: network unreachable",
            )
            is False
        )

    def test_empty_inputs_not_matched(self) -> None:
        assert detect_rate_limit(returncode=1, is_error=True, stderr="", result="") is False


class TestParseResetTime:
    def _now(self) -> datetime:
        # Fixed "now" at 2026-04-17 10:00 UTC for deterministic assertions.
        return datetime(2026, 4, 17, 10, 0, tzinfo=ZoneInfo("UTC"))

    def test_ampm_pm(self) -> None:
        now = self._now()
        reset = parse_reset_time("resets 3pm", now=now, default_tz=ZoneInfo("UTC"))
        assert reset is not None
        assert reset.hour == 15
        assert reset.minute == 0

    def test_ampm_am_next_day(self) -> None:
        now = self._now()  # 10:00 UTC
        reset = parse_reset_time("resets 9am", now=now, default_tz=ZoneInfo("UTC"))
        # 9am is before 10am — must roll to the next day
        assert reset is not None
        assert reset.hour == 9
        assert reset - now == timedelta(hours=23)

    def test_hhmm_at(self) -> None:
        now = self._now()
        reset = parse_reset_time(
            "resets at 15:30",
            now=now,
            default_tz=ZoneInfo("UTC"),
        )
        assert reset is not None
        assert reset.hour == 15
        assert reset.minute == 30

    def test_hhmm_bare(self) -> None:
        now = self._now()
        reset = parse_reset_time(
            "your quota resets 18:00",
            now=now,
            default_tz=ZoneInfo("UTC"),
        )
        assert reset is not None
        assert reset.hour == 18
        assert reset.minute == 0

    def test_hhmm_with_tz(self) -> None:
        now = self._now()
        reset = parse_reset_time(
            "resets 15:00 (America/Los_Angeles)",
            now=now,
            default_tz=ZoneInfo("UTC"),
        )
        assert reset is not None
        assert str(reset.tzinfo) == "America/Los_Angeles"
        assert reset.hour == 15
        assert reset.minute == 0

    def test_unknown_tz_falls_back_to_default(self) -> None:
        now = self._now()
        reset = parse_reset_time(
            "resets 15:00 (Atlantis/Capital)",
            now=now,
            default_tz=ZoneInfo("UTC"),
        )
        assert reset is not None
        assert str(reset.tzinfo) == "UTC"

    def test_twelve_am_is_midnight(self) -> None:
        now = self._now()
        reset = parse_reset_time("resets 12am", now=now, default_tz=ZoneInfo("UTC"))
        assert reset is not None
        assert reset.hour == 0

    def test_twelve_pm_is_noon(self) -> None:
        now = self._now()
        reset = parse_reset_time("resets 12pm", now=now, default_tz=ZoneInfo("UTC"))
        assert reset is not None
        assert reset.hour == 12

    def test_no_match_returns_none(self) -> None:
        now = self._now()
        assert parse_reset_time("no reset info here", now=now, default_tz=ZoneInfo("UTC")) is None

    def test_hour_out_of_range_returns_none(self) -> None:
        now = self._now()
        # "resets 99:99" matches the HH:MM pattern but both fields are out of
        # range — must not be silently clamped to "now".
        assert parse_reset_time("resets 99:99", now=now, default_tz=ZoneInfo("UTC")) is None

    def test_hour_out_of_range_with_at_returns_none(self) -> None:
        now = self._now()
        assert parse_reset_time("resets at 25:00", now=now, default_tz=ZoneInfo("UTC")) is None

    def test_minute_out_of_range_with_tz_returns_none(self) -> None:
        now = self._now()
        assert parse_reset_time("resets 12:99 (UTC)", now=now, default_tz=ZoneInfo("UTC")) is None


class TestPickSlot:
    def test_first_expired_slot_picked(self) -> None:
        now = 1000.0
        cooldowns = {"claude": 2000.0}  # still cooling down
        assert pick_slot(["claude", "claude-alt"], cooldowns, now=now) == "claude-alt"

    def test_all_expired_picks_first(self) -> None:
        now = 3000.0
        cooldowns = {"claude": 1000.0, "claude-alt": 2000.0}
        assert pick_slot(["claude", "claude-alt"], cooldowns, now=now) == "claude"

    def test_all_cooled_returns_none(self) -> None:
        now = 500.0
        cooldowns = {"claude": 1000.0, "claude-alt": 2000.0}
        assert pick_slot(["claude", "claude-alt"], cooldowns, now=now) is None

    def test_unknown_slot_considered_expired(self) -> None:
        # A slot with no recorded cooldown is considered available.
        assert pick_slot(["never-seen"], {}, now=1.0) == "never-seen"


class TestSlotRegistry:
    def test_load_missing_file(self, tmp_path: Path) -> None:
        reg = SlotRegistry(tmp_path / "state.json")
        snap = reg.load()
        assert snap.cooldowns == {}
        assert snap.last_used is None

    def test_save_then_load_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        reg = SlotRegistry(path)
        reg.save(SlotSnapshot(cooldowns={"claude": 123.45}, last_used="claude"))

        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["cooldowns"] == {"claude": 123.45}
        assert raw["last_used"] == "claude"

        snap = reg.load()
        assert snap.cooldowns == {"claude": 123.45}
        assert snap.last_used == "claude"

    def test_save_creates_parent_dir(self, tmp_path: Path) -> None:
        nested = tmp_path / ".cli-auth" / "_claude-slots.json"
        reg = SlotRegistry(nested)
        reg.save(SlotSnapshot(cooldowns={"claude": 1.0}))
        assert nested.is_file()

    def test_load_corrupted_file_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        path.write_text("not json at all", encoding="utf-8")
        reg = SlotRegistry(path)
        snap = reg.load()
        assert snap.cooldowns == {}

    def test_load_non_utf8_returns_empty_and_warns(self, tmp_path, caplog):
        path = tmp_path / "state.json"
        contents = b"private-state-content\xff"
        path.write_bytes(contents)
        with caplog.at_level(logging.WARNING):
            snapshot = SlotRegistry(path).load()
        assert snapshot == SlotSnapshot()
        assert "Failed to read" in caplog.text
        assert "invalid start byte" in caplog.text
        assert "private-state-content" not in caplog.text
        assert path.read_bytes() == contents

    @pytest.mark.parametrize(
        "contents",
        [b'{"cooldowns":{"bad":' + b"9" * 4301 + b"}}", b"[" * 100_000 + b"]" * 100_000],
        ids=["integer-limit", "deep-json"],
    )
    def test_load_invalid_json_limits_returns_empty_and_warns(self, tmp_path, caplog, contents):
        path = tmp_path / "state.json"
        path.write_bytes(contents)
        with caplog.at_level(logging.WARNING):
            snapshot = SlotRegistry(path).load()
        assert snapshot == SlotSnapshot()
        assert "Failed to read" in caplog.text
        assert path.read_bytes() == contents

    @pytest.mark.parametrize(
        "overflow",
        [10**400, -(10**400), float("nan"), float("inf"), float("-inf")],
        ids=["positive-overflow", "negative-overflow", "nan", "infinity", "negative-infinity"],
    )
    def test_load_skips_invalid_numbers_preserving_valid_state(self, tmp_path, overflow):
        path = tmp_path / "state.json"
        mtimes = {"credentials.json": None, ".credentials.json": None}
        path.write_text(
            json.dumps(
                {
                    "cooldowns": {"before": 123, "bad": overflow, "after": 456.5},
                    "last_used": "before",
                    "auth_failures": {"before": mtimes},
                }
            )
        )
        assert SlotRegistry(path).load() == SlotSnapshot(
            cooldowns={"before": 123.0, "after": 456.5},
            last_used="before",
            auth_failures={"before": mtimes},
        )

    @pytest.mark.parametrize(
        "contents",
        [
            b"not json",
            b"private-state-content\xff",
            json.dumps({"cooldowns": {"bad": 10**400, "good": 99}}).encode(),
            b'{"cooldowns":{"bad":' + b"9" * 4301 + b"}}",
            b"[" * 100_000 + b"]" * 100_000,
            b'{"cooldowns":{"nan":NaN,"inf":Infinity,"neg":-Infinity,"overflow":1e400,"good":99}}',
        ],
        ids=["invalid-json", "non-utf8", "overflow", "integer-limit", "deep-json", "nonfinite"],
    )
    def test_update_recovers_corrupt_state(self, tmp_path, contents):
        path = tmp_path / "state.json"
        path.write_bytes(contents)
        SlotRegistry(path).update(lambda snapshot: snapshot.cooldowns.update({"new": 123}))
        expected = {"new": 123}
        if b'"good"' in contents:
            expected["good"] = 99
        assert json.loads(path.read_text()) == {"cooldowns": expected}

    def test_load_ignores_non_numeric_cooldowns(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        path.write_text(
            json.dumps({"cooldowns": {"claude": "tomorrow", "alt": 99.0}}),
            encoding="utf-8",
        )
        reg = SlotRegistry(path)
        snap = reg.load()
        assert snap.cooldowns == {"alt": 99.0}

    def test_atomic_save_uses_tmp(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        reg = SlotRegistry(path)
        reg.save(SlotSnapshot(cooldowns={"claude": 1.0}))
        # tmp file should be gone after atomic replace
        assert not (tmp_path / "state.json.tmp").exists()
        assert path.is_file()


class TestSlotIsAuthenticated:
    def test_missing_dir(self, tmp_path: Path) -> None:
        assert slot_is_authenticated(tmp_path / "nope") is False

    def test_empty_dir(self, tmp_path: Path) -> None:
        (tmp_path / "claude").mkdir()
        assert slot_is_authenticated(tmp_path / "claude") is False

    def test_credentials_present(self, tmp_path: Path) -> None:
        d = tmp_path / "claude"
        d.mkdir()
        (d / "credentials.json").write_text("{}")
        assert slot_is_authenticated(d) is True

    def test_hidden_credentials_present(self, tmp_path: Path) -> None:
        d = tmp_path / "claude-alt"
        d.mkdir()
        (d / ".credentials.json").write_text("{}")
        assert slot_is_authenticated(d) is True


def test_default_slot_constant() -> None:
    assert DEFAULT_SLOT == "claude"


def test_pick_slot_uses_time_time_when_now_none() -> None:
    # Sanity — if no `now` is passed, it uses the current wall clock.
    pick = pick_slot(["claude"], {"claude": time.time() + 100})
    assert pick is None


@pytest.mark.parametrize("text", ["generate", "separate", "delimiter", "warning: no rate sampling"])
@pytest.mark.parametrize("is_error", [False, True])
def test_rate_limit_rejects_unrelated_words(text: str, is_error: bool) -> None:
    assert not detect_rate_limit(returncode=1, is_error=is_error, stderr=text, result=text)


@pytest.mark.parametrize("text", ["rate limit exceeded", "429 Too Many Requests", "usage limit reached … resets at 3pm"])
@pytest.mark.parametrize("is_error", [False, True])
def test_rate_limit_matches_actual_messages(text: str, is_error: bool) -> None:
    assert detect_rate_limit(returncode=1, is_error=is_error, stderr=text)


def test_successful_result_text_is_not_a_rate_limit() -> None:
    assert not detect_rate_limit(returncode=1, is_error=False, stderr="", result="rate limit")


def test_home_resolution_expands_tilde(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_ductor_home("~/agent/workspace") == tmp_path / "agent"



@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "Connection reset by peer",
        "fatal: git reset failed",
        "git reset --hard failed",
        "Connection reset after 3 retries",
        "fatal: git reset 1234567 failed",
        "Connection reset at 15:30 (UTC)",
    ],
)
def test_reset_transport_is_not_rate_limit(is_error, text):
    assert not detect_rate_limit(returncode=1, is_error=is_error, stderr=text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("You've hit your limit · resets 3pm", True),
        ("You've hit your 5-hour limit · resets 2:20pm (Asia/Seoul)", True),
        ("You've hit your context-window limit", False),
        ("Claude usage limit reached", True),
        ("5-hour limit reached · resets 3pm", True),
        ("Error: rate limit reached, resets 3pm", True),
        ("quota exhausted, resets 15:00", True),
        ("429 Too Many Requests", True),
        ("rate limit exceeded", True),
        ("resets 3pm", False),
        ("resets at 15:30", False),
        ("resets 15:00 (America/Los_Angeles)", False),
        ("resets Apr 5, 3pm", False),
        ("resets April 5, 2027, 3pm", False),
        ("resets in 2 hours", False),
    ],
)
def test_reset_phrases_require_limit_context(text, expected):
    assert detect_rate_limit(returncode=1, is_error=True, stderr=text) is expected
    assert not detect_rate_limit(returncode=1, is_error=False, stderr="", result=text)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "error",
    [
        "Connection reset after 3 retries",
        "fatal: git reset 1234567 failed",
        "Connection reset at 15:30 (UTC)",
    ],
)
async def test_reset_errors_do_not_cool_or_switch_accounts(tmp_path, monkeypatch, streaming, error):
    from ductor_bot.cli.base import CLIConfig
    from ductor_bot.cli.claude_provider import ClaudeCodeCLI
    from ductor_bot.cli.stream_events import ResultEvent
    from tests.cli.test_claude_provider import _install_slot_cli, _read_slot_calls

    home, control, calls = _install_slot_cli(tmp_path, monkeypatch)
    control.write_text(json.dumps({"limited": ["claude-a"], "error": error}))
    cli = ClaudeCodeCLI(
        CLIConfig(
            provider="claude",
            model="opus",
            ductor_home=home,
            working_dir=str(tmp_path),
            claude_accounts=["claude-a", "claude-b"],
        )
    )
    if streaming:
        events = [event async for event in cli.send_streaming("hello")]
        result = next(event.result for event in events if isinstance(event, ResultEvent))
    else:
        result = (await cli.send("hello")).result
    assert result == error
    assert [Path(row["auth"]).name for row in _read_slot_calls(calls)] == ["claude-a"]
    assert not list(home.rglob("_claude-slots.json"))



@pytest.mark.parametrize("text", ["context window exhausted", "Disk quota exceeded", "quota"])
@pytest.mark.parametrize("is_error", [False, True])
def test_resource_errors_are_not_claude_rate_limits(text, is_error):
    assert not detect_rate_limit(returncode=1, is_error=is_error, stderr=text)


@pytest.mark.parametrize(
    ("text", "expected_time"),
    [
        ("You've hit your session limit · resets 10:40pm (Asia/Seoul)", (22, 40)),
        ("You've hit your session limit · resets 12:40pm (Asia/Seoul)", (12, 40)),
        ("You've hit your session limit · resets 1pm (Asia/Seoul)", (13, 0)),
        ("You've hit your session limit · resets 4am (Asia/Seoul)", (4, 0)),
        ("You've hit your session limit · resets 5:40pm (Asia/Seoul)", (17, 40)),
        ("You've hit your session limit · resets 5:50am (Asia/Seoul)", (5, 50)),
        ("You've hit your session limit · resets 5am (Asia/Seoul)", (5, 0)),
        ("You've hit your session limit · resets 6:30pm (Asia/Seoul)", (18, 30)),
        ("You've hit your session limit · resets 6pm (Asia/Seoul)", (18, 0)),
        (
            "You've reached your Fable 5 limit. Run /usage-credits to continue or switch models with /model.",
            None,
        ),
    ],
)
def test_recorded_account_limits_and_reset_times(text, expected_time):
    from ductor_bot.cli.slot_rotation import parse_reset_from_text

    assert detect_rate_limit(returncode=1, is_error=True, stderr="", result=text)
    reset = parse_reset_from_text(text, ZoneInfo("Asia/Seoul"))
    if expected_time is None:
        assert reset is None
    else:
        assert reset is not None
        assert (reset.hour, reset.minute) == expected_time
        assert reset.tzinfo == ZoneInfo("Asia/Seoul")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "API Error: 500 Internal server error. This is a server-side issue, usually temporary — try again in a moment. If it persists, check https://status.claude.com.",
            False,
        ),
        (
            "API Error: 529 Overloaded. This is a server-side issue, usually temporary — try again in a moment. If it persists, check https://status.claude.com.",
            False,
        ),
        (
            "API Error: Server is temporarily limiting requests (not your usage limit) · Rate limited",
            True,
        ),
        ("API Error: Unable to connect to API (ConnectionRefused)", False),
        ("Failed to authenticate. API Error: 401 Invalid authentication credentials", False),
        (
            "Failed to authenticate. API Error: 401 The socket connection was closed unexpectedly. For more information, pass `verbose: true` in the second argument to fetch()",
            False,
        ),
        ("Failed to authenticate: OAuth session expired and could not be refreshed", False),
        ("Not logged in · Please run /login", False),
        (
            "There's an issue with the selected model (claude-fable-5). It may not exist or you may not have access to it. Run --model to pick a different model.",
            False,
        ),
        (
            "Your organization has disabled Claude subscription access for Claude Code · Use an Anthropic API key instead, or ask your admin to enable access",
            False,
        ),
    ],
)
def test_recorded_other_api_errors(text, expected):
    assert detect_rate_limit(returncode=1, is_error=True, stderr="", result=text) is expected


@pytest.mark.parametrize("text", [
    "You have hit the context limit",
    "hit the token limit",
    "Tool output hit the 30000-character limit",
    "You've reached your context window limit",
    "cli.js:429:1234",
    "hit your context limit",
])
def test_non_usage_limits_do_not_trigger_rotation(text):
    assert not detect_rate_limit(returncode=1, is_error=True, stderr=text)


@pytest.mark.parametrize("text", [
    "You've hit your session limit · resets 3pm",
    "usage limit reached",
    "hit the usage limit",
    "hit the limit",
    "429 Too Many Requests",
])
def test_usage_limits_still_trigger_rotation(text):
    assert detect_rate_limit(returncode=1, is_error=True, stderr=text)



@pytest.mark.parametrize(("text", "expected"), [
    ("Context limit reached", False), ("CONTEXT LIMIT REACHED", False),
    ("limit reached", True), ("Usage limit reached", True),
])
def test_context_limit_is_not_a_usage_limit(text, expected):
    assert detect_rate_limit(returncode=1, is_error=True, stderr=text) is expected


# Claude Code 2.1.326 auth error text; first case is the user's exact diagnostic.
_AUTH_EXPIRED = (
    "Failed to authenticate: this login reached its time limit and cannot be renewed. "
    "Run claude auth login to sign in again, or use claude setup-token and set "
    "CLAUDE_CODE_OAUTH_TOKEN for unattended jobs"
)


@pytest.mark.parametrize("channel", ["stderr", "result"])
@pytest.mark.parametrize(
    "text",
    [
        _AUTH_EXPIRED,
        _AUTH_EXPIRED.upper(),
        _AUTH_EXPIRED + "\r\n",
        "Warning: configuration notice\r\n" + _AUTH_EXPIRED,
        _AUTH_EXPIRED.replace("claude auth login", "`claude auth login`").replace(
            "claude setup-token", "`claude setup-token`"
        ),
        "Login expired · Please run /login",
        "\x1b[31mLogin expired · Please run /login\x1b[0m",
        "Error: Failed to authenticate: OAuth token revoked. Please log in again",
        "API Error: 401 Failed to authenticate: OAuth token revoked. Please log in again",
        "   Not logged in · Please run /login",
        "Login reached its time limit · Please run /login",
        "OAuth token revoked · Please run /login",
        "Failed to authenticate: OAuth token revoked. Please log in again or contact your administrator.",
        "Failed to authenticate: this login reached its time limit · Sign in again to continue",
        "Authentication required · Sign in again to continue",
        "Not logged in · Please run /login",
        "Not logged in. Run claude auth login to authenticate.",
        "Session expired. Please run /login to sign in again.",
        "Anthropic profile login expired · Re-authenticate your Anthropic profile",
        "Login expired · Run /login to sign in again, or re-authenticate your Anthropic profile",
    ],
)
def test_detect_auth_failure_cli_diagnostics(text, channel):
    from ductor_bot.cli.claude_accounts import detect_auth_failure

    assert detect_auth_failure(
        returncode=1,
        is_error=True,
        stderr=text if channel == "stderr" else "",
        result=text if channel == "result" else "",
    )


@pytest.mark.parametrize("returncode", [0, None, 1])
@pytest.mark.parametrize("is_error", [False, True])
def test_auth_failure_obeys_process_and_result_error_flags(returncode, is_error):
    from ductor_bot.cli.claude_accounts import detect_auth_failure

    assert detect_auth_failure(
        returncode=returncode,
        is_error=is_error,
        stderr="",
        result=_AUTH_EXPIRED,
    ) is (returncode == 1 and is_error)


@pytest.mark.parametrize(
    "text",
    [
        "Here is how to authenticate with an API.",
        "Authentication error · This may be a temporary network issue, please try again",
        "Authentication error · The gateway could not authenticate with its upstream provider",
        "Could not refresh your login because another Claude Code process is refreshing it",
        "Could not refresh your login: the disk that holds the Claude Code config directory is full",
        "Invalid API key · Fix external API key",
        "Invalid auth token · Fix external auth token",
        "MCP authentication failed",
        "HTTP 401 Unauthorized",
    ],
)
def test_detect_auth_failure_does_not_match_unrelated_errors(text):
    from ductor_bot.cli.claude_accounts import detect_auth_failure

    assert not detect_auth_failure(returncode=1, is_error=True, stderr=text, result=text)


@pytest.mark.parametrize("filename", ["credentials.json", ".credentials.json"])
@pytest.mark.parametrize("change", ["modified", "removed", "created"])
async def test_auth_failure_state_tracks_both_credential_filenames(tmp_path, filename, change):
    import os

    from ductor_bot.cli.slot_rotation import record_auth_failure

    registry = SlotRegistry(tmp_path / "_claude-slots.json")
    slot = tmp_path / "claude-a"
    slot.mkdir()
    credential = slot / filename
    if change != "created":
        credential.write_text("{}")
    await record_auth_failure(registry, "claude-a", registry.credential_mtimes("claude-a"))
    # Re-open the file-backed registry as another process would.
    registry = SlotRegistry(registry.state_path)
    assert "claude-a" in registry.load().auth_failures
    registry.update(lambda snapshot: snapshot.cooldowns.update({"claude-b": 1234}))
    assert "claude-a" in registry.load().auth_failures
    if change == "modified":
        old = credential.stat().st_mtime_ns
        os.utime(credential, ns=(old + 1000000, old + 1000000))
    elif change == "removed":
        credential.unlink()
    else:
        credential.write_text("{}")
    assert registry.load().auth_failures == {}
    assert registry.load().cooldowns == {"claude-b": 1234}


@pytest.mark.parametrize(
    "raw", [[], None, {"claude-a": 1}, {"claude-a": {}}, {"claude-a": {"credentials.json": "bad"}}]
)
def test_malformed_auth_failure_state_is_ignored(tmp_path, raw):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"cooldowns": {"claude-b": 1234}, "auth_failures": raw}))
    snapshot = SlotRegistry(path).load()
    assert snapshot.auth_failures == {}
    assert snapshot.cooldowns == {"claude-b": 1234}


@pytest.mark.parametrize("channel", ["stderr", "result"])
@pytest.mark.parametrize(
    "text",
    [
        "[mcp:foo] Not logged in · Please run /login\nError: max turns",
        "Tool failed; output was: Not logged in · Please run /login",
    ],
)
def test_auth_diagnostic_must_start_its_own_line(channel, text):
    from ductor_bot.cli.claude_accounts import detect_auth_failure

    assert not detect_auth_failure(
        returncode=1,
        is_error=True,
        stderr=text if channel == "stderr" else "",
        result=text if channel == "result" else "",
    )


@pytest.mark.parametrize(
    "contents",
    [
        "{}",
        '{"apiKeyHelper": ""}',
        '{"apiKeyHelper": null}',
        '{"apiKeyHelper": 1}',
        "[]",
        "invalid",
        '{"apiKeyHelper": "helper.sh"}',
        '{"apiKeyHelper": " "}',
    ],
)
def test_api_key_slot_requires_nonempty_top_level_string(tmp_path, contents):
    from ductor_bot.cli.claude_accounts import slot_is_api_key

    (tmp_path / "settings.json").write_text(contents)
    expected = contents in ('{"apiKeyHelper": "helper.sh"}', '{"apiKeyHelper": " "}')
    assert slot_is_api_key(tmp_path) is expected
    assert slot_is_authenticated(tmp_path) is expected


def test_api_key_slot_rejects_link_missing_and_directory_settings(tmp_path):
    from ductor_bot.cli.claude_accounts import slot_is_api_key

    settings = tmp_path / "settings.json"
    assert not slot_is_api_key(tmp_path)
    target = tmp_path / "shared.json"
    target.write_text('{"apiKeyHelper": "helper.sh"}')
    settings.symlink_to(target)
    assert not slot_is_api_key(tmp_path)
    assert not slot_is_authenticated(tmp_path)
    settings.unlink()
    settings.mkdir()
    assert not slot_is_api_key(tmp_path)


@pytest.mark.parametrize("target_name", ["outside", "slot-sibling"])
def test_api_key_slot_rejects_settings_outside_slot(tmp_path, target_name):
    from ductor_bot.cli.claude_accounts import slot_is_api_key

    slot = tmp_path / "slot"
    slot.mkdir()
    outside = tmp_path / target_name
    outside.mkdir()
    target = outside / "settings.json"
    target.write_text('{"apiKeyHelper": "helper.sh"}')
    (slot / "settings.json").symlink_to(target)
    assert not slot_is_api_key(slot)


def test_api_key_slot_rejects_symlink_loop(tmp_path):
    from ductor_bot.cli.claude_accounts import slot_is_api_key

    settings = tmp_path / "settings.json"
    settings.symlink_to(settings)
    assert not slot_is_api_key(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        "Credit balance is too low",
        "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing.",
    ],
)
@pytest.mark.parametrize("returncode", [0, 1, None])
@pytest.mark.parametrize("source", ["stderr", "error_result", "normal_result"])
def test_credit_exhaustion_detection(text, returncode, source):
    assert detect_rate_limit(
        returncode=returncode,
        is_error=source == "error_result",
        stderr=text if source == "stderr" else "",
        result=text if source != "stderr" else "",
    ) is (returncode == 1 and source != "normal_result")


def test_registry_ignores_stored_api_key_auth_failure(tmp_path):
    slot = tmp_path / "claude-api"
    slot.mkdir()
    (slot / "settings.json").write_text('{"apiKeyHelper": "helper.sh"}')
    registry = SlotRegistry(tmp_path / "slots.json")
    registry.state_path.write_text(
        json.dumps(
            {
                "auth_failures": {"claude-api": registry.credential_mtimes("claude-api")},
                "cooldowns": {"claude-api": 123},
            }
        )
    )
    assert registry.load().auth_failures == {}
    assert registry.load().cooldowns == {"claude-api": 123}


_SUBSCRIPTION_UNAVAILABLE = (
    "Claude Code can't use your Claude subscription, usually because a payment is past due "
    "· Pay or renew at https://claude.ai/settings/billing"
)


@pytest.mark.parametrize("returncode", [0, None, 1])
@pytest.mark.parametrize("source", ["stderr", "error_result", "normal_result"])
@pytest.mark.parametrize(
    "text",
    [
        _SUBSCRIPTION_UNAVAILABLE,
        _SUBSCRIPTION_UNAVAILABLE.upper(),
        "Warning: config notice\r\n  " + _SUBSCRIPTION_UNAVAILABLE + "\r\n",
        "\x1b[31mError: " + _SUBSCRIPTION_UNAVAILABLE + "\x1b[0m",
        "API Error: 403 " + _SUBSCRIPTION_UNAVAILABLE,
        _SUBSCRIPTION_UNAVAILABLE.split(" · ", maxsplit=1)[0] + " · Contact support",
    ],
)
def test_subscription_failure_detection_obeys_error_flags(text, returncode, source):
    from ductor_bot.cli.claude_accounts import detect_auth_failure

    assert detect_auth_failure(
        returncode=returncode,
        is_error=source == "error_result",
        stderr=text if source == "stderr" else "",
        result=text if source != "stderr" else "",
    ) is (returncode == 1 and source != "normal_result")
    assert not detect_rate_limit(returncode=returncode, is_error=True, stderr=text)


@pytest.mark.parametrize(
    "text",
    [
        "The diagnostic being explained is: " + _SUBSCRIPTION_UNAVAILABLE,
        "[mcp:billing] " + _SUBSCRIPTION_UNAVAILABLE,
        "Tool failed; output was: " + _SUBSCRIPTION_UNAVAILABLE,
        "Your payment is past due",
        "Claude subscription expired",
        "API Error: 403 permission denied",
        "Claude Code can't use your Claude subscription, usually because of a network issue",
        _SUBSCRIPTION_UNAVAILABLE.replace("past due", "past dues"),
        "Your credit balance is too low to access the Anthropic API.",
    ],
)
def test_subscription_failure_does_not_match_other_diagnostics(text):
    from ductor_bot.cli.claude_accounts import detect_auth_failure

    assert not detect_auth_failure(returncode=1, is_error=True, stderr=text, result=text)


def test_model_cooldown_state_round_trip(tmp_path):
    from ductor_bot.cli.claude_accounts import CooldownReason, SlotCooldownReasons

    registry = SlotRegistry(tmp_path / "slots.json")
    snapshot = SlotSnapshot(
        cooldowns={"claude-a": 10.0},
        last_used="claude-a",
        model_cooldowns={"claude-a": {"": 20.0, "model-a": 30.0}},
        cooldown_reasons={
            "claude-a": SlotCooldownReasons(
                slot=CooldownReason("five_hour"),
                models={"model-a": CooldownReason("seven_day_overage_included", True)},
            ),
        },
    )
    registry.save(snapshot)
    assert registry.load() == snapshot
    assert json.loads(registry.state_path.read_text())["cooldown_reasons"] == {
        "claude-a": {
            "slot": {"limit_type": "five_hour", "estimated": False},
            "models": {
                "model-a": {"limit_type": "seven_day_overage_included", "estimated": True},
            },
        },
    }

    registry.state_path.write_text(json.dumps({"cooldowns": {"claude-a": 10.0}}))

    def update(state):
        state.last_used = "claude-a"
        state.model_cooldowns["claude-a"] = {}
        state.cooldown_reasons["claude-a"] = SlotCooldownReasons()

    registry.update(update)
    assert json.loads(registry.state_path.read_text()) == {
        "cooldowns": {"claude-a": 10.0},
        "last_used": "claude-a",
    }


@pytest.mark.parametrize(
    "invalid",
    [
        "model-table",
        "slot-table",
        "model-key",
        "string-epoch",
        "infinite-epoch",
        "overflowing-epoch",
        "limit-type",
        "estimated",
        "unpaired-reasons",
        "nonprintable-limit",
        "nonprintable-model",
    ],
)
def test_model_cooldown_state_skips_invalid_entries(tmp_path, monkeypatch, invalid):
    from ductor_bot.cli.claude_accounts import CooldownReason, SlotCooldownReasons

    registry = SlotRegistry(tmp_path / "slots.json")
    valid_reason = {"limit_type": "seven_day_overage_included", "estimated": False}
    raw = {
        "cooldowns": {"claude-a": 10},
        "model_cooldowns": {"claude-a": {"model-a": 20}},
        "cooldown_reasons": {
            "claude-a": {
                "slot": {"limit_type": None, "estimated": True},
                "models": {"model-a": valid_reason},
            },
        },
    }
    expected_models = {"claude-a": {"model-a": 20.0}}
    expected_reasons = {
        "claude-a": SlotCooldownReasons(
            CooldownReason(None, True),
            {"model-a": CooldownReason("seven_day_overage_included")},
        )
    }

    if invalid == "model-table":
        raw["model_cooldowns"] = []
        expected_models.clear()
        expected_reasons["claude-a"].models.clear()
    elif invalid == "slot-table":
        raw["model_cooldowns"]["claude-b"] = []
    elif invalid == "model-key":
        raw["model_cooldowns"]["claude-a"][1] = 30
    elif invalid in {"string-epoch", "infinite-epoch", "overflowing-epoch"}:
        epochs = {"string-epoch": "30", "infinite-epoch": float("inf"), "overflowing-epoch": 10**400}
        raw["model_cooldowns"]["claude-a"]["model-b"] = epochs[invalid]
    elif invalid == "nonprintable-limit":
        raw["cooldown_reasons"]["claude-a"]["slot"]["limit_type"] = chr(0xD800)
        expected_reasons["claude-a"].slot = None
    elif invalid == "nonprintable-model":
        name = "model-" + chr(0xD800)
        raw["model_cooldowns"]["claude-a"][name] = 30
        raw["cooldown_reasons"]["claude-a"]["models"][name] = valid_reason
    elif invalid in {"limit-type", "estimated"}:
        raw["model_cooldowns"]["claude-a"]["model-b"] = 30
        expected_models["claude-a"]["model-b"] = 30.0
        field = "limit_type" if invalid == "limit-type" else "estimated"
        raw["cooldown_reasons"]["claude-a"]["models"]["model-b"] = {**valid_reason, field: 1}
    else:
        raw["cooldown_reasons"]["claude-b"] = {"slot": valid_reason}
        raw["cooldown_reasons"]["claude-a"]["models"]["model-b"] = valid_reason

    if invalid == "model-key":
        # JSON object keys are strings after decoding.
        monkeypatch.setattr(registry, "_read_state", lambda **_: raw)
    else:
        registry.state_path.write_text(json.dumps(raw))

    expected_cooldowns = {"claude-a": 10.0}
    if invalid in {"nonprintable-limit", "nonprintable-model"}:
        registry.update(lambda state: state.cooldowns.update({"claude-b": 40.0}))
        expected_cooldowns["claude-b"] = 40.0

    snapshot = registry.load()
    assert snapshot.cooldowns == expected_cooldowns
    assert snapshot.model_cooldowns == expected_models
    assert snapshot.cooldown_reasons == expected_reasons
