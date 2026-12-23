"""真实 git 夹具和生产 entry point 元数据；不调用真实模型。"""
import os
import shutil
import subprocess
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.nodes.base import NodeContext

ROOT = Path(__file__).resolve().parents[2]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture(autouse=True)
def registered_plugins(monkeypatch):
    # 从实际 pyproject 读取，避免测试另写一套注册表；不要求开发者先安装项目。
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    def discover(*, group, name):
        return [EntryPoint(name=name, value=config[group][name], group=group)] if name in config.get(group, {}) else []
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)


@pytest.fixture(autouse=True)
def _no_host_executors(tmp_path_factory, monkeypatch):
    """S3：与 interfaces/conftest 同口径——不许读宿主真实的执行者配置与额度账本，
    默认指向一个不存在的文件；要测池或账本的用例自己 monkeypatch.setenv 覆盖。"""
    empty = tmp_path_factory.mktemp("no-executors")
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(empty / "executors.json"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(empty / "ledger.jsonl"))


@pytest.fixture(autouse=True)
def hermetic_host(monkeypatch):
    # 基线会放行宿主的代理与 CLI 配置目录；测试里一律摘掉，免得假 codex 往真实 CODEX_HOME 写 rollout。
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "no_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory):
    """W2：整个 pytest 进程（xdist 下每个工作进程）只建一次的模板仓库，建法与原先逐条建的五条 git 相同；
    每条用例的 repo 是它的拷贝。会话结束时核对模板没被任何用例动过（HEAD、分支、工作区干净）。"""
    path = tmp_path_factory.mktemp("repo-template") / "repo"
    path.mkdir()
    git(path, "init", "-b", "trunk")
    git(path, "config", "user.name", "测试")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "base.txt").write_text("base\n")
    git(path, "add", ".")
    git(path, "commit", "-m", "初始")
    head = git(path, "rev-parse", "HEAD")
    yield path
    assert git(path, "rev-parse", "HEAD") == head, "模板仓库的 HEAD 被动过"
    assert git(path, "for-each-ref", "--format=%(refname)") == "refs/heads/trunk", "模板仓库多了分支"
    assert git(path, "status", "--porcelain") == "", "模板仓库工作区不干净"
    assert git(path, "worktree", "list", "--porcelain").count("worktree ") == 1, "模板仓库挂了工作树"


@pytest.fixture
def repo(tmp_path, repo_template):
    path = tmp_path / "repo"
    shutil.copytree(repo_template, path, symlinks=True)
    return path


@pytest.fixture
def context(repo, tmp_path):
    def create(kind, params=None, inputs=None, **kwargs):
        return NodeContext(loop={"nodes": {}}, node_id="test", node_def={"kind": kind, **kwargs},
                           attempt=1, params=params or {}, inputs=inputs or {}, vars={"x": 1},
                           input_digest=digest({"test": kind}), workspace=repo,
                           run_dir=tmp_path / "run", node_dir=tmp_path / "run/nodes/r1/test.1", env={})
    return create


@pytest.fixture
def fake_dsh(monkeypatch):
    path = ROOT / "tests/runtime/fake_dsh.py"
    monkeypatch.setenv("PULSELOOP_DSH", str(path))
    return path
