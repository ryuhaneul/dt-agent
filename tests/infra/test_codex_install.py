"""Exercise the Codex Dockerfile install using fake CLI commands."""

import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("npm_statuses", "codex_statuses", "exit_code", "expected_calls"),
    [
        ([0], [0], 0, ["npm", "codex"]),
        ([0, 0, 0], [1, 1, 0], 0, ["npm", "codex", "sleep"] * 2 + ["npm", "codex"]),
        ([0] * 10, [1] * 10, 1, ["npm", "codex", "sleep"] * 9 + ["npm", "codex"]),
        ([1, 1, 0], [0], 0, ["npm", "sleep"] * 2 + ["npm", "codex"]),
    ],
    ids=["first_success", "codex_retry", "codex_exhausted", "npm_retry"],
)
def test_codex_install(tmp_path, npm_statuses, codex_statuses, exit_code, expected_calls):
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "docker/ductor-bot/Dockerfile").read_text(encoding="utf-8")
    instructions = dockerfile.replace("\\\n", "").splitlines()
    command = next(
        line.removeprefix("RUN ")
        for line in instructions
        if line.startswith("RUN ") and "@openai/codex" in line
    )

    log = tmp_path / "calls"
    log.touch()
    for name, statuses in (
        ("npm", npm_statuses),
        ("codex", codex_statuses),
        ("sleep", [0] * 9),
    ):
        fake = tmp_path / name
        fake.write_text(
            "#!/bin/sh\n"
            f'printf "{name} %s\\n" "$*" >> calls\n'
            f"count=0; if [ -f {name}.count ]; then read -r count < {name}.count; fi\n"
            f'printf "%s\\n" "$((count + 1))" > {name}.count\n'
            f"set -- {' '.join(map(str, statuses))}\n"
            'shift "$count" || exit 99\n'
            'exit "${1:-99}"\n',
            encoding="utf-8",
        )
        fake.chmod(0o700)

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=tmp_path,
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    arguments = {
        "npm": "install -g --prefer-online @openai/codex",
        "codex": "--version",
        "sleep": "60",
    }
    assert result.returncode == exit_code, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        f"{name} {arguments[name]}" for name in expected_calls
    ]
