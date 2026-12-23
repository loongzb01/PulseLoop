"""executors_config：配置位置、加载与报错、账本位置、候选能力判断。不做真实调用。"""
import json
from pathlib import Path

import pytest

from pulseloop.kernel import executors as kx
from pulseloop.runtime import executors_config as ec
from pulseloop.runtime import ledger_io

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "docs/plans/2026-10-18-executors/executors.example.json"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ec.CONFIG_ENV, raising=False)
    monkeypatch.delenv(ec.LEDGER_ENV, raising=False)


def good():
    return json.loads(EXAMPLE.read_text())


def write(tmp_path, obj, raw=None):
    p = tmp_path / "executors.json"
    p.write_text(raw if raw is not None else json.dumps(obj))
    return p


def fail(path):
    with pytest.raises(ec.ExecutorsConfigError) as e:
        ec.load_config(path)
    assert str(path) in str(e.value)
    return e.value


# ------------------------------------------------------------ 位置
def test_config_path_default_and_env(monkeypatch, tmp_path):
    assert ec.config_path() == Path.home() / ".pulseloop" / "executors.json"
    monkeypatch.setenv(ec.CONFIG_ENV, str(tmp_path / "x.json"))
    assert ec.config_path() == tmp_path / "x.json"


def test_ledger_path_default_and_env(monkeypatch, tmp_path):
    assert ec.ledger_path() == ledger_io.DEFAULT_PATH
    monkeypatch.setenv(ec.LEDGER_ENV, str(tmp_path / "l.jsonl"))
    assert ec.ledger_path() == tmp_path / "l.jsonl"


# ------------------------------------------------------------ 加载
def test_missing_file_is_none(tmp_path):
    assert ec.load_config(tmp_path / "nope.json") is None


def test_env_path_used_when_no_argument(monkeypatch, tmp_path):
    monkeypatch.setenv(ec.CONFIG_ENV, str(write(tmp_path, good())))
    assert ec.load_config()["schema"] == "pulseloop.executors/1"
    monkeypatch.setenv(ec.CONFIG_ENV, str(tmp_path / "absent.json"))
    assert ec.load_config() is None


def test_loads_example_config():
    cfg = ec.load_config(EXAMPLE)
    assert set(cfg["pools"]) == {"cheap-agent", "strong-judge"}
    assert kx.check_config(cfg) == []


def test_bad_json(tmp_path):
    e = fail(write(tmp_path, None, raw="{不是json"))
    assert "不是合法 JSON" in str(e)


def test_not_utf8(tmp_path):
    p = tmp_path / "executors.json"
    p.write_bytes(b"\xff\xfe\x00")
    assert "不是合法 JSON" in str(fail(p))


def test_directory_is_config_error(tmp_path):
    fail(tmp_path)


def test_nan_and_infinity_rejected(tmp_path):
    for token in ("NaN", "Infinity", "-Infinity"):
        raw = json.dumps(good()).replace('"max": 12', f'"max": {token}', 1)
        assert token in raw
        e = fail(write(tmp_path, None, raw=raw))
        assert "非有限数" in str(e)


def test_schema_failure_lists_every_problem_with_path(tmp_path):
    cfg = good()
    del cfg["schema"]
    cfg["subscriptions"]["opencode-go"]["limits"][0]["max"] = "很多"
    e = fail(write(tmp_path, cfg))
    assert len(e.problems) >= 2
    text = str(e)
    assert "subscriptions.opencode-go.limits[0].max" in text
    assert "schema" in text


def test_top_level_not_object(tmp_path):
    fail(write(tmp_path, [1, 2]))


def test_check_config_problem_reported(tmp_path):
    cfg = good()
    cfg["pools"]["cheap-agent"].append({"backend": "kimi", "model": "kimi-code"})  # 不属于任何额度源
    e = fail(write(tmp_path, cfg))
    assert any("pools.cheap-agent" in p for p in e.problems)


# ------------------------------------------------------------ 能力
def test_incapable_unknown_backend():
    out = ec.incapable([{"backend": "ghost", "model": "m1"}, {"backend": "opencode", "model": "opencode/x"}],
                       read_only=False)
    assert out == {"ghost:m1": "本机没装 ghost 后端"}


def test_incapable_read_only_false_backend(monkeypatch):
    class Fake:
        META = {"read_only_capable": False}

    def discover(*, group, name):
        assert group == "pulseloop.backends"
        return [type("EP", (), {"load": lambda self: Fake})()] if name == "fakewrite" else []

    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)
    cands = [{"backend": "fakewrite", "model": "m", "effort": "high"}]
    out = ec.incapable(cands, read_only=True)
    assert list(out) == ["fakewrite:m"] and "只读" in out["fakewrite:m"]
    assert ec.incapable(cands, read_only=False) == {}


def test_incapable_real_backends_read_only():
    # dsh（0.3.0-rc.4+ --permission-mode read-only）与 codex 的 META.read_only_capable 均为真
    out = ec.incapable([{"backend": "dsh", "model": "deepseek-flash"},
                        {"backend": "codex", "model": "gpt-6.1-sol"}], read_only=True)
    assert out == {}


def test_incapable_result_shape_for_select():
    out = ec.incapable([{"backend": "ghost", "model": "m"}], read_only=False)
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in out.items())


def test_incapable_load_failure_is_reported(monkeypatch):
    class Broken:
        def load(self):
            raise ImportError("缺依赖")

    monkeypatch.setattr("pulseloop.runtime.support.entry_points", lambda *, group, name: [Broken()])
    out = ec.incapable([{"backend": "x", "model": "m"}], read_only=False)
    assert "加载失败" in out["x:m"]
