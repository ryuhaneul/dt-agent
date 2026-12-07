"""Task reasoning effort validation uses the agent's live Codex model cache."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ductor_bot.cli.codex_cache import CodexModelCache
from ductor_bot.cli.codex_discovery import CodexModelInfo
from ductor_bot.cli.types import AgentResponse
from ductor_bot.config import AgentConfig
from ductor_bot.multiagent.stack import AgentStack
from ductor_bot.multiagent.supervisor import AgentSupervisor
from ductor_bot.orchestrator.core import Orchestrator
from ductor_bot.tasks.hub import TaskHub
from ductor_bot.tasks.models import TaskSubmit
from ductor_bot.tasks.registry import TaskRegistry


async def test_supervisor_wiring_checks_codex_levels_from_the_agent_cache(workspace, monkeypatch):
    paths, _ = workspace
    config = AgentConfig()
    orch = Orchestrator(config, paths, agent_name="main")
    cache = CodexModelCache(
        last_updated="2026-02-10T12:00:00",
        models=[
            CodexModelInfo(
                id="gpt-4o",
                display_name="GPT-4o",
                description="GPT-4o model",
                supported_efforts=("low", "medium", "high"),
                default_effort="medium",
                is_default=True,
            )
        ],
    )
    orch._observers.codex_cache_obs = SimpleNamespace(get_cache=lambda: cache)
    assert orch.codex_cache is cache
    execute = AsyncMock(return_value=AgentResponse(result="ok", session_id="synthetic"))
    monkeypatch.setattr(orch.cli_service, "execute", execute)
    registry = TaskRegistry(paths.tasks_registry_path, paths.tasks_dir)
    supervisor = AgentSupervisor(AgentConfig())
    hub = TaskHub(registry, paths, config=config.tasks)
    supervisor._task_hub = hub
    bot = SimpleNamespace(
        orchestrator=orch, on_task_result=AsyncMock(), on_task_question=AsyncMock()
    )
    supervisor._wire_task_hub(AgentStack("main", config, paths, bot))
    try:
        with pytest.raises(
            ValueError,
            match=r"Invalid reasoning effort 'xhigh' for Codex model gpt-4o\. Supported: low, medium, high",
        ):
            hub.submit(
                TaskSubmit(
                    42,
                    "Synthetic work",
                    1,
                    None,
                    "main",
                    provider_override="codex",
                    model_override="gpt-4o",
                    thinking_override="xhigh",
                )
            )
        assert registry.list_all() == []
        task_id = hub.submit(
            TaskSubmit(
                42,
                "Synthetic work",
                1,
                None,
                "main",
                provider_override="codex",
                model_override="gpt-4o",
                thinking_override="high",
            )
        )
        await hub._in_flight[task_id].asyncio_task
        assert execute.await_args.args[0].effort_override == "high"
        orch._observers.codex_cache_obs = None
        assert orch.codex_cache is None
        task_id = hub.submit(
            TaskSubmit(
                42,
                "Synthetic work",
                1,
                None,
                "main",
                provider_override="codex",
                model_override="gpt-4o",
                thinking_override="xhigh",
            )
        )
        await hub._in_flight[task_id].asyncio_task
    finally:
        await hub.shutdown()
