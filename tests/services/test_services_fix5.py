"""第五轮审计 services 线（Q1–Q6）的直接回归：运行器只把回答校验失败报成 BAD_ANSWER（Q1）；spawn 起不来时删回本次新建的、
原来就在的不动、报真实原因（Q2）；gc 按与 runtime 后端同一口径找 kimi/opencode/commandcode 的隔离家目录（Q3）；
drive 的未预期异常落 run_finished 后走 conclude 收尾、原样抛出（Q4）；死代码与重复定义只留一份（Q5）；
restart from best 在模拟与真跑里选中同一轮（Q6）。HOME 一律隔离，零真实模型调用。"""
import asyncio
import io
import json
import os
import sys
import tomllib
from datetime import timedelta
from importlib.metadata import EntryPoint
from pathlib import Path
from types import SimpleNamespace

import pytest

from pulseloop.interfaces import cli as C
from pulseloop.kernel import ledger as kernel_ledger
from pulseloop.runtime.backends import commandcode as cc_backend, kimi as kimi_backend, opencode as oc_backend
from pulseloop.services import detach, executor_run, executors, gc as gc_mod
from pulseloop.services.common import Hooks
from pulseloop.services.resume import AnswerError, resume
from pulseloop.services.rounds import Rounds, best_round
from pulseloop.services.run import Runner, RunOptions, run
from pulseloop.services.simulate import simulate
from tests.services.services_helpers import EMIT, ROOT, git, read_events
from tests.services.test_gc_services import NOW, by_path, collect, make_run, snapshot

pytestmark = pytest.mark.integration


def tree(root: Path) -> dict:
    """目录树快照：相对路径 → 文件内容（目录为 None），不含 .git。"""
    return {str(p.relative_to(root)): (None if p.is_dir() else p.read_bytes())
            for p in sorted(root.rglob("*")) if ".git" not in p.relative_to(root).parts}


# ---- Q1 ----

def _runner_main(monkeypatch, capsys, tmp_path, request, raised):
    async def execute(_request):
        raise raised
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(detach, "_execute", execute)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    return capsys


def _outcomes(text: str) -> list[dict]:
    return [json.loads(line[len(detach.OUTCOME):]) for line in text.splitlines() if line.startswith(detach.OUTCOME)]


@pytest.mark.parametrize("op", ["run", "resume"])
def test_q1_runner_internal_value_error_is_not_bad_answer(monkeypatch, capsys, tmp_path, op):
    """Q1：运行器内部抛的普通 ValueError 不再被包成 BAD_ANSWER：完整 traceback 进 stderr（即 runner.log），
    再写一条 EXCEPTION 结果行，message 以"异常类型名: 消息"开头。"""
    request = {"op": "run", "loop": "l.json", "repo": str(tmp_path), "run_root": str(tmp_path), "run_id": "r1"} \
        if op == "run" else {"op": "resume", "run_dir": str(tmp_path), "answer": None}
    _runner_main(monkeypatch, capsys, tmp_path, request, ValueError("x"))
    detach.main()
    captured = capsys.readouterr()
    assert captured.out.startswith(detach.LOCKED)
    [line] = _outcomes(captured.out)
    assert line["status"] == "invalid" and line["pid"] == os.getpid()
    [e] = line["errors"]
    assert e["code"] == "EXCEPTION" and e["code"] != "BAD_ANSWER" and e["message"].startswith("ValueError: x")
    assert "Traceback (most recent call last)" in captured.err and captured.err.rstrip().endswith("ValueError: x")


# 子进程里注入：运行器的 services.run.run 换成抛 ValueError（sitecustomize 在解释器启动时加载，只在设了变量时生效）
INJECT = """import os
if os.environ.get("PULSELOOP_TEST_Q1_INJECT") == "1":
    import pulseloop.services.run as _run

    async def _boom(*args, **kwargs):
        raise ValueError("q1-injected internal error")
    _run.run = _boom
"""


def test_q1_cli_and_mcp_relay_runner_exception_type(tmp_path, repo, monkeypatch, capsys):
    """Q1 端到端：真子进程运行器在写任何事件之前抛内部 ValueError（运行目录随后被 discard_if_unused 回收，runner.log 也没了），
    CLI run --detach 与 MCP run 给用户的 error 都是 EXCEPTION、message 带 ValueError，不是 BAD_ANSWER。"""
    inject = tmp_path / "inject"
    inject.mkdir()
    (inject / "sitecustomize.py").write_text(INJECT, encoding="utf-8")
    monkeypatch.setenv("PULSELOOP_TEST_Q1_INJECT", "1")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(inject), *filter(None, [os.environ.get("PYTHONPATH")])]))
    path = _q4_loop(tmp_path)

    code = C.main(["run", "--loop", str(path), "--repo", str(repo), "--run-id", "r1", "--detach"])
    [e] = json.loads(capsys.readouterr().out)["errors"]
    assert code != 0 and e["code"] == "EXCEPTION" and e["code"] != "BAD_ANSWER"
    assert e["message"] == "ValueError: q1-injected internal error"

    from mcp.shared.memory import create_connected_server_and_client_session
    from pulseloop.interfaces.mcp import create_server
    # services 的 autouse 夹具只认按名字找插件；MCP 组目录时按组列全部，这里同一份 pyproject 登记补上"按组列"
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]

    def discover(*, group, name=None):
        found = config.get(group, {})
        return [EntryPoint(name=n, value=v, group=group) for n, v in found.items() if name is None or n == name]
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", discover)

    async def mcp_run():
        async with create_connected_server_and_client_session(create_server()) as session:
            reply = await session.call_tool("run", {"loop": str(path), "repo": str(repo), "run_id": "r2", "wait": 20})
            return json.loads(reply.content[0].text)
    got = asyncio.run(mcp_run())
    [e] = got["errors"]
    assert got["ok"] is False and e["code"] == "EXCEPTION" and "ValueError" in e["message"]
    assert e["message"] == "ValueError: q1-injected internal error"


def test_q1_answer_error_is_bad_answer(monkeypatch, capsys, tmp_path):
    """Q1：回答校验失败（AnswerError，ValueError 的子类）仍映射成 BAD_ANSWER 结果行。"""
    request = {"op": "resume", "run_dir": str(tmp_path), "answer": {"action": "bogus", "by": "t"}}
    _runner_main(monkeypatch, capsys, tmp_path, request, AnswerError("当前没有暂停，不能 bogus"))
    assert detach.main() == 0
    [line] = _outcomes(capsys.readouterr().out)
    assert line["status"] == "invalid" and line["errors"][0]["code"] == "BAD_ANSWER"
    assert line["errors"][0]["message"] == "当前没有暂停，不能 bogus" and line["pid"] == os.getpid()


def test_q1_answer_validation_raises_answer_error():
    """Q1：resume 的回答校验抛的是 AnswerError（_answer 收成 BAD_ANSWER Outcome，派生运行器也只认它）。"""
    from pulseloop.services.resume import _check_answer
    assert issubclass(AnswerError, ValueError)
    for pause, answer in ((None, {"action": "approve", "by": "t"}), (None, {"action": "note"}),
                          ({"reason": "plan_review", "options": [{"action": "approve"}]}, {"action": "reject", "by": "t"})):
        with pytest.raises(AnswerError):
            _check_answer(pause, answer)


# ---- Q2 ----

def _spawn_run(top: Path):
    root = top / "repo" / ".pulseloop"
    run_dir = root / "runs" / "demo" / "r1"
    return root, run_dir, lambda: detach.spawn(run_dir, {"op": "run", "loop": "l.json", "repo": str(top / "repo"),
                                                         "run_root": str(root), "run_id": "r1"})


def test_q2_popen_failure_restores_tree_and_reports_cause(tmp_path, monkeypatch):
    """Q2：Popen 抛 OSError 时，本次新建的运行根、runs/<loop>/<id>、.gitignore、runner.log（含 CLAIM 行）全部删回，
    目录树回到调用前；抛 SpawnError（OSError 子类），message 带阶段、解释器路径与原异常类型，__cause__ 是原异常。"""
    (tmp_path / "repo").mkdir()
    _, run_dir, go = _spawn_run(tmp_path)
    before = tree(tmp_path)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    with pytest.raises(detach.SpawnError) as caught:
        go()
    assert tree(tmp_path) == before == {"repo": None}
    err = caught.value
    assert isinstance(err, OSError) and isinstance(err.__cause__, FileNotFoundError)
    assert err.stage == "process" and err.path == tmp_path / "no-such-python"
    assert str(err).startswith(f"起运行器子进程失败（{tmp_path / 'no-such-python'}）：FileNotFoundError: ")
    assert "能否执行" in err.hint and not run_dir.exists()


def test_q2_popen_failure_keeps_preexisting_run_dir_contents(tmp_path, monkeypatch):
    """Q2：运行目录原来就在且有别的文件、运行根已有 .gitignore：这些原样保留，只删本次新建的 runner.log。"""
    root, run_dir, go = _spawn_run(tmp_path)
    run_dir.mkdir(parents=True)
    (run_dir / "keep.txt").write_text("别动", encoding="utf-8")
    (root / ".gitignore").write_text("*\n")
    before = tree(tmp_path)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    with pytest.raises(detach.SpawnError):
        go()
    assert tree(tmp_path) == before
    assert (run_dir / "keep.txt").read_text(encoding="utf-8") == "别动"


def test_q2_popen_failure_with_preexisting_root_removes_only_new_gitignore(tmp_path, monkeypatch):
    """Q2：运行根原来就在（里面有别的文件）但没有 .gitignore：本次写的 .gitignore 与新建的 runs/ 都删回，别的文件不动。"""
    root, _, go = _spawn_run(tmp_path)
    root.mkdir(parents=True)
    (root / "other.txt").write_text("x")
    before = tree(tmp_path)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    with pytest.raises(detach.SpawnError):
        go()
    assert tree(tmp_path) == before


def test_q2_preexisting_runner_log_is_not_truncated(tmp_path, monkeypatch):
    """Q2：runner.log 原来就在（共用的追加式日志）：不删也不截，原有内容原样在前；本次追加的认领行留着，
    它没有对应的结果行，不会被之后的 discard_if_unused 误认（那里只看自己 offset 之后的 CLAIM 行）。"""
    root, run_dir, go = _spawn_run(tmp_path)
    run_dir.mkdir(parents=True)
    (root / ".gitignore").write_text("*\n")
    (run_dir / detach.RUNNER_LOG).write_bytes(b"old runner line\n")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    with pytest.raises(detach.SpawnError):
        go()
    text = (run_dir / detach.RUNNER_LOG).read_text(encoding="utf-8").splitlines()
    assert text[0] == "old runner line" and text[2].startswith(detach.CLAIM) and len(text) == 3
    assert sorted(p.name for p in run_dir.iterdir()) == [detach.RUNNER_LOG]


def test_q2_unwritable_runner_log_reports_log_stage(tmp_path):
    """Q2：runner.log 是目录（写不了）：stage=log，hint 点名 runner.log；原来就在的目录不动。"""
    root, run_dir, go = _spawn_run(tmp_path)
    (run_dir / detach.RUNNER_LOG).mkdir(parents=True)
    (root / ".gitignore").write_text("*\n")
    before = tree(tmp_path)
    with pytest.raises(detach.SpawnError) as caught:
        go()
    assert caught.value.stage == "log" and isinstance(caught.value.__cause__, IsADirectoryError)
    assert str(run_dir / detach.RUNNER_LOG) in caught.value.hint and tree(tmp_path) == before


def test_q2_cli_run_detach_relays_real_cause(tmp_path, repo, monkeypatch, capsys):
    """Q2：CLI run --detach 起不来时如实转述原因（不再一律说"runner.log 写不了"），仓库里不留 .pulseloop/。"""
    loop = {"schema": "pulseloop.loop/2", "name": "q2", "edges": [],
            "nodes": {"step": {"kind": "program", "timeout_seconds": 30,
                               "params": {"argv": ["python3", EMIT], "args": {"outputs": [{"ok": 1}]}}}}}
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop), encoding="utf-8")
    before = tree(repo)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    code = C.main(["run", "--loop", str(path), "--repo", str(repo), "--run-id", "r1", "--detach"])
    out = json.loads(capsys.readouterr().out)
    [e] = out["errors"]
    assert code != 0 and e["code"] == "RUNNER_NOT_STARTED"
    assert e["message"].startswith(f"运行器没起来：起运行器子进程失败（{tmp_path / 'no-such-python'}）：FileNotFoundError")
    assert "写不了" not in e["message"] and "Python 解释器" in e["hint"]
    assert tree(repo) == before and not (repo / ".pulseloop").exists()


# ---- Q3 ----

@pytest.fixture
def home(tmp_path, monkeypatch):
    p = tmp_path / "home"
    p.mkdir()
    monkeypatch.setenv("HOME", str(p))
    for name in ("PULSELOOP_KIMI_HOME", "PULSELOOP_OPENCODE_HOME", "PULSELOOP_COMMANDCODE_HOME"):
        monkeypatch.delenv(name, raising=False)
    return p


def _session(container: Path, sid: str, owner: Path, name: str, age=90) -> Path:
    path = container / sid
    path.mkdir(parents=True)
    (path / name).write_text(json.dumps({"session_id": sid, "cwd": str(owner / "workspace")}) + "\n")
    ts = (NOW - timedelta(days=age)).timestamp()
    for p in (path / name, path):
        os.utime(p, (ts, ts))
    return path


def test_q3_gc_finds_sessions_under_custom_kimi_and_opencode_home(repo, home, tmp_path, monkeypatch):
    """Q3：设了 PULSELOOP_KIMI_HOME / PULSELOOP_OPENCODE_HOME 时，gc 在自定义家目录里找到过期无引用的会话并列入删除；
    与 commandcode 同口径（test_gc_commandcode 钉住）：设了变量就只认它，默认位置不再扫。dry-run 一个字节都不动。"""
    kimi_home, oc_home = tmp_path / "custom-kimi", tmp_path / "custom-opencode"
    monkeypatch.setenv("PULSELOOP_KIMI_HOME", str(kimi_home))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(oc_home))
    old = make_run(repo, "old")
    kimi = _session(kimi_home / ".kimi-code" / "sessions" / "wd", "k-orphan", old, "wire.jsonl")
    oc = _session(oc_home / "sessions", "o-orphan", old, "export.json")
    default = _session(home / ".pulseloop" / "kimi" / ".kimi-code" / "sessions" / "wd", "k-default", old, "wire.jsonl")
    before = snapshot(tmp_path)
    plan = by_path(collect(repo))
    assert snapshot(tmp_path) == before
    assert plan[str(kimi)]["action"] == "delete" and plan[str(kimi)]["kind"] == "session"
    assert plan[str(oc)]["action"] == "delete" and plan[str(oc)]["kind"] == "session"
    assert str(default) not in plan
    applied = by_path(collect(repo, apply=True))
    assert applied[str(kimi)]["action"] == applied[str(oc)]["action"] == "deleted"
    assert not kimi.exists() and not oc.exists() and default.exists()


def test_q3_default_location_unchanged_without_env(repo, home):
    """Q3：没设变量时仍在 ~/.pulseloop/<后端> 下找（默认行为不变）。"""
    old = make_run(repo, "old")
    kimi = _session(home / ".pulseloop" / "kimi" / ".kimi-code" / "sessions" / "wd", "k-orphan", old, "wire.jsonl")
    oc = _session(home / ".pulseloop" / "opencode" / "sessions", "o-orphan", old, "export.json")
    plan = by_path(collect(repo))
    assert plan[str(kimi)]["action"] == plan[str(oc)]["action"] == "delete"


@pytest.mark.parametrize("backend,module", [("kimi", kimi_backend), ("opencode", oc_backend), ("commandcode", cc_backend)])
@pytest.mark.parametrize("custom", [None, "custom-home", "rel/custom"])
def test_q3_backend_home_matches_runtime_resolution(home, tmp_path, monkeypatch, backend, module, custom):
    """Q3/T5：后端 _home 和 gc 实际调用同一个纯函数，后端建目录、gc 只取路径。"""
    from pulseloop.runtime.backends import base
    monkeypatch.chdir(tmp_path)
    if custom is not None:
        monkeypatch.setenv('PULSELOOP_' + backend.upper() + '_HOME', str(tmp_path / custom) if custom == "custom-home" else custom)
    original = base.backend_home
    called = []
    def traced(name, env, host_env, cwd):
        result = original(name, env, host_env, cwd)
        called.append((name, result))
        return result
    monkeypatch.setattr(base, 'backend_home', traced)
    expected = module._home({"HOME": str(home)})
    assert called == [(backend, expected)]
    called.clear()
    gc_mod._sessions(home)
    assert [name for name, _ in called] == ['commandcode', 'kimi', 'opencode']
    assert (backend, expected) in called


# ---- Q4 ----

def _q4_loop(tmp_path: Path) -> Path:
    loop = {"schema": "pulseloop.loop/2", "name": "q4", "edges": [],
            "nodes": {"step": {"kind": "program", "timeout_seconds": 30,
                               "params": {"argv": ["python3", EMIT], "args": {"outputs": [{"ok": 1}]}}}}}
    path = tmp_path / "loop.json"
    path.write_text(json.dumps(loop), encoding="utf-8")
    return path


@pytest.mark.parametrize("cleanup", [True, False])
def test_q4_unexpected_exception_after_dispatch_concludes_then_reraises(tmp_path, repo, monkeypatch, cleanup):
    """Q4：节点派发之后的内部异常：日志末条 run_finished(failure, unrecoverable)；异常类型与消息原样抛出；
    cleanup=True 时工作树与本 run 的 pl/ 分支已清（与其它定局同一出口 conclude），cleanup=False 时都在。"""
    dispatched = []

    async def boom(self, info, result):
        dispatched.append(info[1])
        raise LookupError("注入：派发之后的内部错误")
    monkeypatch.setattr(Runner, "_finish_node", boom)
    with pytest.raises(LookupError) as caught:
        asyncio.run(run(_q4_loop(tmp_path), RunOptions(repo=repo, run_root=tmp_path / "rr", run_id="r1", cleanup=cleanup)))
    assert type(caught.value) is LookupError and str(caught.value) == "注入：派发之后的内部错误"
    assert dispatched == ["step"]
    run_dir = tmp_path / "rr" / "runs" / "q4" / "r1"
    last = read_events(run_dir)[-1]
    assert last["type"] == "run_finished"
    assert (last["payload"]["status"], last["payload"]["stop_reason"]) == ("failure", "unrecoverable")
    assert last["payload"]["reason"] == "LookupError: 注入：派发之后的内部错误"
    branches = git(repo, "branch", "--list", "pl/*", "--format=%(refname:short)").split()
    if cleanup:
        assert not (run_dir / "workspace").exists() and branches == []
        assert len(git(repo, "worktree", "list").splitlines()) == 1
    else:
        assert (run_dir / "workspace").is_dir() and branches == ["pl/q4/r1"]


def test_q4_cleanup_failure_does_not_mask_original_exception(tmp_path, repo, monkeypatch):
    """Q4：收尾（conclude 里的 cleanup）自己出错也不盖住原异常。"""
    async def boom(self, info, result):
        raise LookupError("原异常")

    async def broken_cleanup(self):
        raise OSError("清理坏了")
    monkeypatch.setattr(Runner, "_finish_node", boom)
    monkeypatch.setattr(Runner, "cleanup", broken_cleanup)
    with pytest.raises(LookupError, match="^原异常$"):
        asyncio.run(run(_q4_loop(tmp_path), RunOptions(repo=repo, run_root=tmp_path / "rr", run_id="r1", cleanup=True)))
    assert read_events(tmp_path / "rr" / "runs" / "q4" / "r1")[-1]["type"] == "run_finished"


# ---- Q5 ----

def test_q5_single_definitions():
    """Q5：账本 schema 名只在 kernel.ledger 定义一份；登录检查与探测共用一份宿主变量白名单；死常量已删。"""
    assert executors.LEDGER_SCHEMA is kernel_ledger.SCHEMA and executor_run.LEDGER_SCHEMA is kernel_ledger.SCHEMA
    assert executors.probe_env is executor_run.probe_env
    for name in ("CHECK_ENV", "_check_env"):
        assert not hasattr(executors, name)
    for name in ("POOL_HINT", "_probe_env", "timezone"):
        assert not hasattr(executor_run, name)


def test_q5_probe_env_whitelist(monkeypatch):
    """Q5：合并后的白名单行为不变：只带 HOME、DEEPSEEK_API_KEY、COMMAND_CODE_API_KEY 里有值的。"""
    monkeypatch.setenv("HOME", "/h")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    monkeypatch.setenv("COMMAND_CODE_API_KEY", "")
    monkeypatch.setenv("OTHER_SECRET", "s")
    assert executor_run.probe_env() == {"HOME": "/h", "DEEPSEEK_API_KEY": "k"}


# ---- Q6 ----

SCORES = [9, 5, 1]   # 三轮接纳、指标先好后差：最优是第 1 轮，最近接纳的是第 3 轮


# 真跑用的假程序：第 n 次调用把第 n 个分数写进工作树的 score.txt 再吐出来，每轮接纳的提交因此各不相同（计数在工作树外）
WRITE_SCORE = """import json, pathlib, sys
params = json.load(sys.stdin)["params"]
counter = pathlib.Path(params["counter"])
n = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(n + 1))
value = params["scores"][min(n, len(params["scores"]) - 1)]
pathlib.Path("score.txt").write_text(str(value))
print(json.dumps({"score": value}))
"""


def _q6_loop(tmp_path: Path | None = None) -> dict:
    if tmp_path is None:   # simulate 不跑程序
        argv, args = ["python3", EMIT], {"outputs": [{"score": SCORES[0]}]}
    else:
        script = tmp_path / "write_score.py"
        script.write_text(WRITE_SCORE, encoding="utf-8")
        argv, args = ["python3", str(script)], {"scores": SCORES, "counter": str(tmp_path / "counter")}
    return {"schema": "pulseloop.loop/2", "name": "q6",
            "nodes": {"step": {"kind": "program", "timeout_seconds": 30,
                               "params": {"argv": argv, "args": args,
                                          "output_schema": {"type": "object", "required": ["score"]}}},
                      "ok": {"kind": "gate"}},
            "edges": [{"from": "step", "to": "ok"}],
            "iteration": {"max_rounds": 4, "review_every": 3, "metrics": [{"name": "score", "from": "step.score"}]}}


class _PerRound(dict):
    """simulate 的 outputs 按尝试号取值；这里每取一次给下一轮的值（每轮 step 只跑一次），模拟逐轮变化的指标。"""

    def __init__(self, values):
        super().__init__(step=None)
        self._values = list(values)

    def __getitem__(self, key):
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]


def _restart_round(events) -> int:
    """restart 新建支线时取的起点 commit 属于哪一轮。"""
    created = next(e for e in events if e["type"] == "branch_created")
    commits: dict = {}
    for e in events:
        if e["type"] == "round_finished" and e["payload"]["accepted"]:
            commits.setdefault(e["payload"]["commit"], e["round"])
    return commits[created["payload"]["commit"]]


def test_q6_best_round_pure_function():
    """Q6：在已接纳的轮里选最优：按第一个指标（goal 缺省 max，min 反向，同值取后者）；没指标取最近接纳；一轮没接纳 None。"""
    rounds = [{"round": i + 1, "accepted": True, "commit": f"c{i + 1}", "metrics": {"score": v}} for i, v in enumerate(SCORES)]
    rounds.append({"round": 4, "accepted": False, "commit": None, "metrics": {"score": 99}})
    metric = {"iteration": {"metrics": [{"name": "score"}]}}
    assert best_round(metric, rounds)["round"] == 1
    assert best_round({"iteration": {"metrics": [{"name": "score", "goal": "min"}]}}, rounds)["round"] == 3
    assert best_round({}, rounds)["round"] == 3
    tie = [{**r, "metrics": {"score": 1}} for r in rounds[:3]]
    assert best_round(metric, tie)["round"] == 3
    assert best_round(metric, [{"round": 1, "accepted": False, "commit": None, "metrics": None}]) is None


def test_q6_simulate_and_real_run_restart_from_same_best_round(tmp_path, repo):
    """Q6：三轮接纳、指标先好后差，第 3 轮后人选 restart（from best）：模拟与真跑的新支线都从第 1 轮的提交出发。
    真跑的 _best_commit 在模拟的末态上也选中同一轮。"""
    seen = []
    sim = asyncio.run(simulate(_q6_loop(), answer="restart", rounds=None, outputs=_PerRound({"score": v} for v in SCORES),
                               hooks=Hooks(on_event=lambda e, s: seen.append((e, s)))))
    sim_events = [e for e, _ in seen]
    assert sim.status == "success" and _restart_round(sim_events) == 1
    final = seen[-1][1]
    picked = Rounds._best_commit(SimpleNamespace(state=final, loop=_q6_loop()))
    assert {r["commit"]: r["round"] for r in final.rounds if r["accepted"]}[picked] == 1

    path = tmp_path / "loop.json"
    path.write_text(json.dumps(_q6_loop(tmp_path)), encoding="utf-8")
    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path / "rr", run_id="r1")))
    assert out.status == "paused" and out.pause["reason"] == "plan_review"
    out = asyncio.run(resume(out.run_dir, {"action": "restart", "by": "t", "restart_from": "best",
                                           "pause_seq": out.pause["seq"]}))
    real_events = read_events(out.run_dir)
    assert out.status == "success" and _restart_round(real_events) == 1
    assert [e["payload"]["metrics"]["score"] for e in real_events if e["type"] == "round_finished"][:3] == SCORES
    created = next(e for e in real_events if e["type"] == "branch_created")
    assert git(repo, "show", f"{created['payload']['commit']}:score.txt") == str(SCORES[0])
