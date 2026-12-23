"""services 测试共用的构造器。不放 conftest：多个目录的 conftest 同名，按名字 import 会串。"""
import asyncio
import json
import shutil
import subprocess
import tomllib
from contextlib import asynccontextmanager
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
EXAMPLES = ROOT / "tests" / "contracts" / "examples"
EMIT = str(HERE / "emit.py")


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def example(name):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


HOLD_CAP = 50   # 秒：放行文件始终不出现时，占位程序自己以 3 退出，漏写放行的错是明确的失败而不是挂住


def hold_until_released(cap=HOLD_CAP):
    """W3：占位程序（python -c）开头的几行——等 sys.argv[1] 这个放行文件出现才往下走，每 0.05 秒看一次，
    到上限仍没有放行就以 3 退出。取代"固定睡 N 秒"：测试观察完"它还在跑"之后写放行文件（见 release）。
    用法：code = hold_until_released() + "import json; print(json.dumps({...}))"，argv = [python, "-c", code, str(放行文件)]。"""
    return ("import os, sys, time\n_gate, _end = sys.argv[1], time.monotonic() + %d\n"
            "while not os.path.exists(_gate):\n    if time.monotonic() > _end:\n        sys.exit(3)\n    time.sleep(0.05)\n" % cap)


def release(path):
    """写放行文件：让 hold_until_released 的占位程序继续。"""
    Path(path).write_text("go\n")


def emit_params(outputs, counter=None, **extra):
    """program 节点：用假程序按次吐固定 JSON。"""
    args = {"outputs": outputs}
    if counter:
        args["counter"] = str(counter)
    return {"argv": ["python3", EMIT], "args": args, **extra}


def check_pass():
    return {"provider": "script", "args": {"argv": ["python3", EMIT],
                                           "args": {"outputs": [{"status": "pass", "findings": []}]}}}


def read_events(run_dir):
    return [json.loads(line) for line in (Path(run_dir) / "events.jsonl").read_text(encoding="utf-8").splitlines()]


@asynccontextmanager
async def fake_deepseek(monkeypatch, verdict="pass"):
    """本地假 DeepSeek：总是返回 {verdict, reasons: []}。"""
    seen = []

    async def handle(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        size = int(next(line.split(b":", 1)[1] for line in headers.split(b"\r\n")
                        if line.lower().startswith(b"content-length:")))
        seen.append(json.loads(await reader.readexactly(size)))
        content = json.dumps({"verdict": verdict, "reasons": []})
        body = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    monkeypatch.setenv("PULSELOOP_DEEPSEEK_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    monkeypatch.delenv("PULSELOOP_DEEPSEEK_PRICING", raising=False)
    async with server:
        yield seen


def coding_loop(task="write:src/feature.py", **boundary):
    """contracts 正例 coding_loop，check 换成仓库里总是 pass 的脚本（相对 workspace），judge 走本地假 DeepSeek。"""
    loop = example("loop_coding.json")
    loop["nodes"]["tests"]["params"] = {"provider": "script", "args": {"argv": ["python3", "checks/pass_check.py"]}}
    loop["nodes"]["review"]["params"] = {"prompt": "审查本次 diff 是否只做了任务要求的事",
                                         "provider": "deepseek", "model": "deepseek-v4-flash",
                                         "env": ["DEEPSEEK_API_KEY"]}
    loop["boundary"].update(boundary)
    return loop, {"task": task}


def patch_plugins(monkeypatch):
    """同 tests/runtime：从 pyproject 读 entry point，不要求先安装项目。模块级夹具（W4）也用它，
    因为函数级的 registered_plugins 排在模块级夹具之后才生效。"""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]

    def discover(*, group, name):
        return [EntryPoint(name=name, value=config[group][name], group=group)] if name in config.get(group, {}) else []
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)


@pytest.fixture(autouse=True)
def registered_plugins(monkeypatch):
    patch_plugins(monkeypatch)


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory):
    """W2：整个 pytest 进程（xdist 下每个工作进程）只建一次的模板仓库，建法与原先逐条建的 git 命令相同；
    每条用例的 repo 是它的拷贝。会话结束时核对模板没被任何用例动过（HEAD、分支、工作区干净）。
    interfaces 的 conftest 也导入它，因为那里的用例直接用 repo。"""
    path = tmp_path_factory.mktemp("repo-template") / "repo"
    (path / "src").mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "测试")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "src" / "app.py").write_text("print('hi')\n")
    (path / "params.yaml").write_text("a: 1\n")
    # 仓库自带的检查脚本：loop 里按 workspace 相对路径引用，golden 的 loop.json 里就没有本机绝对路径
    (path / "checks").mkdir()
    (path / "checks" / "pass_check.py").write_text(
        "import json, sys\njson.load(sys.stdin)\nprint(json.dumps({'status': 'pass', 'findings': []}))\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "初始")
    head = git(path, "rev-parse", "HEAD")
    yield path
    assert git(path, "rev-parse", "HEAD") == head, "模板仓库的 HEAD 被动过"
    assert git(path, "for-each-ref", "--format=%(refname)") == "refs/heads/main", "模板仓库多了分支"
    assert git(path, "status", "--porcelain") == "", "模板仓库工作区不干净"
    assert git(path, "worktree", "list", "--porcelain").count("worktree ") == 1, "模板仓库挂了工作树"


@pytest.fixture
def repo(tmp_path, repo_template):
    path = tmp_path / "repo"
    shutil.copytree(repo_template, path, symlinks=True)
    return path


@pytest.fixture
def fake_dsh(monkeypatch):
    path = HERE / "fake_dsh.py"
    monkeypatch.setenv("PULSELOOP_DSH", str(path))
    return path


@pytest.fixture
def write_loop(tmp_path):
    def write(loop, name="loop.json"):
        path = tmp_path / "loops" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(loop, ensure_ascii=False), encoding="utf-8")
        return path
    return write
