"""interfaces 测试：每条命令起子进程跑 cli，stdout 解析成一个 JSON，stderr 是人话。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.services.services_helpers import repo_template  # noqa: F401 - 会话级模板，services 的 repo 夹具依赖它（W2）

ROOT = Path(__file__).resolve().parents[2]
# 子进程入口：可选地按 pyproject 注册插件（项目没 pip install 时 entry point 找不到），跑完把已加载的
# pulseloop.runtime / pulseloop.services 模块写到 stderr 最后一行，测试据此断言懒加载。
BOOT = """
import json, os, sys
if os.environ.get("PL_TEST_PLUGINS") == "1":
    import tomllib
    from importlib.metadata import EntryPoint
    import pulseloop.runtime.support as S
    cfg = tomllib.loads(open(os.environ["PL_PYPROJECT"], "rb").read().decode())["project"]["entry-points"]
    def fake(*, group, name=None):
        found = cfg.get(group, {})
        return [EntryPoint(name=n, value=v, group=group) for n, v in found.items() if name in (None, n)]
    S.entry_points = fake
from pulseloop.interfaces import cli
code = cli.main(sys.argv[1:])
mods = sorted(m for m in sys.modules if m.startswith(("pulseloop.runtime", "pulseloop.services")))
sys.stderr.write("@@MODULES " + json.dumps(mods) + "\\n")
sys.exit(code)
"""


class Done:
    def __init__(self, proc):
        self.code = proc.returncode
        lines = proc.stderr.splitlines()
        assert lines and lines[-1].startswith("@@MODULES "), proc.stderr
        self.modules = json.loads(lines[-1][len("@@MODULES "):])
        self.stderr = lines[:-1]
        out = proc.stdout.splitlines()
        assert len(out) == 1, f"stdout 必须恰好一个 JSON：{proc.stdout!r}"
        self.json = json.loads(out[0])


@pytest.fixture
def cli(tmp_path):
    def call(*args, cwd=None, env=None, plugins=False):
        e = {**os.environ, "PYTHONPATH": str(ROOT / "src"), **(env or {})}
        if plugins:
            e.update(PL_TEST_PLUGINS="1", PL_PYPROJECT=str(ROOT / "pyproject.toml"))
        proc = subprocess.run([sys.executable, "-c", BOOT, *map(str, args)], cwd=cwd or tmp_path, env=e,
                              capture_output=True, text=True, timeout=120)
        return Done(proc)
    return call


@pytest.fixture(autouse=True)
def _no_host_executors(tmp_path_factory, monkeypatch):
    """创建流程会读本机执行者配置（~/.pulseloop/executors.json）：测试不许受宿主真实配置影响，
    默认指向一个不存在的文件；要测池的用例自己 monkeypatch.setenv 覆盖。"""
    empty = tmp_path_factory.mktemp("no-executors")
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(empty / "executors.json"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(empty / "ledger.jsonl"))
