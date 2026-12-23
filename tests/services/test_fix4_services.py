"""fix4：真实服务收尾、模板上下文与模拟样本校验。"""
import asyncio
import json
import sys

import pytest

from pulseloop.services.common import Hooks
from pulseloop.services.run import run, RunOptions
from pulseloop.services.resume import resume
from pulseloop.services.simulate import simulate
from tests.services.services_helpers import read_events


def definition(node):
    return {"schema": "pulseloop.loop/2", "name": "fix4", "nodes": {"work": node}, "edges": []}


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["gate", "check", "program"])
def test_ordinary_failure_finishes_round_without_ended_by(tmp_path, repo, write_loop, kind):
    node = {"kind": "gate", "params": {"mode": "human"}} if kind == "gate" else {
        "kind": kind, "timeout_seconds": 5, "params": {"argv": [sys.executable, "-c", "raise SystemExit(7)"]}}
    if kind == "check":
        node["params"] = {"provider": "script", "args": {"argv": [sys.executable, "-c", "print(" + repr(json.dumps({"status": "fail", "findings": []})) + ")"]}}
    path = write_loop(definition(node))
    out = asyncio.run(run(path, RunOptions(repo=repo, run_root=tmp_path/"runs", run_id="r")))
    if kind == "gate":
        assert out.status == "paused"
        out = asyncio.run(resume(out.run_dir, {"action": "reject", "by": "test", "pause_seq": out.pause["seq"]}))
    assert (out.status, out.stop_reason, out.reason, out.errors) == ("failure", "rounds", None, [])
    evs = read_events(out.run_dir)
    end = next(e["payload"] for e in evs if e["type"] == "round_finished")
    assert end["outcome"] == "failure" and not end["accepted"] and "ended_by" not in end
    assert "outcome" not in evs[-1]["payload"]


@pytest.mark.integration
def test_gate_run_dir_matches_real_node_context(tmp_path, repo, write_loop):
    node = {"kind": "gate", "params": {"mode": "human", "prompt": "Inspect {{run_dir}} / {{workspace}}"}}
    out = asyncio.run(run(write_loop(definition(node)), RunOptions(repo=repo, run_root=tmp_path/"runs", run_id="r")))
    assert out.status == "paused"
    assert out.pause["prompt"] == f"Inspect {out.run_dir} / {out.run_dir / 'workspace'}"
    simulated = asyncio.run(simulate(definition(node), answer=None))
    assert simulated.pause["prompt"] == "Inspect (simulate) / (simulate)/workspace"


@pytest.mark.fast_contract
@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("kind", ["program", "model", "node_file"])
def test_simulate_validates_generated_and_override_output(tmp_path, override, kind):
    schema = {"type": ["null", "object"], "required": ["count"], "properties": {"count": {"type": "integer", "minimum": 1}}}
    node = {"kind": "model", "params": {"prompt": "test", "output_schema": schema}} if kind == "model" else {
        "kind": "program", "timeout_seconds": 5, "params": {"argv": ["true"], "output_schema": schema}}
    if kind == "node_file":
        doc = {"node_id": "sample", "command": {"argv": ["true"]}, "input": "json_stdin", "output": "json_stdout",
               "timeout_seconds": 5, "output_schema": schema}
        (tmp_path/"sample.node.yaml").write_text(json.dumps(doc))
        node["params"] = {"node_file": "sample.node.yaml"}
    path = tmp_path/"loop.json"; path.write_text(json.dumps(definition(node)))
    seen = []
    out = asyncio.run(simulate(path, outputs={"work": {"count": 0}} if override else None,
                               hooks=Hooks(on_event=lambda e, s: seen.append(e))))
    if override:   # 调用方给的输出不合 schema：invalid_output
        assert out.status == "failure" and out.data["problems"]
        failed = next(e for e in seen if e["type"] == "node_failed")
        assert failed["payload"]["result"]["error"]["kind"] == "invalid_output"
    else:   # A-02 起默认样本遵守 minimum：生成 count=1，过 output_schema
        assert out.status == "success" and out.data["problems"] == []
        done = next(e for e in seen if e["type"] == "node_finished")
        assert done["payload"]["result"]["output"] == {"count": 1}
    valid = asyncio.run(simulate(path, outputs={"work": {"count": 1}}))
    assert valid.status == "success" and valid.data["problems"] == []
