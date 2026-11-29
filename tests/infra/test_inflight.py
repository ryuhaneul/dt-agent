"""Tests for inflight turn tracking."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ductor_bot.infra.inflight import InflightTracker, InflightTurn


def _make_turn(
    chat_id: int = 100,
    *,
    provider: str = "claude",
    model: str = "opus",
    session_id: str = "sess-1",
    prompt_preview: str = "hello world",
    started_at: str | None = None,
    is_recovery: bool = False,
    path: str = "normal",
    topic_id: int | None = None,
) -> InflightTurn:
    return InflightTurn(
        chat_id=chat_id,
        topic_id=topic_id,
        provider=provider,
        model=model,
        session_id=session_id,
        prompt_preview=prompt_preview,
        started_at=started_at or datetime.now(UTC).isoformat(),
        is_recovery=is_recovery,
        path=path,
    )


class TestInflightTrackerLifecycle:
    def test_begin_creates_file(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100))
        assert (tmp_path / "inflight.json").exists()

    def test_complete_removes_entry(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100))
        tracker.complete(100)
        result = tracker.load_interrupted(max_age_seconds=9999)
        assert result == []

    def test_begin_complete_roundtrip(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        turn = _make_turn(chat_id=100, prompt_preview="test prompt")
        tracker.begin(turn)
        interrupted = tracker.load_interrupted(max_age_seconds=9999)
        assert len(interrupted) == 1
        assert interrupted[0].chat_id == 100
        assert interrupted[0].prompt_preview == "test prompt"


class TestMultipleChatIds:
    def test_independent_tracking(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100))
        tracker.begin(_make_turn(chat_id=200))
        interrupted = tracker.load_interrupted(max_age_seconds=9999)
        assert len(interrupted) == 2
        chat_ids = {t.chat_id for t in interrupted}
        assert chat_ids == {100, 200}

    def test_complete_one_keeps_other(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100))
        tracker.begin(_make_turn(chat_id=200))
        tracker.complete(100)
        interrupted = tracker.load_interrupted(max_age_seconds=9999)
        assert len(interrupted) == 1
        assert interrupted[0].chat_id == 200


class TestSafetyFilters:
    def test_group_topic_kept_with_safety_filters(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        turn = _make_turn(chat_id=-1001, topic_id=7)
        tracker.begin(turn)
        tracker.begin(_make_turn(chat_id=0, topic_id=7))
        tracker.begin(_make_turn(chat_id=-1001, topic_id=8, is_recovery=True))
        old_time = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        tracker.begin(_make_turn(chat_id=-1001, topic_id=9, started_at=old_time))

        assert tracker.load_interrupted(max_age_seconds=3600) == [turn]

    def test_is_recovery_skipped(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100, is_recovery=True))
        interrupted = tracker.load_interrupted(max_age_seconds=9999)
        assert interrupted == []

    def test_old_entries_skipped(self, tmp_path: Path) -> None:
        old_time = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100, started_at=old_time))
        interrupted = tracker.load_interrupted(max_age_seconds=3600)
        assert interrupted == []

    def test_recent_entry_kept(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100))
        interrupted = tracker.load_interrupted(max_age_seconds=3600)
        assert len(interrupted) == 1


class TestEdgeCases:
    def test_no_file_returns_empty(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        assert tracker.load_interrupted(max_age_seconds=9999) == []

    def test_corrupt_file_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "inflight.json"
        path.write_text("not json {{{")
        tracker = InflightTracker(path)
        assert tracker.load_interrupted(max_age_seconds=9999) == []

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"[]", id="top-level-list"),
            pytest.param(b'{"turns": {"1": null}}', id="null-entry"),
            pytest.param(b'{"turns": {"1": {"chat_id": "x"}}}', id="non-numeric-chat-id"),
            pytest.param(b'{"turns": {"1": {"chat_id": null}}}', id="null-chat-id"),
            pytest.param(b"\xff\xfe{", id="invalid-utf8"),
        ],
    )
    def test_unreadable_turns_return_empty(self, tmp_path: Path, content: bytes) -> None:
        path = tmp_path / "inflight.json"
        path.write_bytes(content)
        tracker = InflightTracker(path)

        assert tracker.active_scopes() == []
        assert tracker.load_interrupted(max_age_seconds=9999) == []

    def test_mixed_turns_keep_only_readable_entries(self, tmp_path: Path) -> None:
        path = tmp_path / "inflight.json"
        tracker = InflightTracker(path)
        turn = _make_turn(chat_id=100)
        tracker.begin(turn)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["turns"]["1"] = None
        path.write_text(json.dumps(data), encoding="utf-8")

        assert tracker.active_scopes() == [(100, None)]
        assert tracker.load_interrupted(max_age_seconds=9999) == [turn]

        tracker.begin(_make_turn(chat_id=200))

        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["turns"].keys() == {"100", "200"}

    def test_clear_removes_file(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100))
        tracker.clear()
        assert not (tmp_path / "inflight.json").exists()

    def test_clear_nonexistent_no_error(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.clear()  # Should not raise

    def test_complete_nonexistent_chat_no_error(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.complete(999)  # Should not raise

    def test_begin_overwrites_same_chat_id(self, tmp_path: Path) -> None:
        tracker = InflightTracker(tmp_path / "inflight.json")
        tracker.begin(_make_turn(chat_id=100, prompt_preview="first"))
        tracker.begin(_make_turn(chat_id=100, prompt_preview="second"))
        interrupted = tracker.load_interrupted(max_age_seconds=9999)
        assert len(interrupted) == 1
        assert interrupted[0].prompt_preview == "second"
