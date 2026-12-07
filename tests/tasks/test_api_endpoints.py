"""Tests for task HTTP endpoints on InternalAgentAPI."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from ductor_bot.multiagent.internal_api import InternalAgentAPI

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient


def _make_task_hub(
    *,
    submit_returns: str = "abc123",
    list_returns: list[object] | None = None,
    question_answer: str = "Yes, use HTML",
    cancel_returns: bool = True,
) -> MagicMock:
    hub = MagicMock()
    hub.submit = MagicMock(return_value=submit_returns)
    hub.ask_parent = AsyncMock(return_value=question_answer)
    hub.cancel = AsyncMock(return_value=cancel_returns)

    reg = MagicMock()
    reg.list_all.return_value = list_returns or []
    hub.registry = reg
    return hub


@pytest.fixture
async def api_client(aiohttp_client: object) -> TestClient:
    """Create test client with task-only API (no bus)."""
    api = InternalAgentAPI(bus=None, port=0)
    hub = _make_task_hub()
    api.set_task_hub(hub)
    api._app["_test_hub"] = hub  # Stash for test access
    return await aiohttp_client(api._app)  # type: ignore[return-value]


class TestTaskCreate:
    async def test_creates_task(self, api_client: TestClient) -> None:
        resp = await api_client.post(
            "/tasks/create",
            json={"from": "main", "prompt": "build website", "name": "Website"},
        )
        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is True
        assert data["task_id"] == "abc123"

    async def test_missing_prompt(self, api_client: TestClient) -> None:
        resp = await api_client.post("/tasks/create", json={"from": "main"})
        assert resp.status == 400
        data = await resp.json()
        assert data["success"] is False

    async def test_invalid_json(self, api_client: TestClient) -> None:
        resp = await api_client.post("/tasks/create", data=b"not json")
        assert resp.status == 400


class TestTaskAskParent:
    async def test_returns_answer(self, api_client: TestClient) -> None:
        resp = await api_client.post(
            "/tasks/ask_parent",
            json={"task_id": "abc", "question": "Which framework?"},
        )
        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is True
        assert data["answer"] == "Yes, use HTML"

    async def test_missing_fields(self, api_client: TestClient) -> None:
        resp = await api_client.post("/tasks/ask_parent", json={"task_id": "abc"})
        assert resp.status == 400


class TestTaskList:
    async def test_returns_empty(self, api_client: TestClient) -> None:
        resp = await api_client.get("/tasks/list")
        assert resp.status == 200
        data = await resp.json()
        assert data["tasks"] == []


class TestTaskCancel:
    async def test_cancels_task(self, api_client: TestClient) -> None:
        resp = await api_client.post("/tasks/cancel", json={"task_id": "abc"})
        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is True

    async def test_missing_task_id(self, api_client: TestClient) -> None:
        resp = await api_client.post("/tasks/cancel", json={})
        assert resp.status == 400


class TestTaskDelete:
    async def test_deletes_finished_task(self, api_client: TestClient) -> None:
        hub = api_client.app["_test_hub"]
        entry = MagicMock()
        entry.parent_agent = "main"
        entry.status = "done"
        hub.registry.get.return_value = entry
        hub.registry.delete.return_value = True

        resp = await api_client.post(
            "/tasks/delete",
            json={"task_id": "abc", "from": "main"},
        )
        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is True

    async def test_rejects_running_task(self, api_client: TestClient) -> None:
        hub = api_client.app["_test_hub"]
        entry = MagicMock()
        entry.parent_agent = "main"
        entry.status = "running"
        hub.registry.get.return_value = entry
        hub.registry.delete.return_value = False

        resp = await api_client.post(
            "/tasks/delete",
            json={"task_id": "abc", "from": "main"},
        )
        assert resp.status == 409

    async def test_not_found(self, api_client: TestClient) -> None:
        hub = api_client.app["_test_hub"]
        hub.registry.get.return_value = None

        resp = await api_client.post("/tasks/delete", json={"task_id": "nope"})
        assert resp.status == 404

    async def test_unauthorized(self, api_client: TestClient) -> None:
        hub = api_client.app["_test_hub"]
        entry = MagicMock()
        entry.parent_agent = "main"
        hub.registry.get.return_value = entry

        resp = await api_client.post(
            "/tasks/delete",
            json={"task_id": "abc", "from": "other_agent"},
        )
        assert resp.status == 403

    async def test_missing_task_id(self, api_client: TestClient) -> None:
        resp = await api_client.post("/tasks/delete", json={})
        assert resp.status == 400


class TestTaskOnlyMode:
    async def test_no_interagent_routes_without_bus(self, api_client: TestClient) -> None:
        """When bus is None, interagent routes should not exist."""
        resp = await api_client.post(
            "/interagent/send",
            json={"from": "a", "to": "b", "message": "hi"},
        )
        assert resp.status == 404

    async def test_task_routes_work_without_bus(self, api_client: TestClient) -> None:
        resp = await api_client.get("/tasks/list")
        assert resp.status == 200


async def test_create_autocompact_is_validated_before_submit(api_client):
    hub = api_client.app["_test_hub"]
    for value in [True, "100000", 99999, 1000001]:
        response = await api_client.post("/tasks/create", json={"from": "main", "prompt": "hello", "autocompact": value})
        assert response.status == 400
    hub.submit.assert_not_called()
    response = await api_client.post("/tasks/create", json={"from": "main", "prompt": "hello", "autocompact": 300000})
    assert response.status == 200
    assert hub.submit.call_args.args[0].autocompact == 300000


async def test_resume_autocompact_is_forwarded_only_when_present(api_client):
    hub = api_client.app["_test_hub"]
    hub.registry.get.return_value = None
    hub.resume.return_value = "task-id"
    for body, expected in [({}, None), ({"autocompact": "off"}, "off")]:
        response = await api_client.post("/tasks/resume", json={"from": "main", "prompt": "hello", "task_id": "task-id", **body})
        assert response.status == 200
        kwargs = hub.resume.call_args.kwargs
        if expected is None:
            assert "autocompact" not in kwargs
        else:
            assert kwargs["autocompact"] == expected
    hub.resume.reset_mock()
    response = await api_client.post("/tasks/resume", json={"from": "main", "prompt": "hello", "task_id": "task-id", "autocompact": None})
    assert not (await response.json())["success"]
    hub.resume.assert_not_called()


@pytest.mark.parametrize("body", [{}, {"autocompact": None}])
async def test_create_task_defaults_to_global_inheritance(api_client, body):
    hub = api_client.app["_test_hub"]
    response = await api_client.post("/tasks/create", json={"from": "main", "prompt": "hello", **body})
    assert response.status == 200
    assert hub.submit.call_args.args[0].autocompact is None


async def test_create_rejects_non_string_thinking(api_client):
    hub = api_client.app["_test_hub"]
    for value in [5, True, ["high"], {"level": "high"}, 0, False, []]:
        response = await api_client.post(
            "/tasks/create", json={"from": "main", "prompt": "hello", "thinking": value}
        )
        assert response.status == 400
        assert (await response.json())["error"] == "Invalid thinking"
    hub.submit.assert_not_called()


async def test_create_normalises_thinking(api_client):
    hub = api_client.app["_test_hub"]
    response = await api_client.post(
        "/tasks/create", json={"from": "main", "prompt": "hello", "thinking": "  High "}
    )
    assert response.status == 200
    assert hub.submit.call_args.args[0].thinking_override == "high"
    for body in [{"thinking": None}, {"thinking": ""}, {}]:
        response = await api_client.post(
            "/tasks/create", json={"from": "main", "prompt": "hello", **body}
        )
        assert response.status == 200
        assert hub.submit.call_args.args[0].thinking_override == ""
