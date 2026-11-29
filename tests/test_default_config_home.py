"""Default configuration paths are isolated from any installed bot home."""

from pathlib import Path

from ductor_bot.cli.base import CLIConfig
from ductor_bot.cli.service import CLIServiceConfig
from ductor_bot.config import AgentConfig


def test_default_config_homes_share_a_missing_temporary_path():
    home = AgentConfig().ductor_home
    assert home != "/ductor"
    assert AgentConfig.model_validate({}).ductor_home == home
    assert CLIConfig().ductor_home == home
    assert (
        CLIServiceConfig(
            working_dir=".",
            default_model="opus",
            provider="claude",
            max_turns=None,
            max_budget_usd=None,
            permission_mode="bypassPermissions",
        ).ductor_home
        == home
    )
    assert not Path(home).exists()
