"""Checks specific to the standalone public distribution."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_wheel_command_manifest_matches_source():
    assert (ROOT / ".agent/commands.yaml").read_bytes() == (
        ROOT / "src/pulseloop/authoring/commands.yaml"
    ).read_bytes()


def test_public_documentation():
    for name in ("README.md", "README.zh-CN.md", "LICENSE", "SECURITY.md", "CONTRIBUTING.md"):
        assert (ROOT / name).read_text(encoding="utf-8").strip()
