"""Shared fixtures for CLI tests."""

from typing import Any

import pytest

from ductor_bot.cli import claude_provider


@pytest.fixture(autouse=True)
def _no_account_switch_probe(monkeypatch: pytest.MonkeyPatch) -> Any:
    real = getattr(claude_provider, "_account_switch_flag_supported", None)
    monkeypatch.setattr(
        claude_provider, "_account_switch_flag_supported", lambda _: False, raising=False
    )
    return real
