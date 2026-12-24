"""Model/effort bridge API and topic-scoped search."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ductor_bot.chat_log.history import Entry
from ductor_bot.cli.codex_cache import CodexModelCache
from ductor_bot.cli.codex_discovery import CodexModelInfo
from ductor_bot.cli.types import AgentResponse
from ductor_bot.config import CLAUDE_MODELS_ORDERED, CLAUDE_SUPPORTED_EFFORTS
from ductor_bot.orchestrator.core import Orchestrator
from ductor_bot.session import SessionKey
from tests.webchat.test_bridge_api import (
    conversation as conversation,  # noqa: PLC0414 -- register shared pytest fixture
)
from tests.webchat.test_bridge_api import headers

TOPIC = "/webchat/v1/topics/-123.7/model"
GENERAL = "/webchat/v1/topics/-123/model"
DEFAULT = "/webchat/v1/model"
GENERAL_KEY = SessionKey.telegram(-123)


@pytest.fixture
async def api(conversation):
    h = conversation
    h.bot.config.ductor_home = str(h.paths.ductor_home)
    h.paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    h.paths.config_path.write_text("{}")
    orch = Orchestrator(h.bot.config, h.paths, lock_pool=h.pool)
    cache = CodexModelCache(
        last_updated=datetime.now(UTC).isoformat(),
        models=[
            CodexModelInfo(
                id="gpt-example",
                display_name="GPT Example",
                description="Example",
                supported_efforts=("low", "medium"),
                default_effort="medium",
                is_default=True,
            )
        ],
    )
    orch._observers.codex_cache_obs = MagicMock(get_cache=MagicMock(return_value=cache))
    orch._cli_service.execute = AsyncMock(return_value=AgentResponse(result="answer"))
    h.bot._orch = orch
    h.bot._sequential = SimpleNamespace(get_lock=h.pool.get)
    h.bot.bot_instance = MagicMock()
    # The general chat is a known conversation that has no session yet.
    await h.runtime.history.append("-123", Entry(role="user", source="web", text="hello"))
    return h


async def _get(api, path):
    response = await api.client.get(path, headers=headers())
    assert response.status == 200
    return await response.json()


async def _put(api, path, model, effort):
    return await api.client.put(path, json={"model": model, "effort": effort}, headers=headers())


def _choice(state):
    return state["model"], state["provider"], state["effort"]


def _drain(queue):
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


async def _session(api, key):
    return await api.bot._orch._sessions.get_active(key)


async def _request_of_next_message(api, key):
    orch = api.bot._orch
    orch._cli_service.execute.reset_mock()
    await orch.handle_message(key, "next message")
    request = orch._cli_service.execute.call_args.args[0]
    return request.model_override, request.effort_override


async def test_get_reports_state_and_logged_in_providers(api):
    before = api.paths.sessions_path.read_text()
    state = await _get(api, TOPIC)
    assert _choice(state) == ("opus", "claude", "medium")
    assert [p["provider"] for p in state["options"]] == ["claude", "codex", "gemini"]
    claude, codex, gemini = (p["models"] for p in state["options"])
    assert claude == [
        {"id": m, "label": m, "efforts": list(CLAUDE_SUPPORTED_EFFORTS)}
        for m in CLAUDE_MODELS_ORDERED
    ]
    assert codex == [{"id": "gpt-example", "label": "GPT Example", "efforts": ["low", "medium"]}]
    assert gemini[0] == {"id": "auto", "label": "auto", "efforts": []}
    assert all(model["efforts"] == [] for model in gemini)
    assert await _get(api, GENERAL) == await _get(api, DEFAULT) == state
    assert api.paths.sessions_path.read_text() == before


async def test_session_values_win_and_effortless_provider_is_null(api):
    sessions = api.bot._orch._sessions
    await sessions.resolve_session_target(
        api.key, provider="codex", model="gpt-example", reasoning_effort="low"
    )
    assert _choice(await _get(api, TOPIC)) == ("gpt-example", "codex", "low")
    await sessions.resolve_session_target(api.key, provider="gemini", model="pro")
    assert _choice(await _get(api, TOPIC)) == ("pro", "gemini", None)
    assert _choice(await _get(api, DEFAULT)) == ("opus", "claude", "medium")


@pytest.mark.parametrize("path", [TOPIC, GENERAL])
async def test_topic_put_changes_only_that_conversation(api, path):
    key = api.key if path == TOPIC else GENERAL_KEY
    events = api.runtime.events.subscribe()
    response = await _put(api, path, "gpt-example", "low")
    assert response.status == 200
    state = await response.json()
    assert _choice(state) == ("gpt-example", "codex", "low")
    assert state == await _get(api, path)
    assert {"type": "topics"} in _drain(events)
    assert _choice(await _get(api, DEFAULT)) == ("opus", "claude", "medium")
    assert api.paths.config_path.read_text() == "{}"
    other = GENERAL if path == TOPIC else TOPIC
    assert _choice(await _get(api, other)) == ("opus", "claude", "medium")
    assert await _request_of_next_message(api, key) == ("gpt-example", "low")


async def test_topic_put_replaces_an_expired_session(api):
    sessions = api.bot._orch._sessions
    data = json.loads(api.paths.sessions_path.read_text())
    data[api.key.storage_key]["last_active"] = "2000-01-01T00:00:00+00:00"
    api.paths.sessions_path.write_text(json.dumps(data))
    assert (await _session(api, api.key)).last_active.startswith("2000")
    assert not sessions._time_fresh(await _session(api, api.key))
    assert (await _put(api, TOPIC, "sonnet", "high")).status == 200
    assert await _request_of_next_message(api, api.key) == ("sonnet", "high")


async def test_default_put_keeps_sessions_and_applies_to_new_conversations(api):
    await api.bot._orch._sessions.resolve_session(api.key)
    before = api.paths.sessions_path.read_text()
    events = api.runtime.events.subscribe()
    # A running turn does not block a default change.
    async with api.pool.get(api.key.lock_key):
        response = await _put(api, DEFAULT, "gpt-example", "low")
    assert response.status == 200
    assert _choice(await response.json()) == ("gpt-example", "codex", "low")
    assert {"type": "topics"} in _drain(events)
    assert json.loads(api.paths.config_path.read_text()) == {
        "model": "gpt-example",
        "provider": "codex",
        "reasoning_effort": "low",
    }
    assert api.paths.sessions_path.read_text() == before
    assert _choice(await _get(api, TOPIC)) == ("opus", "claude", "medium")
    assert _choice(await _get(api, GENERAL)) == ("gpt-example", "codex", "low")
    assert await _request_of_next_message(api, GENERAL_KEY) == ("gpt-example", "low")


async def test_default_put_effortless_model_keeps_configured_effort(api):
    response = await _put(api, DEFAULT, "pro", None)
    assert response.status == 200
    assert _choice(await response.json()) == ("pro", "gemini", None)
    assert json.loads(api.paths.config_path.read_text()) == {"model": "pro", "provider": "gemini"}
    assert api.bot._orch._config.reasoning_effort == "medium"


@pytest.mark.parametrize("path", [TOPIC, GENERAL])
@pytest.mark.parametrize("busy", ["lock", "turn"])
async def test_topic_put_during_answer_is_rejected(api, monkeypatch, path, busy):
    key = api.key if path == TOPIC else GENERAL_KEY
    if key == GENERAL_KEY:
        await api.bot._orch._sessions.resolve_session(key)
    before = api.paths.sessions_path.read_text()
    events = api.runtime.events.subscribe()
    lock = api.pool.get(key.lock_key)
    if busy == "lock":
        await lock.acquire()
    else:
        monkeypatch.setattr("ductor_bot.webchat.turns.WebTurns.busy", lambda _self, _tid: True)
    try:
        response = await asyncio.wait_for(_put(api, path, "sonnet", "high"), 2)
    finally:
        if busy == "lock":
            lock.release()
    assert response.status == 409
    assert await response.json() == {"error": "web_turn_running"}
    assert api.paths.sessions_path.read_text() == before
    assert _drain(events) == []


async def test_default_save_failure_leaves_memory_unchanged(api):
    api.paths.config_path.write_text("not json")
    events = api.runtime.events.subscribe()
    response = await _put(api, DEFAULT, "gpt-example", "low")
    assert response.status == 503
    state = await response.json()
    assert state["error"] == "generic"
    assert _choice(state) == ("opus", "claude", "medium")
    orch = api.bot._orch
    assert (orch._config.model, orch._config.provider, orch._config.reasoning_effort) == (
        "opus",
        "claude",
        "medium",
    )
    assert orch._cli_service._config.default_model == "opus"
    assert _drain(events) == []


async def test_topic_save_failure_reports_generic(api, monkeypatch):
    monkeypatch.setattr(
        api.bot._orch._sessions,
        "resolve_session_target",
        AsyncMock(side_effect=OSError("disk")),
    )
    response = await _put(api, TOPIC, "sonnet", "high")
    assert response.status == 503
    state = await response.json()
    assert state["error"] == "generic"
    assert _choice(state) == ("opus", "claude", "medium")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"model": "sonnet"},
        {"effort": "high"},
        {"model": "sonnet", "effort": "high", "extra": 1},
        {"model": "unknown-model", "effort": "high"},
        {"model": 1, "effort": "high"},
        {"model": "sonnet", "effort": None},
        {"model": "gpt-example", "effort": "max"},
        {"model": "pro", "effort": "high"},
    ],
)
@pytest.mark.parametrize("path", [TOPIC, DEFAULT])
async def test_put_rejects_bodies_outside_the_options(api, path, body):
    before = api.paths.sessions_path.read_text()
    response = await api.client.put(path, json=body, headers=headers())
    assert response.status == 400
    assert await response.json() == {"error": "bad_request"}
    assert api.paths.sessions_path.read_text() == before
    assert api.paths.config_path.read_text() == "{}"


@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize(
    ("tid", "status", "error"),
    [("unknown", 409, "read_only"), ("-123.999", 404, "unknown_topic")],
)
async def test_model_of_unusable_topic(api, method, tid, status, error):
    response = await getattr(api.client, method)(
        f"/webchat/v1/topics/{tid}/model",
        headers=headers(),
        json={"model": "sonnet", "effort": "high"} if method == "put" else None,
    )
    assert response.status == status
    assert await response.json() == {"error": error}


async def test_topic_list_carries_model_and_effort(api):
    await api.runtime.history.append(
        "unknown", Entry(role="user", source="import", text="old", seq=-1, imported=True)
    )
    await api.bot._orch._sessions.resolve_session_target(
        api.key, provider="gemini", model="pro", reasoning_effort="high"
    )
    topics = (await _get(api, "/webchat/v1/topics"))["topics"]
    assert {item["tid"]: (item["model"], item["effort"]) for item in topics} == {
        "-123.7": ("pro", None),
        "-123": ("opus", "medium"),
        "unknown": (None, None),
    }


@pytest.mark.parametrize("command", ["/model sonnet", "/effort"])
async def test_web_model_commands_refresh_the_topic_list(api, command):
    events = api.runtime.events.subscribe()
    response = await api.client.post(
        "/webchat/v1/topics/-123.7/messages",
        json={"text": command, "client_id": "c1"},
        headers=headers(),
    )
    assert response.status == 200
    assert {"type": "topics"} in _drain(events)


async def test_web_model_button_refreshes_the_topic_list(api):
    response = await api.client.post(
        "/webchat/v1/topics/-123.7/messages",
        json={"text": "/effort", "client_id": "c1"},
        headers=headers(),
    )
    assert response.status == 200
    entry = (await api.runtime.history.read("-123.7"))[-1]
    events = api.runtime.events.subscribe()
    response = await api.client.post(
        "/webchat/v1/topics/-123.7/callbacks",
        json={"entry_id": entry.id, "data": "ms:e:high", "revision": 0},
        headers=headers(),
    )
    assert response.status == 200
    assert {"type": "topics"} in _drain(events)
    assert _choice(await _get(api, TOPIC))[2] == "high"


async def test_search_within_one_topic(api):
    for tid in ("-123.7", "-123", "unknown"):
        await api.runtime.history.append(
            tid, Entry(role="user", source="web", text=f"Needle in {tid}")
        )

    async def found(query):
        hits = (await _get(api, f"/webchat/v1/search?{query}"))["hits"]
        return sorted(hit["tid"] for hit in hits)

    assert await found("q=needle") == ["-123", "-123.7", "unknown"]
    assert await found("q=needle&tid=-123.7") == ["-123.7"]
    assert await found("q=needle&tid=unknown") == ["unknown"]
    assert await found("q=needle&tid=-123.999") == []
    for tid in ("", "abc", "-123.7.1", "../x"):
        response = await api.client.get(
            "/webchat/v1/search", params={"q": "needle", "tid": tid}, headers=headers()
        )
        assert response.status == 400
        assert await response.json() == {"error": "bad_request"}
