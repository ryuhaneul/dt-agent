"""Exercise update.sh in disposable homes with fake git, Docker, and gateway commands."""

# ruff: noqa: INP001 -- Standalone unittest discovery needs no package initializer.
from __future__ import annotations

import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROMPT_SWAP = "Swap now? Running work will be interrupted. [y/N] "
ABORTED_BUILT = (
    "The new image is built and the running container is unchanged. "
    "Run ./scripts/update.sh v1.0.0 later to swap."
)
FAKE_GIT = """#!/bin/sh
printf 'git %s\\n' "$*" >> "$FAKE_LOG"
if [ "$1" = ls-remote ]; then
    printf '0123456789abcdef0123456789abcdef01234567\\trefs/tags/v1.0.0\\n'
elif [ "$1" = tag ]; then
    printf 'v1.0.0\\n'
elif [ "$1" = rev-list ]; then
    printf '1\\n'
elif [ "$1" = rev-parse ]; then
    if [ "$2" = HEAD ]; then printf 'old\\n'; else printf 'new\\n'; fi
fi
exit 0
"""
FAKE_DOCKER = """#!/bin/sh
printf 'docker %s\\n' "$*" >> "$FAKE_LOG"
if [ "$1" = compose ] && [ "$2" = build ]; then
    printf '%s\\n' "$FAKE_TURNS_AFTER_BUILD" > "$FAKE_HOME/inflight_turns.json"
    printf '%s\\n' "$FAKE_TASKS_AFTER_BUILD" > "$FAKE_HOME/tasks.json"
fi
exit 0
"""

FAKE_PYTHON = """#!/bin/sh
if [ "$1" = scripts/webchat.py ]; then
    printf 'python3 %s\\n' "$*" >> "$FAKE_LOG"
    if [ "$PWD" != "$FAKE_REPO" ] || [ -t 0 ]; then exit 99; fi
    printf 'gateway output\\n'
    exit "$FAKE_GATEWAY_EXIT"
fi
exec "$FAKE_PYTHON" "$@"
"""
GATEWAY_CALL = "python3 scripts/webchat.py up"
GATEWAY_HEADING = "=== Updating web chat gateway ==="
GATEWAY_FAILED = "The web chat gateway was not updated. Run python3 scripts/webchat.py up to retry."


class UpdateInflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ductorverify-update-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("_home.sh", "update.sh"):
            shutil.copy2(ROOT / "scripts" / name, self.repo / "scripts" / name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, source in (
            ("git", FAKE_GIT), ("docker", FAKE_DOCKER), ("python3", FAKE_PYTHON)
        ):
            command = self.bin / name
            command.write_text(source, encoding="utf-8")
            command.chmod(0o700)
        self.log = self.root / "commands.log"
        self.home = self.root / "home"

    def run_update(
        self, answers, *, turns=(), tasks=(), initial_turns=(), initial_tasks=(), profiles="",
        gateway_exit=0,
    ):
        self.home.mkdir(exist_ok=True)
        (self.home / "inflight_turns.json").write_text(
            json.dumps({"turns": dict(enumerate(initial_turns))}), encoding="utf-8"
        )
        (self.home / "tasks.json").write_text(
            json.dumps({"tasks": initial_tasks}), encoding="utf-8"
        )
        env_file = self.repo / ".env"
        if profiles is None:
            env_file.unlink(missing_ok=True)
        else:
            env_file.write_text(
                "DUCTOR_HOME=" + json.dumps(str(self.home)) + "\n" + profiles, encoding="utf-8"
            )
        self.log.unlink(missing_ok=True)
        env = dict(
            os.environ,
            HOME=str(self.root / "user"),
            ONBOARD_LANGUAGE="en",
            LC_ALL="C",
            PATH=str(self.bin) + os.pathsep + "/usr/bin" + os.pathsep + "/bin",
            FAKE_LOG=str(self.log),
            FAKE_PYTHON=sys.executable,
            FAKE_REPO=str(self.repo),
            FAKE_GATEWAY_EXIT=str(gateway_exit),
            FAKE_HOME=str(self.home),
            FAKE_TURNS_AFTER_BUILD=json.dumps({"turns": dict(enumerate(turns))}),
            FAKE_TASKS_AFTER_BUILD=json.dumps({"tasks": tasks}),
        )
        env.pop("DUCTOR_HOME", None)
        if profiles is None:
            env["DUCTOR_HOME"] = str(self.home)
        # read -p displays prompts only with terminal input; output remains captured.
        master, slave = pty.openpty()
        try:
            os.write(master, answers.encode())
            result = subprocess.run(
                ["bash", str(self.repo / "scripts/update.sh")],
                cwd=self.root,
                env=env,
                stdin=slave,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            os.close(slave)
            os.close(master)
        calls = self.log.read_text(encoding="utf-8").splitlines()
        return result, calls

    def test_webchat_profile_refreshes_gateway_after_swap(self):
        for profiles in (
            "COMPOSE_PROFILES=webchat",
            "COMPOSE_PROFILES=other,webchat",
            'COMPOSE_PROFILES="webchat"',
            "COMPOSE_PROFILES=other\nCOMPOSE_PROFILES='other, webchat' # enabled",
        ):
            with self.subTest(profiles=profiles):
                result, calls = self.run_update("y\n", profiles=profiles)
                assert result.returncode == 0, result.stderr
                assert calls.count(GATEWAY_CALL) == 1
                assert calls[-4:] == ["docker compose up -d", GATEWAY_CALL, "docker builder prune -f --filter until=24h", "docker compose ps"]
                assert GATEWAY_HEADING in result.stdout
                assert "gateway output" in result.stdout

    def test_without_webchat_profile_skips_gateway(self):
        for profiles in (
            None, "", "COMPOSE_PROFILES=other", "COMPOSE_PROFILES=webchat2",
            "COMPOSE_PROFILES=webchat\nCOMPOSE_PROFILES=other",
        ):
            with self.subTest(profiles=profiles):
                result, calls = self.run_update("y\n", profiles=profiles)
                assert result.returncode == 0, result.stderr
                assert calls[-3:] == ["docker compose up -d", "docker builder prune -f --filter until=24h", "docker compose ps"]
                assert GATEWAY_CALL not in calls
                assert GATEWAY_HEADING not in result.stdout

    def test_declining_update_skips_gateway(self):
        for answers, turns in (("n\n", ()), ("y\nn\n", ({},))):
            with self.subTest(answers=answers):
                result, calls = self.run_update(
                    answers, turns=turns, profiles="COMPOSE_PROFILES=webchat"
                )
                assert result.returncode == 0, result.stderr
                assert "docker compose up -d" not in calls
                assert GATEWAY_CALL not in calls
                assert GATEWAY_HEADING not in result.stdout

    def test_gateway_failure_still_shows_status_and_exits_one(self):
        result, calls = self.run_update("y\n", profiles="COMPOSE_PROFILES=webchat", gateway_exit=3)
        assert result.returncode == 1
        assert calls[-4:] == ["docker compose up -d", GATEWAY_CALL, "docker builder prune -f --filter until=24h", "docker compose ps"]
        assert GATEWAY_FAILED in result.stderr
        assert "=== Status ===" in result.stdout

    def test_turn_arriving_during_build_decline_keeps_container(self):
        result, calls = self.run_update("y\nn\n", turns=[{"chat_id": 1}])
        assert result.returncode == 0, result.stderr
        assert PROMPT_SWAP in result.stderr
        assert "WARN: 1 in-flight turn(s)" in result.stdout
        assert ABORTED_BUILT in result.stdout
        assert any(call.startswith("docker compose build ") for call in calls)
        assert "docker compose up -d" not in calls

    def test_turn_arriving_during_build_accept_swaps_container(self):
        result, calls = self.run_update("y\ny\n", turns=[{"chat_id": 1}])
        assert result.returncode == 0, result.stderr
        assert "docker compose up -d" in calls

    def test_no_running_work_swaps_without_extra_prompt(self):
        result, calls = self.run_update("y\n")
        assert result.returncode == 0, result.stderr
        assert PROMPT_SWAP not in result.stderr
        assert "docker compose up -d" in calls

    def test_two_inflight_turns_are_counted(self):
        result, calls = self.run_update("y\nn\n", turns=[{}, {}])
        assert result.returncode == 0, result.stderr
        assert "WARN: 2 in-flight turn(s)" in result.stdout
        assert "docker compose up -d" not in calls

    def test_apostrophe_home_counts_turns_and_tasks(self):
        self.home = self.root / "user's home"
        for kind in ("turn", "task"):
            with self.subTest(kind=kind):
                turns = [{"chat_id": 1}] if kind == "turn" else []
                tasks = [{"status": "running"}, {"status": "done"}] if kind == "task" else []
                result, calls = self.run_update(
                    "y\nn\n",
                    turns=turns,
                    tasks=tasks,
                    initial_turns=turns,
                    initial_tasks=tasks,
                )
                assert result.returncode == 0, result.stderr
                warning = (
                    "WARN: 1 in-flight turn(s)" if kind == "turn" else "WARN: 1 background task(s)"
                )
                assert warning in result.stdout.split("=== Building new image ===")[0]
                assert result.stdout.count(warning) == 2
                assert PROMPT_SWAP in result.stderr
                assert ABORTED_BUILT in result.stdout
                assert "docker compose up -d" not in calls


WAITING = "An image built for this release is not running yet."
PROMPT_BUILT = "Swap to it now without rebuilding? [y/N] "
PROMPT_REBUILD = "Rebuild anyway? [y/N] "
TAIL = ["docker compose up -d", "docker builder prune -f --filter until=24h", "docker compose ps"]

STATEFUL_GIT = """#!/bin/sh
printf 'git %s\\n' "$*" >> "$FAKE_LOG"
if [ "$1" = ls-remote ]; then
    printf '0123456789abcdef0123456789abcdef01234567\\trefs/tags/v1.0.0\\n'
elif [ "$1" = tag ]; then
    printf 'v1.0.0\\n'
elif [ "$1" = rev-list ]; then
    printf '1\\n'
elif [ "$1" = checkout ]; then
    printf 'new\\n' > "$FAKE_STATE/head"
elif [ "$1" = rev-parse ]; then
    if [ "$2" = HEAD ]; then
        cat "$FAKE_STATE/head"
        if [ "${FAKE_HEAD_FAIL_AFTER_BUILD:-}" = 1 ] && [ -f "$FAKE_STATE/built" ]; then exit 1; fi
    elif [ "$2" = --git-dir ]; then printf '%s\\n' "$FAKE_GITDIR"
    else printf 'new\\n'; fi
fi
exit 0
"""
STATEFUL_DOCKER = """#!/bin/sh
printf 'docker %s\\n' "$*" >> "$FAKE_LOG"
if [ "$1" = inspect ]; then
    [ -f "$FAKE_STATE/running" ] || exit 1
    case "$*" in
        *Config.Image*) [ "${FAKE_INSPECT_FAIL:-}" = 1 ] && exit 1; printf 'fixture-bot\\n' ;;
        *'{{.Image}}'*) [ "${FAKE_INSPECT_FAIL:-}" = 1 ] && exit 1; cat "$FAKE_STATE/running" ;;
    esac
elif [ "$1" = image ] && [ "$2" = inspect ]; then
    [ "${FAKE_INSPECT_FAIL:-}" = 1 ] && exit 1
    cat "$FAKE_STATE/tag"
    [ "${FAKE_IMAGE_INSPECT_RC:-0}" = 0 ] || exit "$FAKE_IMAGE_INSPECT_RC"
elif [ "$1" = compose ] && [ "$2" = build ]; then
    printf '%s\\n' "$FAKE_TURNS_AFTER_BUILD" > "$FAKE_HOME/inflight_turns.json"
    printf '%s\\n' "$FAKE_TASKS_AFTER_BUILD" > "$FAKE_HOME/tasks.json"
    printf 'sha256:built-%s\\n' "$(cat "$FAKE_STATE/head")" > "$FAKE_STATE/tag"
    : > "$FAKE_STATE/built"
    [ -n "${FAKE_HEAD_AFTER_BUILD:-}" ] && printf '%s\\n' "$FAKE_HEAD_AFTER_BUILD" > "$FAKE_STATE/head"
elif [ "$1" = compose ] && [ "$2" = up ]; then
    cat "$FAKE_STATE/tag" > "$FAKE_STATE/running"
fi
exit 0
"""


class UpdateBuiltImageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ductorverify-built-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("_home.sh", "update.sh"):
            (self.repo / "scripts" / name).write_bytes((ROOT / "scripts" / name).read_bytes())
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, source in (("git", STATEFUL_GIT), ("docker", STATEFUL_DOCKER), ("python3", FAKE_PYTHON)):
            command = self.bin / name
            command.write_text(source, encoding="utf-8")
            command.chmod(0o700)
        self.state = self.root / "state"
        self.state.mkdir()
        self.gitdir = self.root / "gitdir"
        self.gitdir.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.log = self.root / "commands.log"
        self.set_state(head="old", tag="sha256:first", running="sha256:first")

    def set_state(self, **values):
        for name, value in values.items():
            target = self.state / name
            if value is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(value + "\n", encoding="utf-8")

    def get_state(self, name):
        target = self.state / name
        return target.read_text(encoding="utf-8").strip() if target.exists() else None

    @property
    def marker(self):
        target = self.gitdir / "dt-agent-update-built"
        return target.read_text(encoding="utf-8") if target.exists() else None

    def run_update(self, answers, *, args=(), turns=(), tasks=(), initial_turns=(), initial_tasks=(), profiles="",
            gitdir=None, **extra):
        (self.home / "inflight_turns.json").write_text(json.dumps({"turns": dict(enumerate(initial_turns))}))
        (self.home / "tasks.json").write_text(json.dumps({"tasks": list(initial_tasks)}))
        (self.repo / ".env").write_text("DUCTOR_HOME=" + json.dumps(str(self.home)) + "\n" + profiles)
        self.log.unlink(missing_ok=True)
        env = dict(os.environ, HOME=str(self.root / "user"), ONBOARD_LANGUAGE="en", LC_ALL="C",
                   PATH=str(self.bin) + os.pathsep + "/usr/bin" + os.pathsep + "/bin",
                   FAKE_LOG=str(self.log), FAKE_PYTHON=sys.executable, FAKE_REPO=str(self.repo),
                   FAKE_GATEWAY_EXIT="0", FAKE_HOME=str(self.home), FAKE_STATE=str(self.state),
                   FAKE_GITDIR=str(gitdir or self.gitdir),
                   FAKE_TURNS_AFTER_BUILD=json.dumps({"turns": dict(enumerate(turns))}),
                   FAKE_TASKS_AFTER_BUILD=json.dumps({"tasks": list(tasks)}), **extra)
        env.pop("DUCTOR_HOME", None)
        master, slave = pty.openpty()
        try:
            os.write(master, answers.encode())
            result = subprocess.run(["bash", str(self.repo / "scripts/update.sh"), *args], cwd=self.root, env=env,
                                    stdin=slave, capture_output=True, text=True, timeout=30, check=False)
        finally:
            os.close(slave)
            os.close(master)
        calls = [c for c in self.log.read_text(encoding="utf-8").splitlines() if c.startswith(("docker compose",
                 "docker builder", "python3 "))]
        return result, calls

    def build_and_decline(self, **kwargs):
        return self.run_update("y\nn\n", turns=({"chat": 1},), **kwargs)

    def test_declined_swap_records_the_build_and_names_the_release(self):
        result, calls = self.build_and_decline()
        assert self.marker == "new sha256:built-new\n"
        assert ABORTED_BUILT in result.stdout
        assert "docker compose up -d" not in calls
        assert result.returncode == 0, result.stderr

    def test_rerun_swaps_to_the_built_image_without_building(self):
        self.build_and_decline()
        result, calls = self.run_update("y\n")
        assert WAITING in result.stdout
        assert PROMPT_BUILT in result.stderr
        assert calls == TAIL
        assert PROMPT_REBUILD not in result.stderr
        assert result.returncode == 0, result.stderr
        assert self.get_state("running") == "sha256:built-new"

    def test_no_offer_after_the_swap(self):
        self.build_and_decline()
        self.run_update("y\n")
        result, calls = self.run_update("n\n")
        assert WAITING not in result.stdout
        assert PROMPT_REBUILD in result.stderr
        assert calls == []
        assert result.returncode == 0, result.stderr

    def test_declining_the_offer_asks_about_rebuilding(self):
        self.build_and_decline()
        result, calls = self.run_update("n\nn\n")
        assert WAITING in result.stdout
        assert PROMPT_BUILT in result.stderr
        assert PROMPT_REBUILD in result.stderr
        assert calls == []
        assert result.returncode == 0, result.stderr

    def test_declining_the_offer_then_rebuilding_builds_again(self):
        self.build_and_decline()
        result, calls = self.run_update("n\ny\ny\n")
        assert calls[0].startswith("docker compose build ")
        assert calls[1:] == TAIL
        assert result.returncode == 0, result.stderr

    def test_record_of_another_commit_is_ignored(self):
        self.build_and_decline()
        (self.gitdir / "dt-agent-update-built").write_text("other sha256:built-new\n")
        result, calls = self.run_update("n\n")
        assert WAITING not in result.stdout
        assert calls == []

    def test_record_is_ignored_when_the_image_name_points_elsewhere(self):
        self.build_and_decline()
        self.set_state(tag="sha256:later")
        result, calls = self.run_update("n\n")
        assert WAITING not in result.stdout
        assert calls == []

    def test_no_offer_when_the_container_runs_the_recorded_image(self):
        self.build_and_decline()
        self.set_state(running="sha256:built-new")
        result, calls = self.run_update("n\n")
        assert WAITING not in result.stdout
        assert calls == []

    def test_no_record_when_checkout_differs_before_the_build(self):
        moved = STATEFUL_GIT.replace("printf 'new\\n' > \"$FAKE_STATE/head\"", "printf 'elsewhere\\n' > \"$FAKE_STATE/head\"")
        assert moved != STATEFUL_GIT
        (self.bin / "git").write_text(moved)
        _, calls = self.build_and_decline()
        assert any(c.startswith("docker compose build ") for c in calls)
        assert self.marker is None

    def test_no_record_when_checkout_differs_after_the_build(self):
        self.build_and_decline(FAKE_HEAD_AFTER_BUILD="elsewhere")
        assert self.marker is None

    def test_unwritable_record_does_not_stop_the_update(self):
        result, calls = self.run_update("y\n", gitdir=self.root / "missing")
        assert calls[0].startswith("docker compose build ")
        assert calls[1:] == TAIL
        assert result.returncode == 0, result.stderr

    def test_running_work_is_shown_before_the_offer(self):
        self.build_and_decline()
        result, calls = self.run_update("y\n", initial_turns=({"chat": 1}, {"chat": 2}),
                                        initial_tasks=({"status": "running"},))
        out = result.stdout
        assert out.index(WAITING) < out.index("WARN: 2 in-flight turn(s) will be interrupted.") < out.index("=== Swapping container ===")
        assert "WARN: 1 background task(s) will be killed (can be resumed after restart)." in out
        assert calls == TAIL

    def test_offer_path_refreshes_the_gateway(self):
        self.build_and_decline()
        result, calls = self.run_update("y\n", profiles="COMPOSE_PROFILES=webchat\n")
        assert calls == ["docker compose up -d", "python3 scripts/webchat.py up", "docker builder prune -f --filter until=24h", "docker compose ps"]
        assert result.returncode == 0, result.stderr

    def test_failing_lookups_mean_no_offer(self):
        self.build_and_decline()
        result, calls = self.run_update("n\n", FAKE_INSPECT_FAIL="1")
        assert WAITING not in result.stdout
        assert PROMPT_REBUILD in result.stderr
        assert calls == []
        assert result.returncode == 0, result.stderr

    def test_explicit_release_argument_takes_the_offer_path(self):
        self.build_and_decline()
        result, calls = self.run_update("y\n", args=("v1.0.0",))
        assert WAITING in result.stdout
        assert calls == TAIL
        assert result.returncode == 0, result.stderr

    def test_no_record_without_a_container(self):
        self.set_state(running=None)
        result, calls = self.run_update("")
        assert calls[0].startswith("docker compose build ")
        assert calls[1:] == TAIL
        assert self.marker is None
        assert result.returncode == 0, result.stderr

    def test_image_lookup_that_prints_and_fails_means_no_offer(self):
        self.build_and_decline()
        result, calls = self.run_update("n\nn\n", FAKE_IMAGE_INSPECT_RC="1")
        assert WAITING not in result.stdout
        assert PROMPT_REBUILD in result.stderr
        assert calls == []
        assert result.returncode == 0, result.stderr

    def test_checkout_lookup_that_prints_and_fails_after_the_build_means_no_record(self):
        result, _ = self.build_and_decline(FAKE_HEAD_FAIL_AFTER_BUILD="1")
        assert self.marker is None
        assert self.get_state("tag") == "sha256:built-new"
        assert ABORTED_BUILT in result.stdout


if __name__ == "__main__":
    unittest.main()
