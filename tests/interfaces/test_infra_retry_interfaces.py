"""用户 change 设计记录只读副本：重编译完成迁移，回读使用新话术。"""
import asyncio
import json
from pathlib import Path

from evals.run_eval import FIXTURES, catalog_for
from pulseloop.interfaces import creation
from pulseloop.kernel.events import digest
from pulseloop.services.explain import explain

ROOT = Path(__file__).resolve().parents[2]


def test_change_design_recompiles_to_infra_retry_and_new_explain():
    saved = json.loads((ROOT / "tests/fixtures/change/change.json.design.json").read_text(encoding="utf-8"))
    loop, record, errors = creation.recompile(saved, "change", catalog_for(FIXTURES / "coding_loop"), ROOT)
    assert errors == []
    assert loop["nodes"]["implement"]["infra_retries"] == 1
    assert "retry" not in loop["nodes"]["implement"]
    for node in ("ci", "review"):
        assert loop["nodes"][node]["infra_retries"] == 1
        assert loop["nodes"][node]["retry"] == {"from": "implement", "max": 3, **(
            {"when": {"field": "verdict", "equals": "block"}} if node == "review" else {})}
    assert record["loop_digest"] == digest(loop) and record["readback"] is True

    text = "\n".join(asyncio.run(explain(loop)).data["lines"])
    for cond in ("status=fail", "verdict=block"):   # M10/M11：不写总尝试数，原地重跑不占业务重试
        assert (f"判 {cond} 时回到 implement 重做，最多重试 3 次（若 implement 本轮被跳过则不重试、直接按失败处理）"
                "；它自己后端或输出出错则原地重跑 1 次（不占上面的重试次数，也不回到 implement）") in text
