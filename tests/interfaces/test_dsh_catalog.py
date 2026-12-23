"""组目录时读本机 dsh 配置的模型：dsh 没有模型开关，catalog 里 dsh 的模型就是它会跑的那个。"""
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.interfaces import cli

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def registered(monkeypatch):
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]

    def discover(*, group, name=None):
        return [EntryPoint(name=n, value=v, group=group) for n, v in config.get(group, {}).items() if name in (None, n)]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)
    cli._dsh_configured_model.cache_clear()
    yield
    cli._dsh_configured_model.cache_clear()


def dsh_entry(cat):
    return next(b for b in cat["installed"]["backends"] if b["name"] == "dsh")


def test_installed_dsh_model_comes_from_its_config(registered, monkeypatch):
    monkeypatch.setenv("PULSELOOP_DSH", str(ROOT / "tests/runtime/fake_dsh.py"))  # dump-config 报 deepseek-flash
    installed = cli._installed()
    assert next(b for b in installed["backends"] if b["name"] == "dsh")["configured_model"] == "deepseek-flash"
    entry = dsh_entry(C.build(installed, []))
    assert entry["default_model"] == "deepseek-flash" and entry["models"] == ["deepseek-flash"]


def test_without_dsh_falls_back_to_static_list(registered, monkeypatch, tmp_path):
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "no-such-dsh"))
    installed = cli._installed()
    assert "configured_model" not in next(b for b in installed["backends"] if b["name"] == "dsh")
    assert dsh_entry(C.build(installed, []))["default_model"] == C.BACKEND_MODELS["dsh"]["default_model"]
