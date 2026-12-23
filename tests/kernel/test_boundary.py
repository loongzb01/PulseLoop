"""boundary.py：最长前缀、同长 forbid 赢、forbid 回滚、agent 范围、argv 允许/禁止、network、策略。"""
import pytest

from tests.kernel.kernel_helpers import example
from pulseloop.kernel import boundary as B
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

BD = {"write_paths": ["src/", "tests/", "secrets/public.txt", "docs/api"], "forbid_paths": ["secrets/", "src/gen", "docs/api"],
      "commands": {"allow": ["python3", "pytest"], "forbid": ["git push", "rm -rf"]}, "network": False}


@pytest.mark.parametrize("path,want", [
    ("src/a.py", None),
    ("srcx/a.py", ("write_paths", "flagged")),           # 按分量匹配，不是字符串前缀
    ("secrets/key.pem", ("forbid_paths", "reverted")),
    ("secrets/public.txt", None),                        # 更长的 write 前缀开例外
    ("src/gen/x.py", ("forbid_paths", "reverted")),      # 更长的 forbid 前缀赢
    ("docs/api/x.md", ("forbid_paths", "reverted")),     # 同长 forbid 赢
    ("README.md", ("write_paths", "flagged")),
    ("./src/b.py", None),
])
def test_check_paths(path, want):
    got = B.check_paths(BD, [path])
    assert ([(v["rule"], v["action"]) for v in got] or [None]) == [want]
    for v in got:
        assert v["path"] == path


def test_no_write_paths_means_only_forbid_counts():
    bd = {"forbid_paths": [".agent/"]}
    assert B.check_paths(bd, ["anything/x", ".agent/c.yaml"]) == [
        {"rule": "forbid_paths", "path": ".agent/c.yaml", "action": "reverted"}]


def test_agent_write_paths_narrow_the_scope():
    got = B.check_paths(BD, ["src/a.py", "tests/t.py", "secrets/k"], agent_write_paths=["src/"])
    assert [(v["path"], v["rule"], v["action"]) for v in got] == [
        ("tests/t.py", "write_paths", "flagged"), ("secrets/k", "forbid_paths", "reverted")]
    assert B.reverted_paths(got) == ["secrets/k"]


@pytest.mark.parametrize("argv,commands", [
    (["python3", "x.py"], []), (["/usr/bin/python3", "x.py"], ["/usr/bin/python3"]), (["bash", "-c", "ls"], ["bash"]),
    (["/tmp/evil/python3", "x.py"], ["/tmp/evil/python3"]),   # basename 绕过被拒：逐字相等才放行
    (["python3", "-c", "import os; os.system('rm -rf /')"], ["rm -rf"]),
    (["sh", "-c", "git push origin"], ["sh", "git push"]),
])
def test_check_argv(argv, commands):
    assert [v["command"] for v in B.check_argv(BD, argv)] == commands
    assert all(v["rule"] == "commands" and v["action"] == "flagged" for v in B.check_argv(BD, argv))


def test_check_argv_without_allow_list():
    assert B.check_argv({"commands": {"forbid": ["curl"]}}, ["anything"]) == []
    assert B.check_argv({}, ["curl", "x"]) == []


def test_network_and_policy():
    assert B.check_network(BD, True) == {"rule": "network", "action": "flagged"}
    assert B.check_network(BD, False) is None
    assert B.check_network({}, True) is None             # boundary.network 默认 true
    assert B.resolve_policy({}) == "ask"
    assert B.resolve_policy(example("loop_coding.json")["boundary"]) == "ask"
    assert B.resolve_policy({"on_violation": "revert"}) == "revert"


def test_violations_fit_the_event_payload():
    vs = B.check_paths(BD, ["README.md", "secrets/x"]) + B.check_argv(BD, ["bash"]) + [B.check_network(BD, True)]
    payload = {"diff_digest": "sha256:" + "0" * 64, "violations": vs}
    assert types.validate("event#/$defs/p_violation", payload) == []


def test_dot_is_the_workspace_root():
    """审计 8："." 和 "" 是长度 0 的前缀，匹配所有路径。"""
    assert [v["action"] for v in B.check_paths({"forbid_paths": ["."]}, ["a.py", "src/b.py"])] == ["reverted"] * 2
    bd = {"forbid_paths": ["."], "write_paths": ["src"]}
    assert B.check_paths(bd, ["src/a.py", "README.md"]) == [
        {"rule": "forbid_paths", "path": "README.md", "action": "reverted"}]        # 更长的 write 开例外
    assert B.check_paths({"write_paths": ["."]}, ["any/where.txt"]) == []
    assert B.check_paths({"write_paths": ["."], "forbid_paths": ["./"]}, ["x"])[0]["action"] == "reverted"  # 同长 forbid 赢
