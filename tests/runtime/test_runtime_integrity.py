"""runtime 审计 R1/R2/R3/R5（2026-10-29，基线 0827461）：codex 完成证据、judge 最终判决不回退旧值、
原始产物脱敏覆盖 JSON 转义、取消时原始流落盘（含两者组合）。
全部用假 codex（真实子进程）与自造秘密；不调真实模型、不读真实凭据。"""
import asyncio
import json
import os
import sys

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.nodes import judge as judge_node
from pulseloop.runtime.supervisor import run_process
from pulseloop.runtime.support import redact

VERDICT = '{"verdict":"pass","reasons":["核对过"]}'


def fake_codex(tmp_path, monkeypatch, body):
    path = tmp_path / "fake-codex"
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o700)
    monkeypatch.setenv("PULSELOOP_CODEX", str(path))
    return path


def codex_stream(events, tail="", exit_code=0):
    """按顺序打印事件，再写不带换行的 tail（半截行），以 exit_code 退出。"""
    lines = "\n".join(f"print({json.dumps(json.dumps(e, ensure_ascii=False))}, flush=True)" for e in events)
    return f"import sys\n{lines}\nsys.stdout.write({tail!r})\nsys.stdout.flush()\nsys.exit({exit_code})\n"


def hermetic(ctx, tmp_path, **env):
    # HOME 指向临时目录：codex 适配器收尾会按 HOME 找 rollout，不碰真实家目录
    ctx.env = {"HOME": str(tmp_path / "home"), **env}
    return ctx


STARTED = {"type": "thread.started", "thread_id": "thread-integrity"}
MESSAGE = {"type": "item.completed", "item": {"type": "agent_message", "text": VERDICT}}
COMPLETED = {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}
ERROR = {"type": "error", "message": "stream disconnected, retrying"}
FAILED = {"type": "turn.failed", "error": {"message": "terminal"}}

# 模式 → (事件, 半截尾行, 退出码, 期望)；期望是 "ok" 或失败的 error.kind
CODEX_MODES = {
    "complete": ([STARTED, MESSAGE, COMPLETED], "", 0, "ok"),
    "recovered": ([STARTED, ERROR, MESSAGE, COMPLETED], "", 0, "ok"),
    "noise-after-complete": ([STARTED, MESSAGE, COMPLETED], "trailing banner", 0, "ok"),
    "missing-completed": ([STARTED, MESSAGE], "", 0, "invalid_output"),
    "truncated-completed": ([STARTED, MESSAGE], '{"type":"turn.completed","usage":', 0, "invalid_output"),
    "error-without-completed": ([STARTED, ERROR, MESSAGE], "", 0, "backend_error"),
    "turn-failed": ([STARTED, MESSAGE, COMPLETED, FAILED], "", 0, "backend_error"),
    "turn-failed-without-completed": ([STARTED, MESSAGE, FAILED], "", 0, "backend_error"),
    "exit-nonzero": ([STARTED, MESSAGE, COMPLETED], "", 7, "backend_error"),
    "exit-nonzero-without-completed": ([STARTED, MESSAGE], "", 7, "backend_error"),
}


# ---- R1：codex 成功必须有完整的 turn.completed ----

@pytest.mark.parametrize("kind", ["agent", "judge"])
@pytest.mark.parametrize("mode", list(CODEX_MODES))
def test_codex_success_requires_complete_turn(context, tmp_path, monkeypatch, kind, mode):
    events, tail, code, expected = CODEX_MODES[mode]
    fake_codex(tmp_path, monkeypatch, codex_stream(events, tail, code))
    field = "task" if kind == "agent" else "prompt"
    ctx = hermetic(context(kind, {"backend": "codex", field: "审计"}), tmp_path)
    result, progress = asyncio.run(run(ctx))
    if expected == "ok":
        assert result["status"] == "ok", result.get("error")
        if kind == "judge":
            assert result["output"]["verdict"] == "pass"
        notes = " ".join(p.get("note", "") for p in progress)
        if mode == "recovered":
            assert "已恢复" in notes
        if mode == "noise-after-complete":
            assert "非 JSON 杂音" in notes
    else:
        assert result["status"] == "failed", "缺完成事件、半截完成事件或失败信号都不能算成功"
        assert result["error"]["kind"] == expected
        assert "output" not in result
    if mode in ("missing-completed", "truncated-completed"):
        assert "turn.completed" in result["error"]["message"]


# ---- R2：judge 最后的判决写坏/截断时不回退旧对象 ----

OLD = '旧的示例结论：{"verdict":"pass","reasons":["旧记录"]}'


BROKEN = "broken"   # 最后像对象的片段写坏/截断：不取任何对象，也不回退旧对象


@pytest.mark.parametrize("text,expected", [
    # 截断：字符串、数组、对象中途结束；刚写出 { 就断
    pytest.param(OLD + '\n最终结论：{"verdict":"block","reasons":["发现实际错误', BROKEN, id="cut-in-string"),
    pytest.param(OLD + '\n最终结论：{"verdict":"block","reasons":["发现实际错误"', BROKEN, id="cut-in-array"),
    pytest.param(OLD + '\n最终结论：{"verdict":"block","reasons":[]', BROKEN, id="cut-before-close"),
    pytest.param(OLD + '\n最终结论：{', BROKEN, id="cut-after-brace"),
    pytest.param(OLD + '\n最终结论：{\n  ', BROKEN, id="cut-after-brace-space"),
    # 写坏但花括号配平：不合法 JSON、Python 字典、JS 对象
    pytest.param(OLD + '\n最终结论：{"verdict":"block","reasons":[发现错误]}', BROKEN, id="balanced-invalid"),
    pytest.param(OLD + "\n最终结论：{'verdict': 'block', 'reasons': ['x']}", BROKEN, id="python-dict"),
    pytest.param(OLD + '\n最终结论：{verdict: "block", reasons: []}', BROKEN, id="js-object"),
    # 嵌套：截断的外层里有完整的内层判决形状，不能把内层当最终判决
    pytest.param(OLD + '\n{"verdict":"block","reasons":["x"],"evidence":{"verdict":"pass","reasons":["引用"]}',
                 BROKEN, id="cut-outer-complete-inner"),
    # 写坏的外层（配平）里嵌着完整对象：内层不算，外层之后没有合法对象
    pytest.param('{"verdict":"block","reasons":[未加引号],"evidence":{"verdict":"pass","reasons":[]}}', BROKEN,
                 id="invalid-outer-complete-inner"),
    # 合法：完整的最终对象、围栏、普通尾注、多个对象取最后、嵌套对象整体取外层
    pytest.param(OLD + '\n最终结论：{"verdict":"block","reasons":["发现实际错误"]}',
                 {"verdict": "block", "reasons": ["发现实际错误"]}, id="complete-final"),
    pytest.param(OLD + '\n说明：检查完毕。', {"verdict": "pass", "reasons": ["旧记录"]}, id="plain-tail-note"),
    pytest.param('```json\n{"verdict":"block","reasons":["a"]}\n```\n以上。', {"verdict": "block", "reasons": ["a"]},
                 id="fenced"),
    pytest.param('{"verdict":"pass","reasons":["a"]}\n{"verdict":"block","reasons":["b"]}',
                 {"verdict": "block", "reasons": ["b"]}, id="several-take-last"),
    pytest.param('{"verdict":"block","reasons":["x"],"data":{"a":{"b":1}}}',
                 {"verdict": "block", "reasons": ["x"], "data": {"a": {"b": 1}}}, id="nested-whole"),
    # 前面写坏、后面补了完整判决：取后面的
    pytest.param('草稿：{"verdict":"pass","reasons":[坏]}\n正式：{"verdict":"block","reasons":["b"]}',
                 {"verdict": "block", "reasons": ["b"]}, id="broken-then-complete"),
    # 尾注里的花括号不是对象：模板占位、集合写法、代码片段
    pytest.param('{"verdict":"pass","reasons":["a"]}\n注：变量写成 {{vars.x}} 或 {x}，函数 f() { return 1; }',
                 {"verdict": "pass", "reasons": ["a"]}, id="prose-braces"),
    pytest.param(OLD + ' {方案:"new"}', {"verdict": "pass", "reasons": ["旧记录"]},
                 id="ur4-legacy-judge-identifier"),
    pytest.param('没有任何 JSON', None, id="no-json"),
])
def test_final_json_object_rejects_broken_final(text, expected):
    value, broken = judge_node.final_json_object(text)
    if expected is BROKEN:
        assert (value, broken) == (None, True)
    else:
        assert (value, broken) == (expected, False)


def test_truncated_final_verdict_through_codex_judge_is_invalid_output(context, tmp_path, monkeypatch):
    text = OLD + '\n最终结论：{"verdict":"block","reasons":["发现实际错误'
    message = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
    fake_codex(tmp_path, monkeypatch, codex_stream([STARTED, message, COMPLETED]))
    ctx = hermetic(context("judge", {"backend": "codex", "prompt": "审计本次修改"}), tmp_path)
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed" and result["error"]["kind"] == "invalid_output"
    assert "不完整" in result["error"]["message"] and "output" not in result


# ---- R3：原始产物里的秘密，标准 JSON 解码后也不能还原 ----

SECRETS = {
    "AUDIT_SECRET": "AUDIT_FAKE_<TOKEN>&_123456",         # Go encoding/json 的 HTML 转义
    "AUDIT_PATH_SECRET": 'x/y"q\\z-audit-fake-7788',       # 斜杠、引号、反斜杠
    "AUDIT_ASTRAL_SECRET": "fake-🔑-密钥-998877",            # 非 BMP 字符（代理对）与中文
}

ENCODER = r'''
import json, os, sys

def go_style(text):   # < > & 写成 \u003c \u003e \u0026（Go encoding/json 的默认）
    for ch in "<>&":
        text = text.replace(ch, "\\u%04x" % ord(ch))
    return text

def every_char(value):   # 每个字符都写成 \uXXXX（大写十六进制，非 BMP 用代理对）
    units = value.encode("utf-16-be").hex().upper()
    return '"' + "".join("\\u" + units[i:i + 4] for i in range(0, len(units), 4)) + '"'

def emit(text, stream=sys.stdout, end="\n"):
    stream.write(text + end)
    stream.flush()

secrets = [os.environ[name] for name in NAMES]
'''


def secret_lines():
    """假 CLI 的输出：每个秘密以多种合法 JSON 写法出现在 stdout/stderr，含嵌套 JSON 字符串与半截行。"""
    return ENCODER + r'''
emit(json.dumps({"type": "thread.started", "thread_id": "thread-secret"}))
for s in secrets:
    emit(go_style(json.dumps({"type": "item.started", "text": s})))                      # 只转 <>&
    emit(json.dumps({"type": "item.started", "text": s}))                                  # ensure_ascii 全转义
    emit('{"type":"item.started","text":' + json.dumps(s).replace("/", "\\/") + '}')      # \/ 写法
    emit('{"type":"item.started","text":' + every_char(s) + '}')                          # 逐字符 \uXXXX
    emit(json.dumps({"type": "item.started", "text": json.dumps({"inner": s})}))          # 嵌套两层
    emit("plain " + s, stream=sys.stderr)                                                   # stderr 原文
    emit(go_style(json.dumps({"err": s})), stream=sys.stderr)                              # stderr JSON
emit(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done " + secrets[0]}}))
'''


def recoverable(text, secrets):
    """原文、逐行标准 JSON 解码、以及解码出的字符串再按 JSON 解码，任一处能看到秘密就算泄漏。"""
    found = [s for s in secrets if s in text]
    pending = []
    for line in text.splitlines():
        try:
            pending.append(json.loads(line))
        except ValueError:
            continue
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            found += [s for s in secrets if s in value]
            try:
                pending.append(json.loads(value))
            except ValueError:
                pass
    return sorted(set(found))


def test_raw_artifacts_never_hold_a_decodable_secret(context, tmp_path, monkeypatch):
    body = "NAMES = " + repr(sorted(SECRETS)) + "\n" + secret_lines() + \
        'emit(json.dumps({"type": "turn.completed", "usage": {}}))\n' + \
        'emit(go_style(\'{"type":"item.started","text":"\' + secrets[0]), end="")\n'   # 半截行收尾
    fake_codex(tmp_path, monkeypatch, body)
    ctx = hermetic(context("agent", {"backend": "codex", "task": "审计", "env": sorted(SECRETS)}), tmp_path, **SECRETS)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    files = {p.name: p.read_text(encoding="utf-8") for p in ctx.node_dir.iterdir() if p.is_file()}
    assert {"stdout", "stderr", "backend.jsonl"} <= set(files)
    leaks = {name: recoverable(text, SECRETS.values()) for name, text in files.items()}
    assert leaks == {name: [] for name in files}
    assert recoverable(json.dumps([result, progress]), SECRETS.values()) == []
    assert "sha256:" in files["stdout"] and "thread-secret" in files["stdout"]


def every_char(secret):
    units = secret.encode("utf-16-be").hex().upper()
    return "".join("\\u" + units[i:i + 4] for i in range(0, len(units), 4))


@pytest.mark.parametrize("secret", list(SECRETS.values()))
def test_redact_covers_every_legal_json_spelling(secret):
    env = {"K": secret}
    spellings = [secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1],
                 json.dumps(secret).replace("/", "\\/")[1:-1], every_char(secret),
                 json.dumps(json.dumps(secret))[1:-1]]   # 最后一种是 JSON 字符串里再嵌一层 JSON
    for spelling in spellings:
        line = f'{{"a":"pre {spelling} post"}}'
        cleaned = redact(line, env)
        assert recoverable(cleaned, [secret]) == [], spelling
        try:
            json.loads(line)
        except ValueError:   # 原文本身不是合法 JSON（秘密里的引号没转义）：按视图原地换掉，其余字节不动
            assert cleaned == f'{{"a":"pre {digest(secret)} post"}}', cleaned
            continue
        # 合法 JSON 行按结构脱敏后重新序列化（写法可能变），解出来的内容只把秘密换成摘要；
        # 嵌套那种秘密外面还有一层转义引号，引号不是秘密的一部分，留着
        text = json.loads(cleaned)["a"]
        assert text.startswith("pre ") and text.endswith(" post") and digest(secret) in text, cleaned


def test_redact_keeps_short_and_baseline_values_and_structure():
    env = {"SHORT": "abc", "PATH": "/usr/bin:/bin", "KEY": "k3y-<value>-123"}
    value = {"k3y-<value>-123": ["abc", "/usr/bin:/bin", "x k3y-\\u003cvalue\\u003e-123 y"]}
    cleaned = redact(value, env)
    (key, items), = cleaned.items()
    assert key.startswith("sha256:") and items[:2] == ["abc", "/usr/bin:/bin"]
    assert items[2].startswith("x sha256:") and items[2].endswith(" y")


# ---- R5：取消时已收到的原始 stdout/stderr 落盘（与 R3 脱敏组合） ----

CANCEL_BODY = r'''
emit("raw-stdout-before-cancel")
emit("raw-stderr-before-cancel", stream=sys.stderr)
for s in secrets:
    emit(go_style(json.dumps({"type": "item.started", "text": s})))
    emit("stderr secret " + s, stream=sys.stderr)
emit(json.dumps({"type": "thread.started", "thread_id": "thread-cancel"}))
emit(go_style('{"type":"item.started","text":"' + secrets[0]), end="")   # 半截行：取消时还没换行
import time
time.sleep(60)
'''


def cancel_after_session(ctx):
    async def go():
        seen = asyncio.Event()

        def progress(payload):
            if payload.get("session_id"):
                seen.set()
        task = asyncio.create_task(run(ctx, on_progress=progress))
        await asyncio.wait_for(seen.wait(), 20)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task.cancelled()
    return asyncio.run(go())


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_cancel_keeps_raw_streams_and_redacts_them(context, tmp_path, monkeypatch, kind):
    fake_codex(tmp_path, monkeypatch, "NAMES = " + repr(sorted(SECRETS)) + "\n" + ENCODER + CANCEL_BODY)
    field = "task" if kind == "agent" else "prompt"
    ctx = hermetic(context(kind, {"backend": "codex", field: "审计", "env": sorted(SECRETS)}), tmp_path, **SECRETS)
    assert cancel_after_session(ctx), "取消必须照常传播"
    files = {p.name: p.read_text(encoding="utf-8") for p in ctx.node_dir.iterdir() if p.is_file()}
    assert {"stdout", "stderr", "backend.jsonl"} <= set(files), sorted(files)
    assert "raw-stdout-before-cancel" in files["stdout"] and "raw-stderr-before-cancel" in files["stderr"]
    assert "stderr secret sha256:" in files["stderr"]
    assert {name: recoverable(text, SECRETS.values()) for name, text in files.items()} == {name: [] for name in files}
    process = json.loads(files["process.json"])
    with pytest.raises(ProcessLookupError):
        os.killpg(process["pgid"], 0)   # 进程组已回收


@pytest.mark.parametrize("cancels", [1, 3])
def test_run_process_cancellation_carries_collected_streams(tmp_path, cancels, monkeypatch):
    monkeypatch.setattr("pulseloop.runtime.supervisor.RECLAIM_GRACE", 0.5)
    code = ('import signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
            'print("out-line", flush=True); print("err-line", file=sys.stderr, flush=True); '
            'sys.stdout.write("partial"); sys.stdout.flush(); time.sleep(60)')

    async def go():
        seen = asyncio.Event()

        def line(stream, text):
            if text == "err-line":
                seen.set()
        task = asyncio.create_task(run_process([sys.executable, "-c", code], timeout=None, on_line=line))
        await asyncio.wait_for(seen.wait(), 10)
        await asyncio.sleep(0.1)
        for _ in range(cancels):   # 重复取消落在回收宽限里（进程忽略 TERM）：回收照样跑完
            task.cancel()
            await asyncio.sleep(0.2)
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        return caught.value
    error = asyncio.run(go())
    assert error.stdout == "out-line\npartial" and error.stderr == "err-line\n"


def test_cancel_with_quiet_backend_still_reclaims(context, tmp_path, monkeypatch):
    # 没有任何输出时取消：产物里没有 stdout/stderr 内容也不报错，进程组照样回收
    fake_codex(tmp_path, monkeypatch, "import os,time\nopen(os.environ['HOME'] + '/pid', 'w').write(str(os.getpid()))\n"
                                       "time.sleep(60)\n")
    (tmp_path / "home").mkdir()
    ctx = hermetic(context("agent", {"backend": "codex", "task": "审计"}), tmp_path)

    async def go():
        task = asyncio.create_task(run(ctx))
        pid_file = tmp_path / "home" / "pid"
        for _ in range(200):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return int(pid_file.read_text())
    pid = asyncio.run(go())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert (ctx.node_dir / "stdout").read_text() == "" and (ctx.node_dir / "stderr").read_text() == ""
