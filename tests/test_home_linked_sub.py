"""Sub-agent homes must resolve directly under the main home's agents directory."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack
from pathlib import Path

import pytest

from ductor_bot.home import linked_sub_home

_requires_directory_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="Requires POSIX directory permissions as a non-root user",
)


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ("standard", False),
        ("linked_main", False),
        ("missing_sub", False),
        ("linked_sibling", False),
        ("linked_outside", True),
        ("linked_agents", True),
        ("linked_within_main", True),
        ("dangling_link", True),
        ("linked_nested", True),
        ("symlink_loop", True),
        pytest.param("linked_via_blocked_directory", True, marks=_requires_directory_permissions),
        ("linked_via_file", True),
        pytest.param("blocked_agents", False, marks=_requires_directory_permissions),
        pytest.param("local_via_blocked_directory", False, marks=_requires_directory_permissions),
        ("local_via_file", False),
    ],
)
def test_linked_sub_home(tmp_path: Path, layout: str, expected: bool) -> None:
    main_home = tmp_path / "home"
    agents = main_home / "agents"
    main_home.mkdir()
    sub_home = agents / "sub1"
    if layout == "linked_agents":
        target = tmp_path / "outside" / "agents"
        (target / "sub1").mkdir(parents=True)
        os.symlink(target, agents, target_is_directory=True)  # noqa: PTH211
    else:
        agents.mkdir()

    if layout in {"standard", "linked_main"}:
        sub_home.mkdir()
    if layout == "linked_main":
        linked_main = tmp_path / "linked-home"
        os.symlink(main_home, linked_main, target_is_directory=True)  # noqa: PTH211
        main_home = linked_main
    if layout == "symlink_loop":
        outside = tmp_path / "outside"
        os.symlink(sub_home, outside, target_is_directory=True)  # noqa: PTH211

    targets = {
        "linked_sibling": agents / "sibling",
        "linked_outside": tmp_path / "outside" / "sub1",
        "linked_within_main": main_home / "data" / "sub1",
        "dangling_link": tmp_path / "missing" / "sub1",
        "linked_nested": agents / "container" / "sub2",
        "symlink_loop": tmp_path / "outside",
    }
    if layout in targets:
        target = targets[layout]
        if layout not in {"dangling_link", "symlink_loop"}:
            target.mkdir(parents=True)
        os.symlink(target, sub_home, target_is_directory=True)  # noqa: PTH211

    with ExitStack() as cleanup:
        if layout in {
            "linked_via_blocked_directory",
            "linked_via_file",
            "local_via_blocked_directory",
            "local_via_file",
        }:
            is_local = layout.startswith("local_")
            resolved_home = agents / "local-home" if is_local else tmp_path / "outside" / "home"
            resolved_home.mkdir(parents=True)
            intermediate = resolved_home.parent / "intermediate"
            if layout.endswith("_blocked_directory"):
                (intermediate / "child").mkdir(parents=True)
                cleanup.callback(intermediate.chmod, stat.S_IMODE(intermediate.stat().st_mode))
                intermediate.chmod(0o000)
                error_type = PermissionError
            else:
                intermediate.touch()
                error_type = NotADirectoryError
            target = intermediate / "child" / ".." / ".." / resolved_home.name
            sub_home.symlink_to(
                target.relative_to(agents) if is_local else target, target_is_directory=True
            )
            with pytest.raises(error_type):
                sub_home.resolve(strict=True)
            assert sub_home.resolve() == resolved_home
        if layout == "blocked_agents":
            sub_home.mkdir()
            cleanup.callback(agents.chmod, stat.S_IMODE(agents.stat().st_mode))
            agents.chmod(0o000)

        assert linked_sub_home(main_home, "sub1") is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RuntimeError("Symlink loop"), True),
        (OSError(errno.ELOOP, "Too many levels of symbolic links"), True),
        (PermissionError(errno.EACCES, "Permission denied"), True),
    ],
)
def test_linked_sub_home_resolution_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, expected: bool
) -> None:
    def fail(*_args: object, **_kwargs: object) -> Path:
        raise error

    monkeypatch.setattr(Path, "resolve", fail)

    assert linked_sub_home(tmp_path / "home", "sub1") is expected


@pytest.mark.parametrize("loop", ["agents", "sub1"])
def test_linked_sub_home_unresolved_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loop: str
) -> None:
    """Python 3.13 returns a symbolic link loop unresolved instead of raising."""
    main_home = tmp_path / "home"
    agents = main_home / "agents"
    main_home.mkdir()
    if loop == "sub1":
        agents.mkdir()
    link = agents if loop == "agents" else agents / "sub1"
    os.symlink(link, link, target_is_directory=True)  # noqa: PTH211

    def unresolved(path: Path, **_kwargs: object) -> Path:
        return path

    monkeypatch.setattr(Path, "resolve", unresolved)

    assert linked_sub_home(main_home, "sub1") is True
