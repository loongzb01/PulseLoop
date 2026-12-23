"""创建记录缺失/变旧只提醒，不阻止合法 loop 运行。"""
import asyncio
import json

import pytest

from pulseloop.interfaces import commands
from pulseloop.services.common import CHANGED_AFTER_SAVE, digest
from pulseloop.services.run import RunOptions, run


@pytest.mark.integration
@pytest.mark.parametrize("record", ["missing", "valid", "stale", "unread", "malformed"])
def test_run_design_warning(record, repo, write_loop):
    loop = {}
    commands.run(loop, "init reviewed")
    assert commands.run(loop, "add gate review --mode human --prompt 确认")["ok"]
    path = write_loop(loop)
    if record != "missing":
        data = {"spec": {}, "loop_digest": digest(loop), "readback": record != "unread"}
        if record == "stale":
            data["loop_digest"] = "sha256:old"
        path.with_name(path.name + ".design.json").write_text("{" if record == "malformed" else json.dumps(data))
    # 键顺序和排版不影响规范摘要。
    path.write_text(json.dumps(loop, sort_keys=True, indent=4))
    out = asyncio.run(run(path, RunOptions(repo=repo)))
    assert out.status == "paused"
    # 走过回读但摘要对不上是"保存后被改过"，不是"没走过设计"
    assert out.warning == {"valid": None, "stale": CHANGED_AFTER_SAVE}.get(record, "这个 loop 没走过设计和回读")
