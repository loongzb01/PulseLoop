"""数字型秘密（2026-10-29 R3 复审第三轮）：节点层。放行的环境秘密以数字出现在输出、后端事件、用量里时，
结果、progress、产物都不能留原值；普通数字保持类型与值；替换违反声明的输出契约时明确失败且不写原值；
脱敏后的 JSON/JSONL 仍可解析。全部是本地假程序、假模型、假 codex 与自造秘密。"""
import asyncio
import json
import os
import sys

import pytest

from pulseloop.kernel import events, types
from pulseloop.kernel.events import digest
from pulseloop.runtime.models.base import ModelResult
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import redact
from tests.runtime.test_runtime_integrity import fake_codex, hermetic

SECRET = "1234567890123"
ENV = {"AUDIT_PIN": SECRET}
D = digest(SECRET)


def contract_ok(ctx, result, progress):
    # 结果与每条 progress 包成事件后都要过契约：数字换成字符串不能让事件本身变成不合规
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make("node_progress", run_id="t", ts=result["started_at"], round=1, branch="main",
                            node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []


def leaks(ctx, result, progress):
    files = {p.name: p.read_text(encoding="utf-8") for p in ctx.node_dir.iterdir() if p.is_file()} if ctx.node_dir.exists() else {}
    found = [name for name, text in files.items() if SECRET in text]
    if SECRET in json.dumps([result, progress]):
        found.append("result/progress")
    return found, files


# ---- 纯函数：只换写法里含秘密的数字，其它数字、布尔、null 原样 ----

def test_redact_numbers_exactly_by_written_form():
    value = {"pin": int(SECRET), "neg": -int(SECRET), "float": float(SECRET), "superset": int("9" + SECRET),
             "near": int(SECRET) + 1, "e": 1.234567890123e2, "flag": True, "none": None, "small": 7, "nan": float("nan")}
    cleaned = redact(value, ENV)
    assert cleaned["pin"] == cleaned["neg"] == cleaned["float"] == cleaned["superset"] == D
    assert cleaned["near"] == int(SECRET) + 1 and type(cleaned["near"]) is int     # 不做近似：差 1 不算
    assert cleaned["e"] == 123.4567890123 and cleaned["flag"] is True and cleaned["none"] is None and cleaned["small"] == 7
    assert cleaned["nan"] != cleaned["nan"]                                         # NaN 不崩、不动
    assert redact(value, ENV, numbers=False)["pin"] == int(SECRET)                  # 有类型遥测的口径
    plain = {k: v for k, v in value.items() if k != "nan"}
    assert redact(plain, {"WORDY": "not-a-number-secret"}) == plain               # 秘密不是数字写法：数字一概不看


@pytest.mark.parametrize("text", [
    json.dumps({"pin": int(SECRET), "keep": "x"}),
    json.dumps([1, {"deep": [int(SECRET)]}], separators=(",", ":")),
    json.dumps({"inner": json.dumps({"pin": int(SECRET)})}),                     # 字符串里嵌的 JSON 里的数字
    '{"pin": 1234567890123456789012345.0}',                                     # 规范写法里不含、原文写法里含
])
def test_raw_json_with_numeric_secret_stays_parseable(text):
    cleaned = redact(text, ENV)
    assert SECRET not in cleaned
    parsed = json.loads(cleaned)                                                  # 不能出现没加引号的 sha256 文本
    if isinstance(parsed, dict) and "inner" in parsed:
        assert json.loads(parsed["inner"]) == {"pin": D}


# ---- 声明的输出契约：模型节点的 output_schema、check 节点的 CheckerResult ----

def model_ctx(context, monkeypatch, schema):
    class Model:
        default_model = "offline"
        async def complete(self, prompt, **kwargs):
            return ModelResult({"pin": int(SECRET), "keep": "diagnostic"}, {})
    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *args: Model())
    ctx = context("model", {"prompt": "给出 pin", "output_schema": schema, "env": ["AUDIT_PIN"]})
    ctx.env = dict(ENV)
    return ctx


def test_model_output_schema_violation_fails_without_the_value(context, monkeypatch):
    ctx = model_ctx(context, monkeypatch, {"type": "object", "properties": {"pin": {"type": "integer"}}, "required": ["pin"]})
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"
    assert "$.pin" in result["error"]["message"] and "output_schema" in result["error"]["message"]
    assert "output" not in result and leaks(ctx, result, progress)[0] == []
    contract_ok(ctx, result, progress)


def test_model_output_without_numeric_contract_is_replaced_with_a_note(context, monkeypatch):
    ctx = model_ctx(context, monkeypatch, {"type": "object", "required": ["pin"]})
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok" and result["output"] == {"pin": D, "keep": "diagnostic"}
    assert result["output_digest"] == digest(result["output"])
    assert any("$.pin" in p.get("note", "") and "类型由数字变为字符串" in p.get("note", "") for p in progress)
    found, files = leaks(ctx, result, progress)
    assert found == [] and json.loads(files["response"]) == {"pin": D, "keep": "diagnostic"}
    contract_ok(ctx, result, progress)


def checker_ctx(context, findings_line):
    report = {"status": "fail", "findings": [{"severity": "error", "message": "m", "line": 3}], "data": {"pin": 0}}
    code = ("import json,os; pin=int(os.environ['AUDIT_PIN']); r=" + json.dumps(report)
            + ("; r['findings'][0]['line']=pin" if findings_line else "") + "; r['data']['pin']=pin; print(json.dumps(r))")
    ctx = context("check", {"provider": "script", "args": {"argv": [sys.executable, "-c", code]}, "env": ["AUDIT_PIN"]})
    ctx.env = dict(ENV)
    return ctx


def test_check_finding_line_cannot_become_a_string(context):
    ctx = checker_ctx(context, findings_line=True)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"
    message = result["error"]["message"]
    assert "$.findings[0].line" in message and "check 节点的输出契约" in message and SECRET not in message
    found, files = leaks(ctx, result, progress)
    assert found == [] and json.loads(files["stdout"])["findings"][0]["line"] == D
    contract_ok(ctx, result, progress)


def test_check_free_form_data_number_is_replaced(context):
    ctx = checker_ctx(context, findings_line=False)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok" and result["output"]["status"] == "fail"
    assert result["output"]["data"] == {"pin": D} and result["output"]["findings"][0]["line"] == 3
    assert leaks(ctx, result, progress)[0] == []
    contract_ok(ctx, result, progress)


# ---- 后端事件与用量：backend.jsonl 可解析且无原值；用量是有类型的遥测，命中的项丢掉不改类型 ----

def codex_body(cancel):
    lines = [{"type": "thread.started", "thread_id": "thread-num"},
             {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0, "pin": "PIN", "nested": {"ids": ["PIN", 5]}}},
             {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}]
    if not cancel:
        lines.append({"type": "turn.completed", "usage": {"input_tokens": "PIN", "output_tokens": 42}})
    body = "import os,json,sys,time\npin=int(os.environ['AUDIT_PIN'])\n"
    for event in lines:
        body += f"print(json.dumps({json.dumps(event)}).replace('\"PIN\"', str(pin)), flush=True)\n"
    if cancel:
        body += "sys.stdout.write('{\"pin\": ' + str(pin)); sys.stdout.flush()\ntime.sleep(60)\n"   # 半截行
    return body


def test_backend_events_and_usage_with_numeric_secret(context, tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, codex_body(cancel=False))
    ctx = hermetic(context("agent", {"backend": "codex", "task": "t", "env": ["AUDIT_PIN"]}), tmp_path, **ENV)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    found, files = leaks(ctx, result, progress)
    assert found == []
    records = [json.loads(line) for line in files["backend.jsonl"].splitlines()]
    item = next(r for r in records if r.get("item", {}).get("type") == "command_execution")["item"]
    assert item["pin"] == D and item["nested"] == {"ids": [D, 5]} and item["exit_code"] == 0
    assert [json.loads(line) for line in files["stdout"].splitlines()]                  # stdout 逐行仍可解析
    assert result["usage"].get("output_tokens") == 42 and "input_tokens" not in result["usage"]
    assert any("用量 input_tokens 与放行的秘密相同，已丢弃" in p.get("note", "") for p in progress)
    contract_ok(ctx, result, progress)


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_cancel_with_numeric_secret_in_streams(context, tmp_path, monkeypatch, kind):
    fake_codex(tmp_path, monkeypatch, codex_body(cancel=True))
    field = "task" if kind == "agent" else "prompt"
    ctx = hermetic(context(kind, {"backend": "codex", field: "t", "env": ["AUDIT_PIN"]}), tmp_path, **ENV)

    async def go():
        seen = asyncio.Event()
        task = asyncio.create_task(run(ctx, on_progress=lambda p: p.get("session_id") and seen.set()))
        await asyncio.wait_for(seen.wait(), 20)
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task.cancelled()
    assert asyncio.run(go()), "取消必须照常传播"
    files = {p.name: p.read_text(encoding="utf-8") for p in ctx.node_dir.iterdir() if p.is_file()}
    assert {"stdout", "backend.jsonl"} <= set(files) and [n for n, t in files.items() if SECRET in t] == []
    complete = files["stdout"].split("\n")[:-1]                                        # 完整的行仍可解析
    assert all(json.loads(line) for line in complete)
    process = json.loads(files["process.json"])
    with pytest.raises(ProcessLookupError):
        os.killpg(process["pgid"], 0)
