"""数字型秘密（2026-10-29 R3 复审第三轮）：放行的环境秘密被程序当数字输出时，事件日志、结果与产物里都不能出现原值。
独立审计反例：AUDIT_PIN="1234567890123"，程序输出 {"pin": int(...)}，运行成功、stdout 已脱敏，events.jsonl 的
node_finished.output.pin 仍是完整数字。全部是真实 run（临时仓库、本地假程序、自造秘密），检查真实写出的 events.jsonl。"""
import asyncio
import json
import sys

import pytest

from pulseloop.kernel.events import digest
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import read_events

SECRET = "1234567890123"


def program_loop(payload_code, output_schema=None):
    params = {"argv": [sys.executable, "-c", f"import os,json; pin=os.environ['AUDIT_PIN']; print(json.dumps({payload_code}))"],
              "env": ["AUDIT_PIN"]}
    if output_schema is not None:
        params["output_schema"] = output_schema
    return {"schema": "pulseloop.loop/2", "name": "numericsecret",
            "nodes": {"emit": {"kind": "program", "timeout_seconds": 30, "params": params}}, "edges": []}


def run_loop(tmp_path, write_loop, repo, loop):
    out = asyncio.run(run(write_loop(loop), RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="r1",
                                                       env={"AUDIT_PIN": SECRET})))
    raw = (out.run_dir / "events.jsonl").read_text(encoding="utf-8")
    return out, raw, read_events(out.run_dir)


def artifacts(out, attempt=1):
    node_dir = out.run_dir / f"nodes/r1/emit.{attempt}"
    return {p.name: p.read_text(encoding="utf-8") for p in node_dir.iterdir() if p.is_file()}


def no_leak(raw, files):
    assert SECRET not in raw, "完整秘密进了 events.jsonl"
    assert {name: SECRET in text for name, text in files.items()} == {name: False for name in files}


# ---- 独立审计反例（原样构造）：字符串对照与数字 ----

@pytest.mark.parametrize("value_type", ["str", "int"], ids=["string-control", "numeric-result"])
def test_independent_review_numeric_secret(tmp_path, repo, write_loop, value_type):
    out, raw, events = run_loop(tmp_path, write_loop, repo, program_loop(f"{{'pin': {value_type}(pin), 'keep': 'diagnostic'}}"))
    assert out.status == "success", out
    files = artifacts(out)
    no_leak(raw, files)
    done = next(e for e in events if e["type"] == "node_finished" and e["node"] == "emit")
    result = done["payload"]["result"]
    assert result["output"] == {"pin": digest(SECRET), "keep": "diagnostic"}
    # 结果、事件、产物一致：stdout 产物仍是合法 JSON，解出来就是结果里的输出，摘要也按脱敏后的输出算
    assert json.loads(files["stdout"]) == result["output"] and result["output_digest"] == digest(result["output"])
    notes = [e["payload"].get("note", "") for e in events if e["type"] == "node_progress" and e["node"] == "emit"]
    changed = [note for note in notes if "数字与放行的秘密相同" in note]
    assert changed == ([] if value_type == "str" else ["输出里 $.pin 的数字与放行的秘密相同，已换成摘要字符串（类型由数字变为字符串）"])


# ---- 字典、列表与嵌套；普通数字保留类型与值，不做近似匹配 ----

NESTED = ("{'a': {'b': [1, int(pin), {'c': float(pin), 'd': -int(pin)}]}, 'ids': [int(pin), 7, 2.5],"
          " 'near': int(pin) + 1, 'superset': int('9' + pin), 'eight_digits': 12345678, 'ratio': 0.25,"
          " 'flag': True, 'none': None, 'name': 'ok'}")


def test_nested_numbers_in_a_real_run(tmp_path, repo, write_loop):
    out, raw, events = run_loop(tmp_path, write_loop, repo, program_loop(NESTED))
    assert out.status == "success", out
    files = artifacts(out)
    no_leak(raw, files)
    output = next(e for e in events if e["type"] == "node_finished")["payload"]["result"]["output"]
    d = digest(SECRET)
    assert output == {"a": {"b": [1, d, {"c": d, "d": d}]}, "ids": [d, 7, 2.5],
                      "near": int(SECRET) + 1,                      # 差 1 的数字不是秘密：类型和值都不变
                      "superset": d,                                # 写法里包含秘密：同样换掉（按写法子串，不按数值）
                      "eight_digits": 12345678, "ratio": 0.25, "flag": True, "none": None, "name": "ok"}
    assert type(output["near"]) is int and type(output["eight_digits"]) is int and type(output["ratio"]) is float
    assert json.loads(files["stdout"]) == output
    note = next(e["payload"]["note"] for e in events if e["type"] == "node_progress" and "数字与放行的秘密" in
                e["payload"].get("note", ""))
    for path in ("$.a.b[1]", "$.a.b[2].c", "$.a.b[2].d", "$.ids[0]", "$.superset"):
        assert path in note
    assert SECRET not in note


# ---- 声明了输出契约：替换会违反它就明确失败，不悄悄改语义，也不把原值写进失败信息 ----

def test_declared_integer_schema_fails_explicitly(tmp_path, repo, write_loop):
    schema = {"type": "object", "required": ["pin"], "properties": {"pin": {"type": "integer"}}}
    out, raw, events = run_loop(tmp_path, write_loop, repo, program_loop("{'pin': int(pin), 'keep': 'x'}", schema))
    assert out.status == "failure", out
    failed = [e for e in events if e["type"] == "node_failed" and e["node"] == "emit"]
    assert failed and all(e["payload"]["result"]["error"]["kind"] == "invalid_output" for e in failed)
    message = failed[-1]["payload"]["result"]["error"]["message"]
    assert "$.pin" in message and "output_schema" in message and SECRET not in message
    assert all("output" not in e["payload"]["result"] for e in failed)
    no_leak(raw, artifacts(out))


def test_schema_that_accepts_the_digest_string_still_succeeds(tmp_path, repo, write_loop):
    schema = {"type": "object", "required": ["pin"], "properties": {"pin": {"type": ["integer", "string"]}}}
    out, raw, events = run_loop(tmp_path, write_loop, repo, program_loop("{'pin': int(pin)}", schema))
    assert out.status == "success", out
    no_leak(raw, artifacts(out))
    assert next(e for e in events if e["type"] == "node_finished")["payload"]["result"]["output"] == {"pin": digest(SECRET)}
