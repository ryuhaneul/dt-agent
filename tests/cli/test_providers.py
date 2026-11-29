"""Tests for CLI provider command building and response parsing."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import TYPE_CHECKING

import pytest

from ductor_bot.cli.base import CLIConfig
from ductor_bot.cli.claude_provider import ClaudeCodeCLI, _unlink_prompt_files
from ductor_bot.cli.codex_provider import CodexCLI
from ductor_bot.cli.grok_provider import GrokCLI
from ductor_bot.cli.stream_events import StreamEvent

if TYPE_CHECKING:
    from pathlib import Path

# -- ClaudeCodeCLI command building --


def test_claude_build_command_basic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus", permission_mode="bypassPermissions")
    cli = ClaudeCodeCLI(cfg)
    cmd = cli._build_command()
    assert cmd[0] == "/usr/bin/claude"
    assert "-p" in cmd
    assert "--output-format" in cmd
    assert "json" in cmd
    assert "--permission-mode" in cmd
    assert "bypassPermissions" in cmd
    assert "--model" in cmd
    assert "opus" in cmd
    # The user prompt travels over stdin, never in argv.
    assert "--" not in cmd


def test_claude_build_command_with_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus")
    cli = ClaudeCodeCLI(cfg)
    cmd = cli._build_command(resume_session="session-123")
    assert "--resume" in cmd
    assert "session-123" in cmd


def test_claude_build_command_with_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus")
    cli = ClaudeCodeCLI(cfg)
    cmd = cli._build_command(continue_session=True)
    assert "--continue" in cmd


def test_claude_build_command_with_system_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus", system_prompt="Be helpful")
    cli = ClaudeCodeCLI(cfg)
    files = cli._write_prompt_files()
    try:
        cmd = cli._build_command(prompt_files=files)
        assert "--system-prompt" not in cmd
        idx = cmd.index("--system-prompt-file")
        assert cmd[idx + 1] == files.system
        assert "Be helpful" not in cmd
    finally:
        _unlink_prompt_files(files)


def test_claude_build_command_with_append_system_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus", append_system_prompt="Extra rules")
    cli = ClaudeCodeCLI(cfg)
    files = cli._write_prompt_files()
    try:
        cmd = cli._build_command(prompt_files=files)
        assert "--append-system-prompt" not in cmd
        assert cmd[cmd.index("--append-system-prompt-file") + 1] == files.append
        assert "Extra rules" not in cmd
    finally:
        _unlink_prompt_files(files)


def test_claude_build_command_with_max_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus", max_turns=5)
    cli = ClaudeCodeCLI(cfg)
    cmd = cli._build_command()
    assert "--max-turns" in cmd
    idx = cmd.index("--max-turns")
    assert cmd[idx + 1] == "5"


def test_claude_build_command_with_allowed_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus", allowed_tools=["Read", "Write"])
    cli = ClaudeCodeCLI(cfg)
    cmd = cli._build_command()
    assert "--allowedTools" in cmd
    idx = cmd.index("--allowedTools")
    assert cmd[idx + 1] == "Read"
    assert cmd[idx + 2] == "Write"


def test_claude_streaming_command_uses_stream_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.claude_provider.which", lambda _: "/usr/bin/claude")
    cfg = CLIConfig(provider="claude", model="opus")
    cli = ClaudeCodeCLI(cfg)
    cmd = cli._build_command_streaming()
    assert "stream-json" in cmd
    assert "json" not in cmd
    assert "--verbose" in cmd


# -- CodexCLI command building --


def test_codex_build_command_basic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", model="gpt-5.2-codex", permission_mode="bypassPermissions")
    cli = CodexCLI(cfg)
    cmd = cli._build_command("hello")
    assert cmd[0] == "/usr/bin/codex"
    assert "exec" in cmd
    assert "--json" in cmd
    assert "--model" in cmd
    assert "gpt-5.2-codex" in cmd
    assert "--dangerously-bypass-approvals-and-sandbox" in cmd


def test_codex_compose_prompt_injects_system_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(
        provider="codex",
        system_prompt="System",
        append_system_prompt="Append",
    )
    cli = CodexCLI(cfg)
    composed = cli._compose_prompt("User message")
    assert "System" in composed
    assert "User message" in composed
    assert "Append" in composed
    # System context comes first
    assert composed.index("System") < composed.index("User message")


def test_codex_sandbox_flags_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", permission_mode="bypassPermissions")
    cli = CodexCLI(cfg)
    flags = cli._sandbox_flags()
    assert "--dangerously-bypass-approvals-and-sandbox" in flags


def test_codex_sandbox_flags_full_access(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", permission_mode="other", sandbox_mode="full-access")
    cli = CodexCLI(cfg)
    flags = cli._sandbox_flags()
    assert flags == ["--sandbox", "danger-full-access"]


def test_codex_sandbox_flags_workspace_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", permission_mode="other", sandbox_mode="workspace-write")
    cli = CodexCLI(cfg)
    flags = cli._sandbox_flags()
    assert "--full-auto" in flags


def test_codex_build_command_with_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", model="gpt-5.2-codex")
    cli = CodexCLI(cfg)
    cmd = cli._build_command("hello", resume_session="thread-abc")
    assert "resume" in cmd
    assert "thread-abc" in cmd


def test_codex_build_command_with_reasoning_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", model="gpt-5.2-codex", reasoning_effort="high")
    cli = CodexCLI(cfg)
    cmd = cli._build_command("hello")
    assert "-c" in cmd


def test_codex_build_command_with_images(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ductor_bot.cli.codex_provider.which", lambda _: "/usr/bin/codex")
    cfg = CLIConfig(provider="codex", model="gpt-5.2-codex", images=["img.png"])
    cli = CodexCLI(cfg)
    cmd = cli._build_command("hello")
    assert "--image" in cmd
    assert "img.png" in cmd


@pytest.mark.parametrize(
    ("provider", "cli_cls"),
    [("claude", ClaudeCodeCLI), ("codex", CodexCLI), ("grok", GrokCLI)],
)
async def test_provider_closes_subprocess_stream_before_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str, cli_cls: type
) -> None:
    if provider == "grok":
        monkeypatch.setattr("ductor_bot.cli.grok_provider.which", lambda _: "/usr/bin/grok")
    config = CLIConfig(
        provider=provider, model="test", working_dir=str(tmp_path), ductor_home=tmp_path
    )
    cli = cli_cls(config)
    order: list[str] = []

    async def subprocess_events() -> AsyncGenerator[StreamEvent, None]:
        try:
            yield StreamEvent(type="test")
        finally:
            order.append("subprocess close")

    def provider_cleanup() -> None:
        order.append("provider cleanup")

    async def save_usage(*_args: object) -> None:
        provider_cleanup()

    async with aclosing(subprocess_events()) as child_stream:
        monkeypatch.setattr(
            f"ductor_bot.cli.{provider}_provider.run_streaming_subprocess",
            lambda **_kwargs: child_stream,
        )
        if provider == "claude":
            monkeypatch.setattr(cli, "_save_usage_events", save_usage)
        elif provider == "grok":
            remove_prompt_files = cli._cleanup_prompt_files

            def grok_cleanup() -> None:
                provider_cleanup()
                remove_prompt_files()

            monkeypatch.setattr(cli, "_cleanup_prompt_files", grok_cleanup)

        async with aclosing(cli.send_streaming("test")) as stream:
            assert (await anext(stream)).type == "test"

        expected = ["subprocess close"]
        if provider != "codex":
            expected.append("provider cleanup")
        assert order == expected
