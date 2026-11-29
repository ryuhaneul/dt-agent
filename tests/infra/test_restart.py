"""Tests for restart sentinel and marker management."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest


class TestRestartSentinel:
    """Test sentinel file write/consume for post-restart notifications."""

    def test_write_creates_file(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import write_restart_sentinel

        sentinel = tmp_path / "restart-sentinel.json"
        write_restart_sentinel(chat_id=42, message="Done.", sentinel_path=sentinel)
        assert sentinel.exists()
        data = json.loads(sentinel.read_text(encoding="utf-8"))
        assert data["chat_id"] == 42
        assert data["message"] == "Done."
        assert "timestamp" in data

    @pytest.mark.parametrize("write_fails", [False, True], ids=["success", "failure"])
    def test_write_does_not_call_restart_hook(self, tmp_path: Path, write_fails: bool) -> None:
        from ductor_bot.infra.restart import (
            register_restart_hook,
            unregister_restart_hook,
            write_restart_sentinel,
        )

        sentinel = tmp_path / "restart-sentinel.json"
        hook = Mock()
        register_restart_hook(tmp_path, hook)
        try:
            if write_fails:
                sentinel.mkdir()
                with pytest.raises(IsADirectoryError):
                    write_restart_sentinel(chat_id=42, sentinel_path=sentinel)
            else:
                write_restart_sentinel(chat_id=42, sentinel_path=sentinel)
                assert sentinel.is_file()
            hook.assert_not_called()
        finally:
            unregister_restart_hook(tmp_path)

    def test_consume_returns_data_and_deletes(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import (
            consume_restart_sentinel,
            write_restart_sentinel,
        )

        sentinel = tmp_path / "restart-sentinel.json"
        write_restart_sentinel(chat_id=7, sentinel_path=sentinel)
        data = consume_restart_sentinel(sentinel_path=sentinel)
        assert data is not None
        assert data["chat_id"] == 7
        assert not sentinel.exists()

    def test_consume_missing_returns_none(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import consume_restart_sentinel

        sentinel = tmp_path / "restart-sentinel.json"
        assert consume_restart_sentinel(sentinel_path=sentinel) is None

    def test_consume_corrupt_returns_none(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import consume_restart_sentinel

        sentinel = tmp_path / "restart-sentinel.json"
        sentinel.write_text("{invalid json", encoding="utf-8")
        assert consume_restart_sentinel(sentinel_path=sentinel) is None
        assert not sentinel.exists()  # Cleaned up

    def test_write_creates_parent_dirs(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import write_restart_sentinel

        sentinel = tmp_path / "deep" / "restart-sentinel.json"
        write_restart_sentinel(chat_id=1, sentinel_path=sentinel)
        assert sentinel.exists()


class TestRestartMarker:
    """Test marker file for signaling restart to running bot."""

    def test_write_creates_marker(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import write_restart_marker

        marker = tmp_path / "restart-requested"
        write_restart_marker(marker_path=marker)
        assert marker.exists()

    @pytest.mark.parametrize("write_fails", [False, True], ids=["success", "failure"])
    def test_write_calls_hook_only_after_marker_exists(
        self, tmp_path: Path, write_fails: bool
    ) -> None:
        from ductor_bot.infra.restart import (
            register_restart_hook,
            unregister_restart_hook,
            write_restart_marker,
        )

        marker = tmp_path / "restart-requested"
        marker_exists_at_hook = []
        register_restart_hook(tmp_path, lambda: marker_exists_at_hook.append(marker.is_file()))
        try:
            if write_fails:
                marker.mkdir()
                with pytest.raises(IsADirectoryError):
                    write_restart_marker(marker_path=marker)
                assert marker_exists_at_hook == []
            else:
                write_restart_marker(marker_path=marker)
                assert marker_exists_at_hook == [True]
        finally:
            unregister_restart_hook(tmp_path)

    def test_consume_returns_true_and_deletes(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import (
            consume_restart_marker,
            write_restart_marker,
        )

        marker = tmp_path / "restart-requested"
        write_restart_marker(marker_path=marker)
        assert consume_restart_marker(marker_path=marker) is True
        assert not marker.exists()

    def test_consume_missing_returns_false(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import consume_restart_marker

        marker = tmp_path / "restart-requested"
        assert consume_restart_marker(marker_path=marker) is False

    def test_consume_skips_hook_when_unlink_fails(self, tmp_path: Path) -> None:
        from ductor_bot.infra.restart import (
            consume_restart_marker,
            register_restart_hook,
            unregister_restart_hook,
        )

        marker = tmp_path / "restart-requested"
        marker.mkdir()
        hook = Mock()
        register_restart_hook(tmp_path, hook)
        try:
            with pytest.raises(IsADirectoryError):
                consume_restart_marker(marker_path=marker)
            hook.assert_not_called()
        finally:
            unregister_restart_hook(tmp_path)

    def test_consume_succeeds_when_hook_fails(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from ductor_bot.infra.restart import (
            consume_restart_marker,
            register_restart_hook,
            unregister_restart_hook,
        )

        marker = tmp_path / "restart-requested"
        marker.touch()
        hook = Mock(side_effect=RuntimeError("hook failed"))
        register_restart_hook(tmp_path, hook)
        try:
            assert consume_restart_marker(marker_path=marker) is True
            assert not marker.exists()
            hook.assert_called_once()
            assert caplog.messages == ["Restart hook failed"]
        finally:
            unregister_restart_hook(tmp_path)


class TestExitRestart:
    """Test the EXIT_RESTART constant."""

    def test_exit_restart_is_42(self) -> None:
        from ductor_bot.infra.restart import EXIT_RESTART

        assert EXIT_RESTART == 42
