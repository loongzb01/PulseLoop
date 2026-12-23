"""H6（C5）：配置错误统一包装，离线验证四个命令。"""
import json
import os
import re
import subprocess
import sys

import pytest

from pulseloop.runtime import executors_config as ec


def config():
    return {"schema": "pulseloop.executors/1", "subscriptions": {
        "a": {"backend": "fake", "models": ["m"], "limits": [{"window": "5h", "unit": "calls", "max": 10**400}]}},
        "pools": {"p": [{"backend": "fake", "model": "m"}]}}


def test_h6_c5_load_rejects_huge_max_with_field_path(tmp_path):
    path = tmp_path / "executors.json"
    path.write_text(json.dumps(config()))
    with pytest.raises(ec.ExecutorsConfigError, match=r"subscriptions.a.limits\[0\].max"):
        ec.load_config(path)


@pytest.mark.parametrize("args", [["status"], ["check"], ["pick", "--pool", "p"], ["reset", "a"]])
def test_h6_c5_commands_return_structured_config_errors(tmp_path, args):
    path = tmp_path / "executors.json"
    path.write_text(json.dumps(config()))
    env = {**os.environ, "PULSELOOP_EXECUTORS": str(path), "PULSELOOP_LEDGER": str(tmp_path / "ledger.jsonl")}
    result = subprocess.run([sys.executable, "-m", "pulseloop.interfaces.cli", "executors", *args],
                            env=env, capture_output=True, text=True, timeout=20)
    response = json.loads(result.stdout)
    assert result.returncode == 1
    assert response["errors"][0]["code"] == "EXECUTORS_CONFIG"
    assert "subscriptions.a.limits[0].max" in response["errors"][0]["message"]
    assert not (tmp_path / "ledger.jsonl").exists()


@pytest.mark.parametrize("error_type", [ValueError, OverflowError, TypeError])
@pytest.mark.parametrize("absolute_path", [None, (), ("subscriptions", "a", "models")])
def test_h6_c5_loader_wraps_unexpected_validation_errors_with_field_path(
    tmp_path, monkeypatch, error_type, absolute_path,
):
    # 让真实 schema 校验读取 models 时抛错。解码结果同时含有无关的溢出值。
    class BrokenSubscription(dict):
        def __getitem__(self, key):
            if key == "models":
                error = error_type("fixture validation failure")
                if absolute_path is not None:
                    error.absolute_path = absolute_path
                raise error
            return super().__getitem__(key)

    cfg = config()
    cfg["subscriptions"]["a"] = BrokenSubscription(cfg["subscriptions"]["a"])
    path = tmp_path / "executors.json"
    path.write_text("{}")
    monkeypatch.setattr(ec.json, "loads", lambda *args, **kwargs: cfg)
    expected = {
        None: "subscriptions.a.limits[0].max",
        (): "（顶层）",
        ("subscriptions", "a", "models"): "subscriptions.a.models",
    }[absolute_path]
    with pytest.raises(ec.ExecutorsConfigError, match=re.escape(expected)) as exc:
        ec.load_config(path)
    assert error_type.__name__ in str(exc.value)
    assert exc.value.problems == [f"{expected}：{error_type.__name__}: fixture validation failure"]
