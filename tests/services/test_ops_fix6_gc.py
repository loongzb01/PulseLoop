"""N 线 ops-fix6（第六轮）D-06：gc 的 pl/ 分支归属（裁定 17）。真实 git 与文件夹具，HOME 隔离。"""
import pytest

from pulseloop.services.gc import Run, _log_refs
from tests.services.services_helpers import git
from tests.services.test_gc_services import by_path, collect, home, make_run  # noqa: F401

pytestmark = pytest.mark.integration


def test_d06_branches_not_derivable_from_any_run_log_are_kept_even_if_merged(repo, home):
    """D-06：对不上任何运行日志的 pl/ 分支（用户自起的 pl/notes/me、只与运行名共享前缀的 pl/change/a-user）
    即使已并入 main 也保留，理由是"无法确认归属"；运行真正留下、已并入目标的 pl/change/a 仍删；--apply 后两条用户引用还在。"""
    make_run(repo, "a")
    for name in ("pl/change/a", "pl/change/a-user", "pl/notes/me"):
        git(repo, "branch", name)
    dry = by_path(collect(repo, keep=0))
    for name in ("pl/change/a-user", "pl/notes/me"):
        assert dry[name]["action"] == "keep" and "无法确认归属" in dry[name]["reason"], dry[name]
    assert dry["pl/change/a"]["action"] == "delete", dry["pl/change/a"]
    applied = by_path(collect(repo, keep=0, apply=True))
    assert applied["pl/change/a"]["action"] == "deleted"
    assert {applied[n]["action"] for n in ("pl/change/a-user", "pl/notes/me")} == {"keep"}
    heads = git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert "pl/change/a-user" in heads and "pl/notes/me" in heads and "pl/change/a" not in heads


def test_d06_unmerged_unknown_branch_is_kept_not_manual(repo, home):
    """D-06：对不上运行的分支即使没并入目标，也是 keep/无法确认归属，不再按分支名猜 loop 给"重跑"命令。"""
    make_run(repo, "a")
    git(repo, "switch", "-q", "-c", "pl/other/x")
    (repo / "x.txt").write_text("x")
    git(repo, "add", "x.txt")
    git(repo, "commit", "-q", "-m", "x")
    git(repo, "switch", "-q", "main")
    item = by_path(collect(repo, keep=0))["pl/other/x"]
    assert item["action"] == "keep" and "无法确认归属" in item["reason"] and "pulseloop run" not in item["reason"]


def test_d06_log_refs_follow_runner_branch_naming():
    """D-06：可清理的完整引用名 = Runner.git_branch 对日志里出现过的每条支线：main → pl/<loop>/<run_id>，其余加 -<支线>。"""
    events = [{"run_id": "r7", "branch": "main"}, {"run_id": "r7", "branch": "b2"}, {"run_id": "r7", "branch": "main"}]
    r = Run(path=None, loop={"name": "change"}, events=events)
    assert _log_refs(r) == {"pl/change/r7", "pl/change/r7-b2"}
    assert _log_refs(Run(path=None, loop={"name": "change"}, events=[])) == set()   # 日志读不全推不出名字
