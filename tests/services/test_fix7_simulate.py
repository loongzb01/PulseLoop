import asyncio
import json
import sys

import pytest

from pulseloop.services.simulate import simulate


def program_definition(*, flag=False, timeout=7):
    return {"node_id": "p", "command": {"argv": [sys.executable, "-c",
            f"print({json.dumps({'flag': flag})!r})"]}, "input": "json_stdin", "output": "json_stdout",
            "timeout_seconds": timeout, "params_schema": {"type": "object"},
            "output_schema": {"type": "object", "properties": {"flag": {"const": flag, "type": "boolean"}},
                              "required": ["flag"]}}


def program_loop(ref="p.node.yaml"):
    return {"schema": "pulseloop.loop/2", "name": "probe",
            "nodes": {
                "p": {"kind": "program", "params": {"node_file": ref}},
                "left": {"kind": "notify", "params": {"message": "false"}, "ends": "failure"},
                "right": {"kind": "notify", "params": {"message": "true"}, "ends": "success"},
            }, "edges": [
                {"from": "p", "to": "left", "when": {"field": "flag", "equals": False}},
                {"from": "p", "to": "right", "when": {"field": "flag", "equals": True}},
            ]}


def test_file_memory_and_override_program_directory(tmp_path, monkeypatch):
    actual, override = tmp_path / "actual", tmp_path / "override"
    actual.mkdir()
    override.mkdir()
    (actual / "p.node.yaml").write_text(json.dumps(program_definition()))
    (override / "p.node.yaml").write_text(json.dumps(program_definition(flag=True)))
    loop = program_loop()
    source = actual / "loop.json"
    source.write_text(json.dumps(loop))
    monkeypatch.chdir(override)

    assert asyncio.run(simulate(source)).status == "failure"
    assert asyncio.run(simulate(source, program_dir=override)).status == "success"
    assert asyncio.run(simulate(loop, program_dir=actual)).status == "failure"
    assert asyncio.run(simulate(program_loop(str(actual / "p.node.yaml")))).status == "failure"
    unbound = asyncio.run(simulate(loop))
    assert "没有程序目录" in unbound.data["problems"][0]["message"]
    assert unbound.data["problems"][0]["unverified"]
    assert unbound.data["path"][0]["unverified"]


@pytest.mark.parametrize("doc", [None, "bad: [", "node_id: p"])
def test_unreadable_or_invalid_program_definition_is_reported(tmp_path, doc):
    if doc is not None:
        (tmp_path / "p.node.yaml").write_text(doc)
    out = asyncio.run(simulate(program_loop(), program_dir=tmp_path))
    assert out.data["problems"] and all(p["unverified"] and "读不到程序定义" in p["message"]
                                        for p in out.data["problems"])
    assert out.data["path"][0]["unverified"]


@pytest.mark.parametrize("limit", [12, 50])
def test_long_business_retry_reopens_upstream_until_exhausted(limit):
    names = ("a", "b", "c")
    loop = {"schema": "pulseloop.loop/2", "name": "retry",
            "nodes": {n: {"kind": "agent", "params": {"task": n}} for n in names},
            "edges": [{"from": a, "to": b} for a, b in zip(names, names[1:])]}
    loop["nodes"]["c"]["retry"] = {
        "from": "a", "max": limit, "mode": "continue", "when": {"field": "summary", "equals": "（模拟）"}}
    out = asyncio.run(simulate(loop))
    assert out.status == "failure"
    attempts = [s["attempt"] for s in out.data["path"] if s["step"] == "run" and s["node"] == "c"]
    retries = [s for s in out.data["path"] if s["step"] == "retry"]
    assert attempts == list(range(1, limit + 2))
    assert [s["remaining"] for s in retries] == list(range(limit - 1, -1, -1))
    assert all(s["mode"] == "continue" for s in retries)


def test_long_infrastructure_retry_quota_is_covered(tmp_path):
    (tmp_path / "p.node.yaml").write_text(json.dumps(program_definition()))
    loop = program_loop()
    loop["nodes"]["p"]["infra_retries"] = 50
    out = asyncio.run(simulate(loop, outputs={"p": 42}, program_dir=tmp_path))
    assert out.status == "failure"
    path = out.data["path"]
    assert len([s for s in path if s["step"] == "retry" and s["node"] == "p"]) == 50
