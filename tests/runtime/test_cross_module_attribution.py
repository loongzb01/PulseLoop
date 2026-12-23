"""跨模块/范围外测试失败归因单测（2026-12-17）：TestsProvider 识别范围外失败、归一化签名与 stop_retry 触发条件。"""
import asyncio
from dataclasses import replace
import sys

from pulseloop.runtime.nodes.base import run as run_node


def _failing_script(rel_file: str, lineno: int, elapsed: str) -> str:
    return (
        f"import sys; "
        f"sys.stderr.write('Traceback (most recent call last):\\n"
        f"  File \"{rel_file}\", line {lineno}, in test_recovery_refuses_a_change_during_the_second_closing_round\\n"
        f"    self.assertIsInstance(raised, RecoveryVerificationError)\\n"
        f"AssertionError: None is not an instance of RecoveryVerificationError\\n"
        f"----------------------------------------------------------------------\\n"
        f"Ran 16 tests in {elapsed}\\n\\nFAILED (failures=1)\\n'); "
        f"sys.exit(1)"
    )


def test_out_of_scope_failure_and_repeat_signature_stop_retry(context, repo):
    other_test = repo / "tests/training_snapshot/test_audit_round30_regressions.py"
    other_test.parent.mkdir(parents=True, exist_ok=True)
    other_test.write_text("# stub\n", encoding="utf-8")

    # 第 1 次：宽 boundary.write_paths=["."] 下，改的是 l01 模块，失败在 training_snapshot → 归因 out_of_scope，尚不立即停重试
    ctx1 = context(
        "check",
        {"provider": "tests", "args": {"argv": [sys.executable, "-c", _failing_script(str(other_test), 638, "0.634s")]}},
        inputs={"implement": {"changed_files": ["python/sample_project/l01/core.py", "tests/l01/test_core.py"]}},
    )
    ctx1 = replace(ctx1, loop={"boundary": {"write_paths": ["."]}, "nodes": {"implement": {"kind": "agent", "params": {}}}})
    res1, _ = asyncio.run(run_node(ctx1))
    assert res1["status"] == "ok"
    out1 = res1["output"]
    assert out1["status"] == "fail"
    assert out1["findings"][0]["code"] == "TEST_FAILED_OUT_OF_SCOPE"
    assert out1["findings"][0]["path"] == "tests/training_snapshot/test_audit_round30_regressions.py"
    assert out1["findings"][0]["line"] == 638
    attr1 = out1["data"]["attribution"]
    assert attr1["scope"] == "out_of_scope"
    assert attr1["repeated"] is False
    assert attr1["stop_retry"] is False

    # 第 2 次：耗时不同（0.773s vs 0.634s）但失败点一致 → signature 相同 → repeated=True 且 stop_retry=True
    ctx2 = context(
        "check",
        {"provider": "tests", "args": {"argv": [sys.executable, "-c", _failing_script(str(other_test), 638, "0.773s")]}},
        inputs={"implement": {"changed_files": ["python/sample_project/l01/core.py", "tests/l01/test_core.py"]}},
    )
    ctx2 = replace(
        ctx2,
        attempt=2,
        loop={"boundary": {"write_paths": ["."]}, "nodes": {"implement": {"kind": "agent", "params": {}}}},
        prior_attribution=attr1,
    )
    res2, _ = asyncio.run(run_node(ctx2))
    attr2 = res2["output"]["data"]["attribution"]
    assert attr2["signature"] == attr1["signature"]
    assert attr2["scope"] == "out_of_scope"
    assert attr2["repeated"] is True
    assert attr2["stop_retry"] is True


def test_narrowed_write_paths_stops_retry_on_first_out_of_scope_failure(context, repo):
    other_test = repo / "tests/training_snapshot/test_audit_round30_regressions.py"
    other_test.parent.mkdir(parents=True, exist_ok=True)
    other_test.write_text("# stub\n", encoding="utf-8")

    ctx = context(
        "check",
        {"provider": "tests", "args": {"argv": [sys.executable, "-c", _failing_script(str(other_test), 638, "0.500s")]}},
        inputs={"implement": {"changed_files": ["python/sample_project/l01/core.py"]}},
    )
    ctx = replace(
        ctx,
        loop={
            "boundary": {"write_paths": ["python/sample_project/l01/", "tests/l01/"]},
            "nodes": {"implement": {"kind": "agent", "params": {}}},
        },
    )
    res, _ = asyncio.run(run_node(ctx))
    attr = res["output"]["data"]["attribution"]
    assert attr["scope"] == "out_of_scope"
    assert attr["outside_write_paths"] is True
    assert attr["stop_retry"] is True


def test_in_scope_failure_keeps_normal_retry(context, repo):
    own_test = repo / "tests/l01/test_core.py"
    own_test.parent.mkdir(parents=True, exist_ok=True)
    own_test.write_text("# stub\n", encoding="utf-8")

    ctx = context(
        "check",
        {"provider": "tests", "args": {"argv": [sys.executable, "-c", _failing_script(str(own_test), 42, "0.120s")]}},
        inputs={"implement": {"changed_files": ["python/sample_project/l01/core.py"]}},
    )
    ctx = replace(ctx, loop={"boundary": {"write_paths": ["."]}, "nodes": {"implement": {"kind": "agent", "params": {}}}})
    res, _ = asyncio.run(run_node(ctx))
    assert res["output"]["findings"][0]["code"] == "TEST_FAILED"
    attr = res["output"]["data"]["attribution"]
    assert attr["scope"] == "in_scope"
    assert attr["stop_retry"] is False
