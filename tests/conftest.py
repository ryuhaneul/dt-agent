"""Shared test fixtures."""

from __future__ import annotations

import gc
import os
from collections.abc import Iterator
from contextlib import contextmanager
from inspect import Parameter, signature
from pathlib import Path
from unittest.mock import patch

import pytest

from ductor_bot.cli.base import CLIConfig
from ductor_bot.cli.service import CLIServiceConfig
from ductor_bot.config import AgentConfig, reset_gemini_models


_GC_COLLECTION_INTERVAL = 100
_gc_was_enabled: bool | None = None
_tests_since_collection = 0


# Full collections take longer as the test process ages and can exceed
# tests' roughly one-second time budgets. Collect only between tests.
# Tests that call gc.enable() or gc.disable() must restore the previous state.
@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[object]:
    global _gc_was_enabled, _tests_since_collection
    if _gc_was_enabled is None:
        _gc_was_enabled = gc.isenabled()
        gc.disable()
    result = yield
    _tests_since_collection += 1
    if _tests_since_collection == _GC_COLLECTION_INTERVAL:
        _tests_since_collection = 0
        gc.collect()
    return result


def pytest_unconfigure(config: pytest.Config) -> None:
    global _gc_was_enabled, _tests_since_collection
    if _gc_was_enabled is not None:
        if _gc_was_enabled:
            gc.enable()
        gc.collect()
        _gc_was_enabled = None
        _tests_since_collection = 0


@contextmanager
def _config_home_defaults(
    agent_home: str, cli_home: str | Path, service_home: str
) -> Iterator[None]:
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            for config, home in ((CLIConfig, cli_home), (CLIServiceConfig, service_home)):
                init = config.__init__
                defaults = init.__defaults__
                assert defaults is not None
                # A generated dataclass __init__ stores its positional defaults in order.
                names = [
                    name
                    for name, parameter in signature(init).parameters.items()
                    if parameter.kind is Parameter.POSITIONAL_OR_KEYWORD
                    and parameter.default is not Parameter.empty
                ]
                index = names.index("ductor_home")
                monkeypatch.setattr(
                    init, "__defaults__", (*defaults[:index], home, *defaults[index + 1 :])
                )
            monkeypatch.setattr(AgentConfig.model_fields["ductor_home"], "default", agent_home)
            AgentConfig.model_rebuild(force=True)
            yield
    finally:
        AgentConfig.model_rebuild(force=True)


@pytest.fixture(scope="session", autouse=True)
def _isolated_config_home(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str | Path, str]]:
    original_homes = (
        AgentConfig.model_fields["ductor_home"].default,
        signature(CLIConfig).parameters["ductor_home"].default,
        signature(CLIServiceConfig).parameters["ductor_home"].default,
    )
    home = str(tmp_path_factory.mktemp("config-default") / "home")
    with _config_home_defaults(home, home, home):
        yield original_homes


@pytest.fixture
def _production_config_home(_isolated_config_home: tuple[str, str | Path, str]) -> Iterator[None]:
    """Use the production defaults while checking their serialized form."""
    with _config_home_defaults(*_isolated_config_home):
        yield


@pytest.fixture(autouse=True)
def _isolate_ductor_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep inherited agent routing/configuration out of test scenarios."""
    for key in tuple(os.environ):
        if key.startswith("DUCTOR_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_real_process_signals() -> object:
    """Globally prevent tests from sending real signals to system processes.

    Multiple modules import process_tree helpers that send real OS signals.
    Mock processes carry arbitrary PIDs (e.g. 1, 10) that correspond to real
    system processes — sending signals to them crashes the desktop session.
    """
    with (
        patch(
            "ductor_bot.cli.process_registry.terminate_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.cli.process_registry.force_kill_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.cli.process_registry.interrupt_process",
            return_value=None,
        ),
        patch(
            "ductor_bot.cli.executor.force_kill_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.cli.gemini_provider.force_kill_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.cron.execution.force_kill_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.infra.pidlock.terminate_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.infra.pidlock.force_kill_process_tree",
            return_value=None,
        ),
        patch(
            "ductor_bot.infra.pidlock.list_process_descendants",
            return_value=[],
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _mock_cli_which() -> object:
    """Prevent tests from failing when CLI tools are not installed.

    Provider constructors call ``shutil.which`` to locate their CLI binary.
    In CI (and Docker) these binaries are typically absent, causing
    FileNotFoundError. Mock all provider ``which`` calls to return a
    plausible path so tests can exercise the logic without real CLIs.
    """
    with (
        patch("ductor_bot.cli.claude_provider.which", return_value="/usr/bin/claude"),
        patch("ductor_bot.cli.codex_provider.which", return_value="/usr/bin/codex"),
        patch("ductor_bot.cli.codex_discovery.which", return_value="/usr/bin/codex"),
        patch("ductor_bot.cli.gemini_utils.which", return_value="/usr/bin/gemini"),
    ):
        yield


@pytest.fixture(autouse=True)
def _mock_cli_auth() -> object:
    """Return all CLIs as authenticated so RulesSelector doesn't delete files.

    Without this, ``deploy_rules()`` removes CLAUDE.md/AGENTS.md/GEMINI.md
    when the corresponding CLI is not authenticated — breaking workspace
    init tests that expect these files to exist after ``init_workspace()``.
    """
    from ductor_bot.cli.auth import AuthResult, AuthStatus

    fake_auth = {
        "claude": AuthResult(provider="claude", status=AuthStatus.AUTHENTICATED),
        "codex": AuthResult(provider="codex", status=AuthStatus.AUTHENTICATED),
        "gemini": AuthResult(provider="gemini", status=AuthStatus.AUTHENTICATED),
    }
    with (
        patch("ductor_bot.orchestrator.commands.check_all_auth", return_value=fake_auth),
        patch(
            "ductor_bot.orchestrator.selectors.model_selector.check_all_auth",
            return_value=fake_auth,
        ),
        patch("ductor_bot.cli.auth.check_all_auth", return_value=fake_auth),
        patch(
            "ductor_bot.cli.auth.check_provider_auth",
            side_effect=lambda provider: AuthResult(provider, AuthStatus.AUTHENTICATED),
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_claude_help_probe() -> Iterator[None]:
    """Never run `claude --help` from tests: report the CLI as lacking the snapshot flag.

    Tests that cover the flag set `claude_features._supported` themselves.
    """
    from ductor_bot.cli import claude_features

    claude_features._supported = False
    yield
    claude_features._supported = None


@pytest.fixture(autouse=True)
def _reset_runtime_model_registries() -> Iterator[None]:
    """Isolate dynamically-discovered model registries between tests.

    Booting the orchestrator runs real provider discovery (e.g. ``gemini
    models``) which populates module-level runtime sets. Reset them around
    every test so discovery in one test cannot leak into another.
    """
    reset_gemini_models()
    yield
    reset_gemini_models()
