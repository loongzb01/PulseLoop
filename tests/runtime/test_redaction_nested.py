"""R3 复审（2026-10-29）：嵌套 JSON 的混合转义脱敏。独立审计的反例是内层用 \\u003c 写 <、外层又把这个反斜杠写成
\\u005c，解两次标准 JSON 就能从原始 stdout 还原秘密。这里的检查全部用 json.loads 实际解码（整段、逐行、字符串片段、
解出来的字符串再解），与实现的视图算法无关；秘密都是自造的，CLI 是假 codex。"""
import asyncio
import json
import os
import random
import re
import sys

import pytest

from pulseloop.kernel.events import digest
from pulseloop.runtime import redaction
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import redact
from tests.runtime.test_runtime_integrity import ENCODER, fake_codex, hermetic, recoverable

SECRET = "AUDIT_FAKE_<TOKEN>&_123456"
SECRETS = {"AUDIT_SECRET": SECRET, "AUDIT_Q_SECRET": 'q"uo\\te/x-audit-fake-4242', "AUDIT_ASTRAL_SECRET": "fake-🔑-密钥-998877"}
STRING_SEGMENT = re.compile(r'"((?:[^"\\]|\\.)*)(?:"|$)', re.S)


def _string(content):
    """把一段 JSON 字符串内容按标准解码器解开；解不开返回 None。"""
    for strict in (True, False):
        try:
            return json.loads('"' + content + '"', strict=strict)
        except ValueError:
            continue
    return None


def decodable(text, secrets, depth=12):
    """标准 JSON 解码能还原出哪些秘密：原文、整段/逐行 json.loads、字符串片段（含没闭合的半截）当 JSON 字符串解、
    整行当字符串内容解；解出来的每个字符串再递归同样处理，最多 depth 层。"""
    found, seen = set(), set()
    pending = [(text, 0)]
    while pending:
        current, level = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        found.update(s for s in secrets if s in current)
        if level >= depth:
            continue
        decoded = []
        for piece in [current, *current.split("\n")]:
            try:
                decoded.append(json.loads(piece))
            except (ValueError, RecursionError):
                pass
            decoded.append(_string(piece))
            decoded += [_string(m.group(1)) for m in STRING_SEGMENT.finditer(piece)]
        stack = [d for d in decoded if d is not None]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack += list(item.keys()) + list(item.values())
            elif isinstance(item, list):
                stack += item
            elif isinstance(item, str):
                pending.append((item, level + 1))
    return sorted(found)


def encode(text, rng, ascii_hex_upper=None):
    """把 text 编成 JSON 字符串内容，每个字符随机选：原字符（合法时）、短转义、\\uXXXX（大小写随机、非 BMP 用代理对）。"""
    out = []
    short = {'"': '\\"', "\\": "\\\\", "/": "\\/", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
    for char in text:
        options = []
        if char not in '"\\' and ord(char) >= 0x20:
            options.append(char)
        if char in short:
            options.append(short[char])
        units = char.encode("utf-16-be").hex()
        upper = rng.random() < 0.5 if ascii_hex_upper is None else ascii_hex_upper
        options.append("".join("\\u" + (units[i:i + 4].upper() if upper else units[i:i + 4]) for i in range(0, len(units), 4)))
        out.append(rng.choice(options))
    return "".join(out)


def nest(secret, levels, rng):
    """levels 层嵌套：每层把上一层的整段 JSON 文本当字符串值再编码一次，每个字符（含上一层的转义反斜杠）随机写法。"""
    text = secret
    for _ in range(levels):
        text = '{"value":"' + encode(text, rng) + '"}'
    return text


# ---- 独立审计反例（原样构造），转成仓库回归 ----

def independent_review_lines():
    inner = json.dumps({"value": SECRET}).replace("<", "\\u003c")
    events = [{"type": "thread.started", "thread_id": "review-nested"},
              {"type": "item.started", "text": inner},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
              {"type": "turn.completed", "usage": {}}]
    return [json.dumps(e).replace("\\\\", "\\u005c") for e in events]


def test_independent_review_counterexample(context, tmp_path, monkeypatch):
    lines = independent_review_lines()
    assert json.loads(json.loads(lines[1])["text"])["value"] == SECRET   # 反例本身成立：解两层就是秘密
    fake_codex(tmp_path, monkeypatch, "\n".join(f"print({line!r}, flush=True)" for line in lines))
    ctx = hermetic(context("agent", {"backend": "codex", "task": "review", "env": ["AUDIT_SECRET"]}), tmp_path,
                   AUDIT_SECRET=SECRET)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result
    files = {p.name: p.read_text() for p in ctx.node_dir.iterdir() if p.is_file()}
    assert {name: recoverable(text, [SECRET]) for name, text in files.items()} == {name: [] for name in files}
    assert {name: decodable(text, [SECRET]) for name, text in files.items()} == {name: [] for name in files}
    assert decodable(json.dumps([result, progress]), [SECRET]) == []
    stdout = files["stdout"].split("\n")
    assert stdout[0] == lines[0] and stdout[2:4] == lines[2:4]           # 没有秘密的行原样保留字节
    event = json.loads(stdout[1])
    assert event["type"] == "item.started" and json.loads(event["text"]) == {"value": digest(SECRET)}


# ---- 混合转义 × 多层嵌套（纯函数） ----

@pytest.mark.parametrize("levels", [1, 2, 3, 4, 6])
def test_mixed_escapes_at_every_depth(levels):
    rng = random.Random(1000 + levels)
    for secret in SECRETS.values():
        for _ in range(40 if levels <= 3 else 8):
            payload = nest(secret, levels, rng)
            line = '{"type":"item","keep":"diag-' + str(levels) + '","text":"' + encode(payload, rng) + '"}'
            cleaned = redact(line, SECRETS)
            assert decodable(cleaned, list(SECRETS.values())) == [], (secret, line)
            assert json.loads(cleaned)["keep"] == f"diag-{levels}"                 # 非敏感字段保留
            # 半截行：去掉收尾的 "}，整行解析不了（字符串没闭合），仍然要认出来
            half = line[:-2]
            assert decodable(redact(half, SECRETS), list(SECRETS.values())) == [], half


def test_backslash_spelled_as_u005c_at_each_level_without_structure():
    # 普通文本里的多层写法（没有任何 JSON 结构可解析）：靠逐层反转义的视图定位
    rng = random.Random(7)
    for levels in range(1, redaction.MAX_VIEWS + 1):
        text = SECRET
        for _ in range(levels):   # 每层逐字符随机写法；上一层的转义反斜杠在这一层写成 \\ 或 \u005c
            text = encode(text, rng)
        prose = f"日志 before {text} after 结束"
        cleaned = redact(prose, SECRETS)
        assert decodable(cleaned, [SECRET]) == [], (levels, prose)
        assert cleaned.startswith("日志 before ") and cleaned.endswith(" after 结束")


def test_jsonl_multi_line_keeps_clean_lines_byte_for_byte():
    rng = random.Random(3)
    lines = [json.dumps({"type": "a", "n": 1}),
             '{"type":"b","text":"' + encode(nest(SECRET, 2, rng), rng) + '","keep":"x"}',
             '{"type": "c", "detail": "no secret here \\u003c ok"}',
             json.dumps({"type": "d", "s": SECRETS["AUDIT_Q_SECRET"]}, ensure_ascii=False, separators=(",", ":")),
             '{"type":"e","deep":"' + encode(nest(SECRETS["AUDIT_ASTRAL_SECRET"], 3, rng), rng) + '"}',
             "plain trailer"]
    cleaned = redact("\n".join(lines) + "\n", SECRETS).split("\n")
    assert cleaned[-1] == "" and len(cleaned) == len(lines) + 1
    assert [cleaned[0], cleaned[2], cleaned[5]] == [lines[0], lines[2], lines[5]]
    assert json.loads(cleaned[1])["keep"] == "x"
    assert cleaned[3] == json.dumps({"type": "d", "s": digest(SECRETS["AUDIT_Q_SECRET"])}, ensure_ascii=False,
                                    separators=(",", ":"))     # 改过的行沿用原来的紧凑写法
    assert decodable("\n".join(cleaned), list(SECRETS.values())) == []


def test_plain_text_partial_lines_and_secret_across_newline():
    rng = random.Random(11)
    secret_nl = "line-one-secret\nline-two-secret"
    env = {**SECRETS, "AUDIT_NL_SECRET": secret_nl}
    text = ("stderr: " + SECRET + " and " + json.dumps(SECRET)[1:-1] + "\n"
            + "multi " + secret_nl + " end\n"
            + '{"type":"item","text":"' + encode(nest(SECRET, 3, rng), rng) + "partial-tail")   # 半截 JSON 行
    cleaned = redact(text, env)
    assert decodable(cleaned, list(env.values())) == []
    assert cleaned.startswith("stderr: sha256:") and "multi sha256:" in cleaned and cleaned.count(" end\n") == 1


def test_structured_values_keys_and_nested_strings():
    rng = random.Random(5)
    value = {"summary": "ok " + encode(nest(SECRET, 2, rng), rng),
             nest(SECRET, 1, rng): ["x", {"inner": json.dumps({"deep": nest(SECRETS["AUDIT_Q_SECRET"], 2, rng)})}],
             "n": 3, "flag": True, "none": None}
    cleaned = redact(value, SECRETS)
    assert decodable(json.dumps(cleaned), list(SECRETS.values())) == []
    assert cleaned["n"] == 3 and cleaned["flag"] is True and cleaned["none"] is None and cleaned["summary"].startswith("ok ")


def dumps_nest(text, levels, rng=None, respell=0.0):
    r"""levels 层 JSON 套 JSON（json.dumps）；给了 rng 就按 respell 的概率把这一层的 \\ 改写成 \u005c、\" 改写成 \u0022。"""
    for _ in range(levels):
        text = json.dumps({"value": text})
        if rng is not None:
            text = re.sub(r'\\\\|\\"', lambda m: (("\\u005c" if m.group() == "\\\\" else "\\u0022")
                                                  if rng.random() < respell else m.group()), text)
    return text


def hidden(levels, rng=None, respell=0.0):
    r"""秘密藏在最里层的 \u003c 后面：原文里看不到，标准 JSON 要解满 levels 层才出现。"""
    return dumps_nest(json.dumps({"value": SECRET}).replace("<", "\\u003c"), levels - 1, rng, respell)


def assert_hidden_deeper_than_views(text, levels):
    # 前提：秘密在原文里不可见，标准解码 MAX_VIEWS 层内还原不出、解满 levels 层能还原——测的确实是视图上限之外
    assert SECRET not in text
    assert decodable(text, [SECRET], depth=redaction.MAX_VIEWS) == []
    assert decodable(text, [SECRET], depth=levels + 2) == [SECRET]


@pytest.mark.parametrize("levels,respell", [(9, 0.0), (10, 0.2), (12, 0.0), (12, 0.25), (15, 0.0)])
def test_parseable_json_deeper_than_views_is_structurally_redacted(levels, respell):
    # R3 复审第二轮：视图 8 层内没看到不等于没有；合法 JSON 一层层按结构拆，层数只受 MAX_DEPTH 限制
    text = hidden(levels, random.Random(levels), respell)
    assert_hidden_deeper_than_views(text, levels)
    line = json.dumps({"type": "item.started", "keep": "diag", "text": text})
    cleaned = redact(line + "\n" + json.dumps({"type": "next"}), SECRETS)
    assert decodable(cleaned, [SECRET], depth=levels + 6) == []
    first, second = cleaned.split("\n")
    assert json.loads(first)["keep"] == "diag" and second == json.dumps({"type": "next"})
    value = json.loads(first)["text"]
    for _ in range(levels):                       # 结构保留：解满同样的层数，最里层是摘要
        value = json.loads(value)["value"]
    assert value == digest(SECRET)


def test_benign_deep_json_is_kept_byte_for_byte():
    # 没有秘密的深层合法 JSON：结构逐串确认过，原样保留，不因为"视图没有定论"被省略
    line = json.dumps({"type": "item", "text": dumps_nest("benign <value> & more", 13, random.Random(1), 0.2)})
    assert redact(line, SECRETS) == line


@pytest.mark.parametrize("with_secret", [True, False])
def test_unparseable_text_deeper_than_views_is_omitted_not_passed_through(with_secret):
    # 解析不了、到视图上限仍有可解的转义：无法确认安全，整行换成带摘要的省略说明；其余行不动
    inner = hidden(10) if with_secret else dumps_nest("benign <value>", 10)
    if with_secret:
        assert_hidden_deeper_than_views(inner, 10)
    text = "before line\nlog: " + inner + " tail\nafter line"
    cleaned = redact(text, SECRETS)
    lines = cleaned.split("\n")
    assert lines[0] == "before line" and lines[2] == "after line"
    assert lines[1].startswith("[脱敏：转义超过 8 层，无法确认不含秘密，已省略 ") and "sha256:" in lines[1]
    assert decodable(cleaned, [SECRET], depth=16) == []


def test_partial_line_with_deep_hidden_secret_is_omitted():
    inner = json.dumps(hidden(10))[:-1]           # 没闭合的字符串：整行解析不了
    line = '{"type":"item.started","text":' + inner
    assert decodable(line, [SECRET], depth=redaction.MAX_VIEWS) == [] and decodable(line, [SECRET], depth=14) == [SECRET]
    cleaned = redact(line, SECRETS)
    assert cleaned.startswith("[脱敏：转义超过 8 层") and decodable(cleaned, [SECRET], depth=16) == []


def test_structural_depth_limit_falls_back_without_leaking():
    # 容器嵌套超过 MAX_DEPTH：交回兜底。秘密在视图上限内就定位换摘要，超出就整行省略
    shallow = "[" * 300 + json.dumps(json.dumps({"value": SECRET}).replace("<", "\\u003c")) + "]" * 300
    assert SECRET not in shallow
    cleaned = redact(shallow, SECRETS)
    assert cleaned.startswith("[" * 300) and decodable(cleaned, [SECRET], depth=6) == []
    deep = "[" * 300 + json.dumps(hidden(10)) + "]" * 300
    cleaned = redact(deep, SECRETS)
    assert cleaned.startswith("[脱敏：转义超过 8 层") and decodable(cleaned, [SECRET], depth=16) == []
    assert redact({"a": [[[]]] * 2}, SECRETS) == {"a": [[[]]] * 2}


def test_multiline_secret_pieces_are_redacted_per_line():
    pem = "-----BEGIN FAKE KEY-----\nAUDITKEYBODY1234567890abcdef\n-----END FAKE KEY-----"
    env = {"AUDIT_PEM": pem}
    body = json.dumps(json.dumps("AUDITKEYBODY1234567890abcdef"))[1:-1]   # 中间一段在本行里转义了两层
    text = "key:\n-----BEGIN FAKE KEY-----\n" + body + "\n-----END FAKE KEY-----\ndone"
    cleaned = redact(text, env)
    pieces = [piece for piece in pem.split("\n")]
    assert decodable(cleaned, [pem, *pieces]) == []
    assert cleaned.startswith("key:\n") and cleaned.endswith("\ndone")


def test_surrogates_and_structured_values_with_deep_hidden_strings():
    lone = '{"bad":"\\ud800","s":"' + json.dumps(SECRET)[1:-1] + '"}'
    cleaned = redact(lone, SECRETS)
    cleaned.encode("utf-8")                                 # 孤立代理项不让落盘的 UTF-8 编码失败
    assert json.loads(cleaned)["bad"] == "\ud800" and decodable(cleaned, [SECRET]) == []
    value = {"summary": hidden(11), hidden(9): ["x", {"n": 1}], "flag": True}
    cleaned = redact(value, SECRETS)
    assert decodable(json.dumps(cleaned), [SECRET], depth=16) == []
    assert cleaned["flag"] is True and ["x", {"n": 1}] in cleaned.values()


def test_after_structural_pass_secrets_outside_strings_and_across_boundaries():
    # 结构逐串确认之后还可能命中的两种：字符串外（数字原样出现）、含引号的秘密横跨字符串边界
    env = {"PIN": "1234567890123", "QUOTED": 'abc", "def-audit'}
    line = json.dumps({"pin": 1234567890123, "deep": hidden(9)}) + "\n" + '{"a": ["abc", "def-audit"], "k": 1}'
    cleaned = redact(line, {**env, "AUDIT_SECRET": SECRET})
    assert "1234567890123" not in cleaned and 'abc", "def-audit' not in cleaned
    assert decodable(cleaned, [SECRET, *env.values()], depth=14) == []


def test_pretty_printed_json_document_is_parsed_as_a_whole():
    # 多行的整份 JSON（缩进写法）整段按结构拆，深层藏着的秘密照样找到，非敏感字段保留
    document = json.dumps({"keep": "diag", "items": [{"text": hidden(10)}, {"n": 2}]}, indent=2)
    assert SECRET not in document and decodable(document, [SECRET], depth=redaction.MAX_VIEWS) == []
    cleaned = redact(document, SECRETS)
    assert decodable(cleaned, [SECRET], depth=16) == []
    parsed = json.loads(cleaned)
    assert parsed["keep"] == "diag" and parsed["items"][1] == {"n": 2}


def test_huge_single_line_is_windowed():
    rng = random.Random(9)
    filler = "x" * (redaction.WINDOW - 7)
    hits = [encode(nest(SECRET, 2, rng), rng) for _ in range(3)]
    text = filler + hits[0] + filler + hits[1] + "y" * 5000 + hits[2] + filler   # 第一处横跨窗口边界
    cleaned = redact(text, SECRETS)
    assert len(text) > 2 * (redaction.WINDOW + redaction.OVERLAP)
    assert decodable(cleaned, [SECRET], depth=4) == [] and cleaned.count("sha256:") == 3
    assert cleaned.startswith("x" * 1000) and cleaned.endswith("x" * 1000)


# ---- 节点全链路：stdout、stderr、backend.jsonl、结构化结果、progress；正常完成与取消落盘 ----

def mixed_body(cancel):
    return "NAMES = " + repr(sorted(SECRETS)) + "\n" + ENCODER + r'''
import random
rng = random.Random(42)
def enc(text):
    out = []
    for ch in text:
        units = ch.encode("utf-16-be").hex()
        pick = ["\\u" + units[i:i + 4] for i in range(0, len(units), 4)]
        options = ["".join(pick)] + ([ch] if ch not in '"\\' and ord(ch) >= 0x20 else []) + (["\\" + ch] if ch in '"\\/' else [])
        out.append(rng.choice(options))
    return "".join(out)
def nest(secret, levels):
    text = secret
    for _ in range(levels):
        text = '{"value":"' + enc(text) + '"}'
    return text
emit(json.dumps({"type": "thread.started", "thread_id": "thread-mixed"}))
emit("raw-stdout-marker")
emit("raw-stderr-marker", stream=sys.stderr)
for level, s in enumerate(secrets, start=2):
    emit('{"type":"item.started","text":"' + enc(nest(s, level)) + '"}')
    emit("stderr nested " + enc(nest(s, level)).replace("\\", "\\u005c"), stream=sys.stderr)
''' + (r'''
emit('{"type":"item.started","text":"' + enc(nest(secrets[0], 3)), end="")
import time
time.sleep(60)
''' if cancel else r'''
emit('{"type":"item.completed","item":{"type":"agent_message","text":"' + enc("summary " + nest(secrets[0], 2)) + '"}}')
emit(json.dumps({"type": "turn.completed", "usage": {}}))
emit('{"type":"item.started","text":"' + enc(nest(secrets[1], 3)), end="")
''')


def leak_report(ctx, extra=()):
    files = {p.name: p.read_text(encoding="utf-8") for p in ctx.node_dir.iterdir() if p.is_file()}
    report = {name: decodable(text, list(SECRETS.values())) for name, text in files.items()}
    for name, value in extra:
        report[name] = decodable(json.dumps(value, ensure_ascii=False), list(SECRETS.values()))
    return files, report


def test_node_success_redacts_every_artifact_and_the_result(context, tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, mixed_body(cancel=False))
    ctx = hermetic(context("agent", {"backend": "codex", "task": "审计", "env": sorted(SECRETS)}), tmp_path, **SECRETS)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    files, report = leak_report(ctx, [("result", result), ("progress", progress)])
    assert report == {name: [] for name in report}
    assert {"stdout", "stderr", "backend.jsonl", "summary"} <= set(files)
    assert "raw-stdout-marker" in files["stdout"] and "raw-stderr-marker" in files["stderr"]
    assert result["output"]["summary"].startswith("summary ") and "thread-mixed" in files["stdout"]


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_cancel_with_mixed_nested_secrets(context, tmp_path, monkeypatch, kind):
    fake_codex(tmp_path, monkeypatch, mixed_body(cancel=True))
    field = "task" if kind == "agent" else "prompt"
    ctx = hermetic(context(kind, {"backend": "codex", field: "审计", "env": sorted(SECRETS)}), tmp_path, **SECRETS)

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
    files, report = leak_report(ctx)
    assert report == {name: [] for name in report}
    assert {"stdout", "stderr", "backend.jsonl"} <= set(files)
    assert "raw-stdout-marker" in files["stdout"] and "raw-stderr-marker" in files["stderr"]
    assert files["stdout"].rstrip().split("\n")[-1].startswith('{"type":"item.started","text":"')   # 半截行留着
    process = json.loads(files["process.json"])
    with pytest.raises(ProcessLookupError):
        os.killpg(process["pgid"], 0)


# ---- R3 复审第二轮：独立审计的深度反例（视图前置过滤跳过了结构递归），转成节点回归 ----

@pytest.mark.parametrize("inner_levels", [7, 8, 9, 12, 15])
def test_independent_review_depth_counterexample(context, tmp_path, monkeypatch, inner_levels):
    # 审计原例：内层用 \u003c 藏起 <，再套 inner_levels-1 层合法 JSON，放进事件的 text；8 层对照、9 层起以前泄漏
    inner = hidden(inner_levels)
    lines = [json.dumps(e) for e in [{"type": "thread.started", "thread_id": "review-depth"},
                                     {"type": "item.started", "text": inner},
                                     {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                                     {"type": "turn.completed", "usage": {}}]]
    total = inner_levels + 1
    assert SECRET not in lines[1] and decodable(lines[1], [SECRET], depth=total + 2) == [SECRET]
    if total > redaction.MAX_VIEWS:
        assert decodable(lines[1], [SECRET], depth=redaction.MAX_VIEWS) == []
    fake_codex(tmp_path, monkeypatch, "\n".join(f"print({line!r}, flush=True)" for line in lines))
    ctx = hermetic(context("agent", {"backend": "codex", "task": "review", "env": ["AUDIT_SECRET"]}), tmp_path,
                   AUDIT_SECRET=SECRET)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result
    files = {p.name: p.read_text() for p in ctx.node_dir.iterdir() if p.is_file()}
    assert {name: recoverable(text, [SECRET]) for name, text in files.items()} == {name: [] for name in files}
    assert {name: decodable(text, [SECRET], depth=total + 4) for name, text in files.items()} == {name: [] for name in files}
    assert decodable(json.dumps([result, progress]), [SECRET], depth=total + 4) == []
    stdout = files["stdout"].split("\n")
    assert [stdout[0], *stdout[2:4]] == [lines[0], *lines[2:4]]          # 没有秘密的行逐字节不变
    value = json.loads(stdout[1])["text"]
    for _ in range(inner_levels):
        value = json.loads(value)["value"]
    assert value == digest(SECRET)                                      # 结构保留，最里层换成摘要


DEEP_BODY = "SECRET = " + repr(SECRET) + "\n" + r'''
import json, sys, time
def nest(text, levels):
    for _ in range(levels):
        text = json.dumps({"value": text})
    return text
def hidden(levels):
    return nest(json.dumps({"value": SECRET}).replace("<", "\\u003c"), levels - 1)
print(json.dumps({"type": "thread.started", "thread_id": "thread-deep"}), flush=True)
print("raw-stdout-marker", flush=True)
print("raw-stderr-marker", file=sys.stderr, flush=True)
print(json.dumps({"type": "item.started", "text": hidden(12)}), flush=True)       # 合法 JSON：按结构一层层拆
print("stderr deep " + hidden(11), file=sys.stderr, flush=True)                   # 解析不了、超过视图上限：整行省略
print("stderr shallow " + hidden(3), file=sys.stderr, flush=True)                 # 视图上限内：定位换摘要
'''


def deep_run(context, tmp_path, monkeypatch, kind, cancel):
    tail = (r'''sys.stdout.write('{"type":"item.started","text":' + json.dumps(hidden(10))[:-1]); sys.stdout.flush()
time.sleep(60)
''' if cancel else r'''print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": hidden(10)}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {}}), flush=True)
''')
    fake_codex(tmp_path, monkeypatch, DEEP_BODY + tail)
    field = "task" if kind == "agent" else "prompt"
    return hermetic(context(kind, {"backend": "codex", field: "审计", "env": ["AUDIT_SECRET"]}), tmp_path,
                    AUDIT_SECRET=SECRET)


def deep_checks(ctx):
    files = {p.name: p.read_text(encoding="utf-8") for p in ctx.node_dir.iterdir() if p.is_file()}
    assert {name: decodable(text, [SECRET], depth=18) for name, text in files.items()} == {name: [] for name in files}
    assert "raw-stdout-marker" in files["stdout"] and "raw-stderr-marker" in files["stderr"]
    stderr = files["stderr"].split("\n")
    assert stderr[1].startswith("[脱敏：转义超过 8 层，无法确认不含秘密")          # 深的那行整行省略
    assert stderr[2].startswith("stderr shallow ") and "sha256:" in stderr[2]   # 浅的那行定位换摘要，其余保留
    return files


def test_node_success_with_secrets_deeper_than_views(context, tmp_path, monkeypatch):
    ctx = deep_run(context, tmp_path, monkeypatch, "agent", cancel=False)
    result, progress = asyncio.run(run(ctx))
    assert result["status"] == "ok", result.get("error")
    files = deep_checks(ctx)
    assert decodable(json.dumps([result, progress]), [SECRET], depth=18) == []
    summary = result["output"]["summary"]                               # 结构化结果：合法 JSON 按结构拆到底
    for _ in range(10):
        summary = json.loads(summary)["value"]
    assert summary == digest(SECRET) and "thread-deep" in files["stdout"]


@pytest.mark.parametrize("kind", ["agent", "judge"])
def test_cancel_with_secrets_deeper_than_views(context, tmp_path, monkeypatch, kind):
    ctx = deep_run(context, tmp_path, monkeypatch, kind, cancel=True)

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
    files = deep_checks(ctx)
    stdout = [line for line in files["stdout"].split("\n") if line]
    assert stdout[-1].startswith("[脱敏：转义超过 8 层")                      # 半截的深层行：整行省略
    process = json.loads(files["process.json"])
    with pytest.raises(ProcessLookupError):
        os.killpg(process["pgid"], 0)
