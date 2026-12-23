#!/usr/bin/env python3
"""创建层评测：每个 supported=true 的夹具，description.md → creator 设计/编译/填空/回读自动模式 → 产物 loop
过 types.validate + graph.check → 与 expected.json 比结构 → must[] 交审计模型判。

  python3 evals/run_eval.py [--model deepseek-v4-flash] [--fixture coding_loop] [--record]
  python3 evals/run_eval.py --model fake          # 回放 fixtures/<loop>/creator_transcript.jsonl，不出网

输出 JSON 报告（stdout），最后一行是成功率。--record 把真实对话（含审计）存成回放文件；
通过的存 creator_transcript.jsonl，没通过的存 creator_transcript.failed.jsonl，不覆盖好的回放。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import hashlib
import importlib
import tomllib
import os
import re
import sys
from collections import Counter
from decimal import Decimal
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))  # 优先用本仓库的 v2 源码，不用机器上的旧包

from pulseloop.authoring import programs
from evals.checks import _output_options, covers, deterministic_checks, expected_errors
from pulseloop.authoring import catalog as C  # noqa: E402
from pulseloop.interfaces import creator  # noqa: E402
from pulseloop.kernel import graph, types  # noqa: E402
from pulseloop.runtime.models.base import ModelResult  # noqa: E402

FIXTURES = ROOT / "evals" / "fixtures"
TRANSCRIPT = "creator_transcript.jsonl"
AUDIT_SYSTEM = ("你是审计员，只看给你的 loop 定义（JSON）。下列断言对这份 loop 是否成立，逐条判 true/false 并给一句理由。"
                '只输出 JSON：{"results": [{"assertion": "断言原文", "ok": true, "reason": "理由"}]}，顺序与输入一致。')


class ReplayModel:
    """按顺序回放录下的模型输出（creator 的每轮 + 审计），用完再调就报错。"""
    default_model = "replay"

    def __init__(self, entries: list[dict]):
        self.queue = [e for e in entries if e.get("role") == "model"]
        self.audits = [e for e in entries if e.get("role") == "audit"]

    async def complete(self, prompt, *, env, model=None, system=None, temperature=1, output_schema=None, timeout=120):
        if not self.queue:
            raise RuntimeError("回放记录用完了")
        e = self.queue.pop(0)
        return ModelResult(e["content"], e.get("usage", {}))


def catalog_for(fixture: Path) -> dict:
    entries = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    installed = {}
    for group, plugins in entries.items():
        installed[group.rsplit(".", 1)[-1]] = []
        for name, target in plugins.items():
            module, cls = target.split(":")
            meta = getattr(importlib.import_module(module), cls).META
            installed[group.rsplit(".", 1)[-1]].append({"name": name, **meta})
    return C.build(installed, C.scan_node_files(fixture))


# ---- 结构比较 ----

def pattern_counts(loop: dict) -> Counter:
    """从边和 retry 反推连接模式：retry 按节点数；check/judge/gate 的 status/verdict 条件与 on_failure 算 branch；
    其余条件（字段、else）算 branch_field；同一 from 多条无条件出边算一次 fanout；其余无条件边算 then。
    branch/branch_field/fanout 按起点节点计数。"""
    nodes, edges = loop.get("nodes", {}), loop.get("edges", [])
    out: Counter = Counter(retry=sum(1 for n in nodes.values() if n.get("retry")))
    plain = Counter(e["from"] for e in edges if "when" not in e)
    seen: set = set()
    for e in edges:
        when, a = e.get("when"), e["from"]
        kind = nodes.get(a, {}).get("kind")
        if when is None:
            name = "fanout" if plain[a] > 1 else "then"
        elif "on_failure" in when or (when.get("field") in ("status", "verdict") and kind in ("check", "judge", "gate")):
            name = "branch"
        else:
            name = "branch_field"
        if name == "then":
            out["then"] += 1
        elif (name, a) not in seen:
            seen.add((name, a))
            out[name] += 1
    return out


def _item(name: str, expected: Any, actual: Any, ok: bool) -> dict:
    return {"item": name, "expected": expected, "actual": actual, "ok": bool(ok)}


def _range(name: str, spec: Any, actual: int) -> dict:
    if isinstance(spec, dict):
        ok = actual >= spec.get("min", actual) and actual <= spec.get("max", actual)
        return _item(name, spec, actual, ok)
    return _item(name, spec, actual, actual == spec)


def _includes(name: str, want: list, have: list, match) -> dict:
    missing = [w for w in want if not any(match(w, h) for h in have)]
    return _item(name, want, have, not missing)


def _path_match(w: str, h: str) -> bool:
    return covers(w, h)


_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def _token_eq(want: str, have: str) -> bool:
    """两个都是十进制数时按数值比（5 与 5.0 相等），否则按原文比。"""
    if _NUMBER.fullmatch(want) and _NUMBER.fullmatch(have):
        return Decimal(want) == Decimal(have)
    return want == have


def _rule_match(w: str, h: Any) -> bool:
    """规则按空白切成词元比：名称必须相等；期望写出的每个参数与实际同位置逐个相等（数值按数值比）；
    期望省略的尾部参数不比。期望写了而实际没有的参数算不符。"""
    if not isinstance(w, str) or not isinstance(h, str):
        return False
    want, have = w.split(), h.split()
    if not want or not have or want[0] != have[0] or len(want) > len(have):
        return False
    return all(_token_eq(a, b) for a, b in zip(want[1:], have[1:]))


def structure(loop: dict, exp: dict) -> list[dict]:
    """与 expected.json 逐项比。不认识的键记 ok=false，提醒补比较逻辑。"""
    invalid = expected_errors(exp)
    if invalid:
        return invalid
    nodes = loop.get("nodes", {})
    kinds = Counter(n["kind"] for n in nodes.values())
    items = []
    for kind, spec in exp.get("nodes", {}).items():
        items.append(_range(f"nodes.{kind}", {k: v for k, v in spec.items() if k != "human"}, kinds[kind]))
        if "human" in spec:
            humans = [i for i, n in nodes.items() if n["kind"] == kind and n.get("params", {}).get("mode") == "human"]
            items.append(_item(f"nodes.{kind}.human", spec["human"], humans, bool(humans) == spec["human"]))
    counts = pattern_counts(loop)
    for name, spec in exp.get("patterns", {}).items():
        items.append(_range(f"patterns.{name}", spec, counts[name]))
    it = loop.get("iteration", {})
    acc = it.get("accept")
    rules = {"accept": acc if isinstance(acc, list) else [acc] if acc is not None else [],
             "pause": it.get("pause", []), "exit": it.get("exit", [])}
    for key, spec in exp.get("iteration", {}).items():
        if key == "max_rounds":
            items.append(_range("iteration.max_rounds", spec, it.get("max_rounds", 1)))
        elif key == "metrics":
            items.append(_range("iteration.metrics", spec, len(it.get("metrics", []))))
        elif key == "accept":
            items.append(_item("iteration.accept", spec, acc, acc is not None))
        elif key.endswith("_includes") and key[:-9] in rules:
            items.append(_includes(f"iteration.{key}", spec, rules[key[:-9]], _rule_match))
        else:
            items.append(_item(f"iteration.{key}", spec, None, False))
    b = loop.get("boundary", {})
    lists = {"write_paths": b.get("write_paths", []), "forbid_paths": b.get("forbid_paths", []),
             "commands_forbid": b.get("commands", {}).get("forbid", []),
             "commands_allow": b.get("commands", {}).get("allow", [])}
    for key, spec in exp.get("boundary", {}).items():
        if key.endswith("_include") and key[:-8] in lists:
            match = _path_match if "paths" in key else ((lambda w, h: h in w) if key == "commands_forbid_include" else (lambda w, h: w == h))
            items.append(_includes(f"boundary.{key}", spec, lists[key[:-8]], match))
        elif key == "network":
            items.append(_item("boundary.network", spec, b.get("network", True), b.get("network", True) == spec))
        elif key == "budget":
            got = b.get("budget", {})
            ok = all(got.get(k, "USD" if k == "currency" else None) == v for k, v in spec.items())
            items.append(_item("boundary.budget", spec, got, ok))
        elif key == "human_required_before":
            got = b.get("human_required_before", [])
            items.append(_item("boundary.human_required_before", spec, got, bool(got) == bool(spec)))
        else:
            items.append(_item(f"boundary.{key}", spec, None, False))
    for key, want in exp.get("publish", {}).items():
        pub = loop.get("publish", {})
        have = pub.get(key, True if key == "require_human" else None)
        items.append(_item("publish." + key, want, have, bool(pub) and have == want))
    if "vars" in exp:
        have = list(loop.get("vars", {}))
        if isinstance(exp["vars"], dict):  # {min: n}：只要求数量，不绑变量名
            items.append(_range("vars", exp["vars"], len(have)))
        else:
            items.append(_includes("vars", exp["vars"], have, lambda w, h: w == h))
    return items


# ---- 审计 ----

def artifact_digest(loop: dict) -> str:
    return hashlib.sha256(json.dumps(loop, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def audit_questions_digest(musts: list[str]) -> str:
    """绑定交给语义审计的断言原文及顺序。"""
    return hashlib.sha256(json.dumps(musts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


async def audit(client: Any, loop: dict, musts: list[str], *, model: str | None) -> tuple[list[dict], dict, str]:
    if not musts:
        return [], {}, ""
    if isinstance(client, ReplayModel):
        entry = client.audits.pop(0) if client.audits else {}
        if entry.get("artifact_digest") != artifact_digest(loop):
            return [{"assertion": m, "ok": False, "reason": "审计不可复用：产物 digest 缺失或不匹配"}
                    for m in musts], {}, ""
        raw = entry["content"]
        bound_questions = entry.get("audit_questions_digest") == audit_questions_digest(musts)
        return _verdicts(raw, musts, allow_positional=bound_questions), dict(entry.get("usage", {})), raw
    prompt = ("## loop\n" + json.dumps(loop, ensure_ascii=False, indent=1) + "\n\n## 断言\n"
              + "\n".join(f"{i + 1}. {m}" for i, m in enumerate(musts)))
    kwargs = {"model": model} if model else {}
    res = await client.complete(prompt, env=dict(os.environ), system=AUDIT_SYSTEM, temperature=0, **kwargs)
    raw = res.content if isinstance(res.content, str) else json.dumps(res.content, ensure_ascii=False)
    return _verdicts(raw, musts), dict(res.usage or {}), raw


def _verdicts(raw: str, musts: list[str], *, allow_positional: bool = True) -> list[dict]:
    """审计输出 → 逐条结果。容忍代码块包裹、顶层直接是列表、ok 写成字符串；条数不对或解析失败一律判 false。"""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        got = json.loads(text)
        got = got.get("results", got) if isinstance(got, dict) else got
        if not isinstance(got, list) or len(got) != len(musts) or not all(isinstance(item, dict) for item in got):
            raise ValueError("审计结果须与断言逐条对应")
        verdicts = []
        for assertion, item in zip(musts, got):
            names = [item[key] for key in ("assertion", "question") if key in item]
            matches = all(name == assertion for name in names) if names else allow_positional
            reason = str(item.get("reason", "")) if matches else "审计不可复用：断言原文不匹配或位置答案未绑定断言列表"
            verdicts.append({"assertion": assertion, "ok": matches and str(item.get("ok")).lower() == "true",
                             "reason": reason})
        return verdicts
    except ValueError:
        return [{"assertion": m, "ok": False, "reason": "审计输出不合格式：" + raw[:200]} for m in musts]


# ---- 主流程 ----

async def simulate_binding(loop: dict, fixture: Path) -> dict:
    schemas, sample_for, errors = _binding_inputs(loop, fixture)
    return await _simulate_binding(loop, schemas, sample_for, errors, fixture=fixture)


def _binding_inputs(loop: dict, fixture: Path):
    from pulseloop.services.simulate import minimal

    errors = programs.check_loop(loop, fixture)
    if errors:
        return {}, None, errors
    try:
        schemas = _program_output_schemas(loop, fixture)
    except (OSError, ValueError, KeyError) as error:
        return {}, None, [str(error)]
    @cache
    def sample_for(node):
        try:
            return minimal(schemas[node])
        except (ValueError, OverflowError, re.error):
            return None

    return schemas, sample_for, []


async def _simulate_binding(loop: dict, schemas: dict, sample_for, errors: list, *,
                            fixture: Path | None = None) -> dict:
    from pulseloop.runtime.support import RuntimeFailure, object_output
    from pulseloop.services.common import Hooks
    from pulseloop.services.simulate import simulate

    if errors:
        return {"ok": False, "errors": errors, "simulation": None}
    outputs = dict.fromkeys(schemas)
    validated = set()

    def validate_dispatched(event, _state):
        node = event.get("node")
        if event["type"] != "node_started" or node not in schemas or node in validated:
            return
        schema = schemas[node]
        sample = sample_for(node)
        try:
            outputs[node] = object_output(sample, schema)
        except (RuntimeFailure, ValueError, re.error) as error:
            alternatives, _ = _output_options(schema, sample, ())
            if not alternatives:
                raise ValueError(f"{node} 的绑定程序缺少合法输出样本（{error}）") from error
            outputs[node] = alternatives[0]
        validated.add(node)

    try:
        # 内存定义没有 loop_dir：传入 program_dir=fixture，并在模拟读取输出前用同一份已解析契约核对真正派发的程序。
        result = await simulate(loop, outputs=outputs, program_dir=fixture,
                                hooks=Hooks(on_event=validate_dispatched) if schemas else None)
        return {"ok": result.status == "success" and not result.errors and not (result.data or {}).get("problems"),
                "errors": result.errors, "simulation": {"status": result.status, **(result.data or {})}}
    except (ValueError, RuntimeError, KeyError) as error:
        return {"ok": False, "errors": [str(error)], "simulation": None}


def minimal_outputs(loop: dict, fixture: Path) -> dict:
    """每个绑了 node_file 的 program 给 output_schema 的最小实例（found 有 default true 即成功路径）。"""
    return _minimal_outputs(_program_output_schemas(loop, fixture))


def _program_output_schemas(loop: dict, fixture: Path) -> dict:
    by_file, schemas = {}, {}
    for nid, node in loop.get("nodes", {}).items():
        params = node.get("params", {})
        if node["kind"] == "program" and "node_file" in params:
            ref = params["node_file"]
            if ref not in by_file:
                by_file[ref] = programs.load_yaml((fixture / ref).read_text(encoding="utf-8"))["output_schema"]
            schemas[nid] = by_file[ref]
    return schemas


def _minimal_outputs(schemas: dict) -> dict:
    from pulseloop.services.simulate import minimal

    return {node: minimal(schema) for node, schema in schemas.items()}


async def review_block_path(loop: dict, fixture: Path) -> bool:
    """连续 block 覆盖每个 judge；必须跑到评审，重试耗尽后结束且没有发布。"""
    from pulseloop.services.simulate import simulate
    judges = [n for n, nd in loop["nodes"].items() if nd["kind"] == "judge"]
    if not judges or not loop.get("publish"):
        return False
    outputs = minimal_outputs(loop, fixture)
    outputs.update({n: {"verdict": "block", "reasons": ["持续拒绝"]} for n in judges})
    try:
        result = await simulate(loop, outputs=outputs, program_dir=fixture)
    except (ValueError, RuntimeError, KeyError):
        return False
    path = (result.data or {}).get("path", [])
    return (result.status == "failure" and not result.errors and not result.data.get("problems")
            and all(any(step.get("node") == n and step["step"] == "run" for step in path) for n in judges)
            and not any(step["step"] == "publish" for step in path))


async def _miss_path(loop: dict, fixture: Path, producer: str) -> bool:
    """模拟必须走到收尾并成功返回 false；收尾输出来自夹具自己的离线 convert 程序。

    只执行受信夹具 scripts/convert.py，不执行模型给出的 argv 或其它外部程序。
    """
    from pulseloop.services.common import Hooks
    from pulseloop.services.simulate import simulate
    sources = [i for i, n in loop["nodes"].items() if n["kind"] == "program" and
               PurePosixPath(n.get("params", {}).get("node_file", "")).name == producer + ".node.yaml"]
    from pulseloop.kernel import scheduler
    from pulseloop.kernel.state import thaw
    # 用粗定位 found=false 的出口识别“没找到”收尾，不绑定节点 id 或 ends。
    miss_targets = set()
    for nid, node in loop["nodes"].items():
        if PurePosixPath(node.get("params", {}).get("node_file", "")).name != "ground_coarse.node.yaml":
            continue
        edges = [e for e in loop["edges"] if e["from"] == nid]
        matched = [e for e in edges if "field" in e.get("when", {}) and
                   scheduler.cond_holds(e["when"], {"found": False})]
        miss_targets.update(e["to"] for e in (matched or [e for e in edges if e.get("when", {}).get("else")]))
    terminals = [i for i, n in loop["nodes"].items() if n["kind"] == "program" and
                 n.get("params", {}).get("node_file") == "scripts/convert.node.yaml" and
                 (i in miss_targets or miss_targets & graph.ancestors(loop, i)) and
                 not any(e["from"] == i for e in loop["edges"])]
    if not sources or not terminals:
        return False
    seen = []
    outputs = minimal_outputs(loop, fixture)
    for n in sources:
        outputs[n] = dict(outputs[n], found=False, reason="离线定位未找到")

    async def observe(event, state):
        seen.append(event)
        if event["type"] != "node_started" or event["node"] not in terminals:
            return
        node = event["node"]
        ancestors = graph.ancestors(loop, node)
        inputs = {n: value for n, value in scheduler.current_outputs(loop, state).items() if n in ancestors}
        proc = await asyncio.create_subprocess_exec(sys.executable, str(fixture / "scripts/convert.py"),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(json.dumps({"inputs": thaw(inputs)}).encode()), 5)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        converted = json.loads(stdout) if proc.returncode == 0 else None
        outputs[node] = (converted if isinstance(converted, dict) and converted.get("found") is False
                         and converted.get("reason") and "x" not in converted and "y" not in converted else "fail")

    try:
        result = await simulate(loop, outputs=outputs, program_dir=fixture, hooks=Hooks(on_event=observe))
    except (ValueError, RuntimeError, KeyError, OSError, asyncio.TimeoutError):
        return False
    finished = [e["payload"] for e in seen if e["type"] == "node_finished" and e["node"] in terminals]
    return (result.status in ("success", "failure") and not result.errors and not result.data.get("problems")
            and bool(finished) and all(p["result"]["status"] == "ok" and
                p["result"]["output"].get("found") is False for p in finished)
            and not any(e["type"] == "node_failed" for e in seen))


async def fine_miss_path(loop: dict, fixture: Path) -> bool:
    return await _miss_path(loop, fixture, "ground_fine")


async def coarse_miss_path(loop: dict, fixture: Path) -> bool:
    return await _miss_path(loop, fixture, "ground_coarse")


SIMULATED_MUST = {
    "review 连续 block 耗尽后不得到达 publish": review_block_path,
    "粗定位 miss 时 not_found 真正执行且成功返回 found=false": coarse_miss_path,
    "精定位重试耗尽后 not_found 真正执行且成功返回 found=false，不输出成功坐标": fine_miss_path,
}


def read_expected(fixture: Path) -> tuple[Any, list[dict]]:
    """读 expected.json 并做格式校验（JSON 与 checks.EXPECTED 闭合字段）。返回 (内容, 错误项)。"""
    try:
        exp = json.loads((fixture / "expected.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return None, [_item("expected", "合法的 JSON 对象", str(error), False)]
    return exp, expected_errors(exp)


def selection_errors(exp: Any) -> list[dict]:
    """批量入口按 supported 与 milestone 选夹具，这两个选择字段必须写明：supported 必填，supported=true 时 milestone 必填。"""
    if not isinstance(exp, dict):
        return []  # 不是对象时 expected_errors 已报
    if "supported" not in exp:
        return [_item("expected.supported", "必填的选择字段（true/false）", None, False)]
    if exp["supported"] is True and "milestone" not in exp:
        return [_item("expected.milestone", "supported=true 时必填的选择字段", None, False)]
    return []


def invalid_result(fixture: Path, errors: list[dict]) -> dict:
    """expected 格式错是评测失败（计入分母与退出码），不是跳过；不调创建层。"""
    return {"fixture": fixture.name, "ok": False, "creator_ok": False, "reason": "expected 无效",
            "validate": [], "structure": errors, "must": [], "turns": 0, "usage": {}, "loop": {},
            "binding": {"ok": False, "errors": ["expected 无效"], "simulation": None}, "prompt_tokens": {}}


async def eval_fixture(fixture: Path, *, model: str, record: bool = False) -> dict:
    exp, invalid = read_expected(fixture)
    if invalid:
        return invalid_result(fixture, invalid)
    description = (fixture / "description.md").read_text(encoding="utf-8")
    if model == "fake":
        path = fixture / TRANSCRIPT
        if not path.exists():
            # 没有回放数据不是 loop 不合格：标 skipped，不计入 passed/total 与退出码
            return {"fixture": fixture.name, "ok": None, "creator_ok": None,
                    "reason": f"没有回放数据（缺 {TRANSCRIPT}），跳过",
                    "validate": [], "structure": [], "must": [], "turns": 0, "usage": {}, "loop": {},
                    "binding": {"ok": None, "errors": [], "simulation": None}, "prompt_tokens": {},
                    "skipped": True}
        entries = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
        client: Any = ReplayModel(entries)
        model_id = None
    else:
        from pulseloop.runtime.models.deepseek import DeepSeekModel
        client, model_id = DeepSeekModel(), model
    out = await creator.create(description, model_client=client, catalog=catalog_for(fixture), model=model_id,
                               program_dir=fixture)
    loop = out.loop
    schema_errs = [e.message for e in types.validate("loop", loop)]
    graph_errs = [] if schema_errs else [f"{e['code']} {e['message']}" for e in graph.check(loop)]
    validation = schema_errs + graph_errs
    assertions = exp.get("must", [])
    items = structure(loop, exp) if not schema_errs else []
    schemas, sample_for, binding_errors = ({}, None, ["定义未通过验证"]) if validation else _binding_inputs(loop, fixture)
    direct = (dict.fromkeys(assertions, False) if validation else
              deterministic_checks(loop, assertions, output_schemas=schemas, bound_sample=sample_for))
    simulated = set()
    for m, result in direct.items():
        if result is None and m in SIMULATED_MUST:
            direct[m] = await SIMULATED_MUST[m](loop, fixture)  # fake 回放同样执行：离线 simulate，不调模型
            simulated.add(m)
    pending = [m for m, result in direct.items() if result is None]
    audited, audit_usage, audit_raw = [], {}, ""
    if pending:
        try:
            audited, audit_usage, audit_raw = await audit(client, loop, pending, model=model_id)
        except Exception as e:  # noqa: BLE001 - 审计失败记进报告，不中断其他夹具
            audited = [{"assertion": m, "ok": False, "reason": f"审计调用失败：{e}"} for m in pending]
    by_assertion = {m["assertion"]: m for m in audited}
    reason = "定义未通过验证" if validation else "确定性检查"
    musts = [by_assertion[m] if direct[m] is None else {
        "assertion": m, "ok": direct[m],
        "reason": "确定性检查（simulate 钉住失败路径）" if m in simulated else reason} for m in assertions]
    binding = await _simulate_binding(loop, schemas, sample_for, binding_errors, fixture=fixture)
    usage = dict(out.usage)
    creator._add_usage(usage, audit_usage)
    ok = (out.ok and not validation
          and all(i["ok"] for i in items) and all(m["ok"] for m in musts) and binding["ok"])
    if record and model != "fake":
        lines = [{"role": "meta", "fixture": fixture.name, "model": model, "protocol": "compile-fill/1", "ok": ok, "artifact_digest": artifact_digest(loop)}] + out.transcript
        if audit_raw:
            lines.append({"role": "audit", "content": audit_raw, "usage": audit_usage,
                          "artifact_digest": artifact_digest(loop), "audit_questions_digest": audit_questions_digest(pending)})
        name = TRANSCRIPT if ok else TRANSCRIPT.replace(".jsonl", ".failed.jsonl")
        (fixture / name).write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return {"fixture": fixture.name, "ok": ok, "creator_ok": out.ok, "reason": out.reason,
            "validate": validation, "structure": items, "must": musts,
            "turns": out.turns, "usage": usage, "loop": loop, "binding": binding, "prompt_tokens": out.prompt_tokens}


def first_failure(result: dict) -> str | None:
    """单个夹具结果里第一个不合格的项（创建、验证、结构、must、绑定依次看），给断言与人看；全合格返回 None。"""
    if not result.get("creator_ok"):
        return f"创建未完成：{result.get('reason')}"
    if result.get("validate"):
        return f"定义未通过验证：{result['validate'][0]}"
    for kind in ("structure", "must"):
        for i in result.get(kind) or []:
            if not i.get("ok"):
                name = i.get("item") or i.get("assertion")
                return f"{kind} 不合格：{name}（期望 {i.get('expected')}，实际 {i.get('actual', i.get('reason'))}）"
    binding = result.get("binding") or {}
    if not binding.get("ok"):
        return f"binding 不合格：{(binding.get('errors') or ['模拟未成功'])[0]}"
    return None if result.get("ok") else "ok=false，但没有不合格的项"


def fixtures(only: str | None, milestone: str = "M1") -> list[Path]:
    """描述、回放、期望任一存在即为候选；先校验 expected（含缺失），再按支持状态与里程碑过滤：
    supported=true 且 expected.milestone 等于 milestone 的夹具；milestone="all" 不按里程碑过滤。
    expected 无效的夹具选择字段不可信，不论里程碑一律选入，由 run 记为失败（不会从分母里消失）。
    退出码只反映当前里程碑：后面里程碑的夹具没有成功回放不算失败。"""
    out = []
    for d in sorted(FIXTURES.iterdir()):
        if not d.is_dir() or (only and d.name != only):
            continue
        if not any((d / marker).exists() for marker in ("description.md", TRANSCRIPT, "expected.json")):
            continue
        spec, errors = read_expected(d)
        if errors or selection_errors(spec):
            out.append(d)
        elif spec["supported"] and (milestone == "all" or spec.get("milestone") == milestone):
            out.append(d)
    return out


async def run(model: str, only: str | None = None, record: bool = False, milestone: str = "M1") -> dict:
    results = []
    for f in fixtures(only, milestone):
        spec, errors = read_expected(f)
        errors = errors or selection_errors(spec)
        results.append(invalid_result(f, errors) if errors else await eval_fixture(f, model=model, record=record))
    scored = [r for r in results if not r.get("skipped")]
    passed = sum(1 for r in scored if r["ok"])
    return {"model": model, "fixtures": results, "passed": passed, "total": len(scored),
            "success_rate": passed / len(scored) if scored else 0.0}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="创建层评测")
    ap.add_argument("--model", default="deepseek-v4-flash", help="模型 id；fake 表示回放 creator_transcript.jsonl")
    ap.add_argument("--fixture", help="只跑这一个夹具")
    ap.add_argument("--record", action="store_true", help="把真实对话存成回放文件")
    ap.add_argument("--milestone", default="M1", help="只评这个里程碑的夹具（M1/M2/M3），all 表示全部")
    args = ap.parse_args(argv)
    if args.fixture and not fixtures(args.fixture, args.milestone):
        print(f"没有 supported=true 且属于里程碑 {args.milestone} 的夹具 {args.fixture}（可加 --milestone all）", file=sys.stderr)
        return 2
    report = asyncio.run(run(args.model, args.fixture, args.record, args.milestone))
    print(json.dumps(report, ensure_ascii=False, indent=1))
    for r in report["fixtures"]:
        if r.get("reason") == "expected 无效":
            print(f"夹具 {r['fixture']} 的 expected.json 无效（计为失败）：" +
                  "；".join(f"{i['item']}：{i['actual']}" for i in r["structure"]), file=sys.stderr)
    skipped = sum(1 for r in report["fixtures"] if r.get("skipped"))
    print(f"成功率 {report['passed']}/{report['total']}" + (f"（{skipped} 个夹具无回放数据，跳过）" if skipped else ""))
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
