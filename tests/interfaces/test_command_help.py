"""commands.yaml 驱动的根命令与子命令 help。"""
from pathlib import Path

import pytest
import yaml

from pulseloop.interfaces.cli import LOOPLESS, NO_SUMMARY
from pulseloop.kernel import types

ROOT = Path(__file__).resolve().parents[2]
COMMANDS = yaml.safe_load((ROOT / ".agent" / "commands.yaml").read_text(encoding="utf-8"))["commands"]

pytestmark = pytest.mark.fast_contract


def test_root_help_lists_every_command_once(cli):
    done = cli("--help")
    assert done.code == 0 and done.json["ok"] is True
    assert types.validate("response", done.json) == []
    assert done.stderr == [f"pulseloop {c['usage']}  —— {c['help']}" for c in COMMANDS]
    assert [(c["name"], c["usage"]) for c in done.json["result"]] == [(c["name"], c["usage"]) for c in COMMANDS]


@pytest.mark.parametrize("spec", COMMANDS, ids=lambda c: c["name"])
@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_every_command_help_wins_without_side_effects(cli, tmp_path, spec, flag):
    target = tmp_path / "must-not-exist.json"
    missing_repo = tmp_path / "must-not-exist"
    done = cli(spec["name"], flag, "--loop", target, "--repo", missing_repo, "--unknown")
    assert done.code == 0 and done.json["ok"] is True, done.json
    assert done.json["result"] == {"usage": spec["usage"], "help": spec["help"]}
    if spec["name"] in LOOPLESS:   # 与 loop 无关的命令不带 summary；其余字段仍按 response 契约
        assert "summary" not in done.json
        assert types.validate("response", {**done.json, "summary": dict(NO_SUMMARY)}) == []
    else:
        assert types.validate("response", done.json) == []
    assert done.stderr == [f"pulseloop {spec['usage']}  —— {spec['help']}"]
    assert not target.exists() and not missing_repo.exists()
    assert not (tmp_path / ".pulseloop").exists()
