"""The image installs the auto memory policy only when the build argument asks for it."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "docker/ductor-bot/managed-settings/20-dt-agent-auto-memory.json"
TARGET = "/etc/claude-code/managed-settings.d/20-dt-agent-auto-memory.json"


def test_auto_memory_policy_content() -> None:
    content = (ROOT / SOURCE).read_text(encoding="utf-8")
    assert content == '{"autoMemoryEnabled": false}\n'
    assert json.loads(content)["autoMemoryEnabled"] is False


def test_auto_memory_policy_is_installed_only_for_off_before_runtime_user() -> None:
    dockerfile = (ROOT / "docker/ductor-bot/Dockerfile").read_text(encoding="utf-8")
    start = dockerfile.index("ARG DUCTOR_CLAUDE_AUTO_MEMORY=\n")
    block = dockerfile[start : dockerfile.index("USER ductor")]
    assert f"COPY {SOURCE} {TARGET}" not in dockerfile
    assert f"COPY {SOURCE} /tmp/20-dt-agent-auto-memory.json\n" in block
    assert f"target={TARGET};" in block
    cases = block[block.index('case "$DUCTOR_CLAUDE_AUTO_MEMORY" in') : block.index("esac")]
    empty, off, other = cases.split(";;")[:3]
    assert '"") [ ! -e "$target" ]' in empty
    assert "install " not in empty
    assert 'install -o root -g root -m 0644 /tmp/20-dt-agent-auto-memory.json "$target"' in off
    assert '{"autoMemoryEnabled": False}' in off
    assert "*)" in other
    assert "exit 1" in other
    assert "install " not in other


def test_compose_passes_auto_memory_argument_with_empty_default() -> None:
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert '        DUCTOR_CLAUDE_AUTO_MEMORY: "${DUCTOR_CLAUDE_AUTO_MEMORY:-}"\n' in compose
