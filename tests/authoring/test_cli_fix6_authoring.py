"""cli-fix6（Q 线，audit6）在 authoring 层的回归：A-20 add 的节点层字段白名单。"""
import pytest

from pulseloop.authoring import catalog as C
from pulseloop.authoring import mutations as M
from pulseloop.interfaces import commands as K


def _fresh():
    return M.init("demo")["result"]


@pytest.mark.fast_contract
def test_a20_add_writes_infra_retries_at_node_level():
    """A-20：add notify n --message ok --infra-retries 0 成功，infra_retries 在节点层、不进 params。"""
    loop = _fresh()
    out = K.run(loop, "add notify n --message ok --infra-retries 0")
    assert out["ok"] and out["errors"] == [], out
    assert loop["nodes"]["n"] == {"kind": "notify", "infra_retries": 0, "params": {"message": "ok"}}
    assert M.validate(loop)["ok"]


@pytest.mark.fast_contract
def test_a20_add_then_set_path_unchanged():
    """A-20：先 add 再 set 的老路径照旧。"""
    loop = _fresh()
    assert K.run(loop, "add notify n --message ok")["ok"]
    assert K.run(loop, "set n.infra_retries 0")["ok"]
    assert loop["nodes"]["n"] == {"kind": "notify", "params": {"message": "ok"}, "infra_retries": 0}


@pytest.mark.fast_contract
def test_a20_every_common_node_field_lands_on_the_node():
    """A-20：目录 COMMON_FIELDS 列的每个通用节点字段，add 都写到节点层；未列的选项仍进 params。"""
    listed = {w.split("=")[0] for w in C.COMMON_FIELDS.split("；")[0].split()}
    assert listed <= M._NODE_FIELDS and listed <= set(K._NODE_FIELDS)
    loop = _fresh()
    out = K.run(loop, "add check c --provider tests --timeout-seconds 60 --idle-timeout-seconds 30 "
                      "--infra-retries 2 --retry from=c max=1 --join any --ends success --title 测试")
    assert out["ok"], out
    node = loop["nodes"]["c"]
    assert node["params"] == {"provider": "tests"}
    assert {k: node[k] for k in ("timeout_seconds", "idle_timeout_seconds", "infra_retries", "retry", "join", "ends",
                                 "title")} == {"timeout_seconds": 60, "idle_timeout_seconds": 30, "infra_retries": 2,
                                               "retry": {"from": "c", "max": 1}, "join": "any", "ends": "success",
                                               "title": "测试"}
    bad = K.run(loop, "add notify m --message ok --infra-retries many")
    assert not bad["ok"] and bad["errors"][0]["code"] == "BAD_VALUE" and "m" not in loop["nodes"]
