"""从 contracts/*.schema.json 生成 src/pulseloop/kernel/types.py。

用法：
    python3 tools/gen_types.py           # 写出 types.py
    python3 tools/gen_types.py --check   # 只比对，有 diff 退出码 1

生成物是确定的：同样的 schema 跑多少次都一字不差。schema 原文以紧凑 JSON 内嵌进
types.py，所以内核运行时不读 contracts/ 目录。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "contracts"
OUT = ROOT / "src" / "pulseloop" / "kernel" / "types.py"
SCHEMAS = ["loop", "node", "event", "result", "checker", "catalog", "design", "executors"]
META = "https://json-schema.org/draft/2020-12/schema"
WIDTH = 120

# (名字, schema, JSON pointer)。闭集枚举。
ENUMS = [
    ("Kind", "loop", "/$defs/kind"),
    ("EventType", "event", "/$defs/type"),
    ("PauseReason", "event", "/$defs/pause_reason"),
    ("StopReason", "result", "/$defs/stop_reason"),
    ("HumanAction", "event", "/$defs/human_action_kind"),
    ("CheckStatus", "checker", "/properties/status"),
    ("Severity", "checker", "/properties/findings/items/properties/severity"),
    ("JudgeVerdict", "result", "/$defs/out_judge/properties/verdict"),
    ("GateVerdict", "result", "/$defs/out_gate/properties/verdict"),
    ("GateBy", "result", "/$defs/out_gate/properties/by"),
    ("ResultStatus", "result", "/properties/status"),
    ("ErrorKind", "result", "/properties/error/properties/kind"),
    ("SubloopStatus", "result", "/$defs/out_loop/properties/outcome/properties/status"),
    ("Decision", "event", "/$defs/p_decision/properties/action"),
    ("DecisionBy", "event", "/$defs/p_decision/properties/by"),
    ("AcceptedBy", "event", "/$defs/p_round_finished/properties/accepted_by"),
    ("RoundOutcome", "event", "/$defs/p_round_finished/properties/outcome"),
    ("RunStatus", "event", "/$defs/p_run_finished/properties/status"),
    ("Resolution", "event", "/$defs/p_boundary_resolved/properties/resolution"),
    ("Resolver", "event", "/$defs/p_boundary_resolved/properties/resolver"),
    ("ViolationRule", "event", "/$defs/p_violation/properties/violations/items/properties/rule"),
    ("ViolationAction", "event", "/$defs/p_violation/properties/violations/items/properties/action"),
    ("Join", "loop", "/$defs/node/properties/join"),
    ("Ends", "loop", "/$defs/node/properties/ends"),
    ("GateMode", "loop", "/$defs/params_gate/properties/mode"),
    ("GateOnWarn", "loop", "/$defs/params_gate/properties/on_warn"),
    ("GateReason", "loop", "/$defs/params_gate/properties/reason"),
    ("SelectStrategy", "loop", "/$defs/iteration/properties/select/oneOf/0"),
    ("RestartFrom", "loop", "/$defs/iteration/properties/restart/properties/from/oneOf/0"),
    ("MetricGoal", "loop", "/$defs/iteration/properties/metrics/items/properties/goal"),
    ("OnViolation", "loop", "/$defs/boundary/properties/on_violation"),
    ("SkipReason", "executors", "/$defs/skip_reason"),
]

# (名字, schema, JSON pointer)。对象结构，生成 TypedDict。
TYPEDDICTS = [
    ("Design", "design", "/$defs/design"),
    ("DesignStep", "design", "/$defs/step"),
    ("DesignFailure", "design", "/$defs/on_fail"),
    ("DesignCondition", "design", "/$defs/condition"),
    ("DesignAfter", "design", "/$defs/after"),
    ("DesignProgram", "design", "/$defs/program"),
    ("DesignStop", "design", "/$defs/stop"),
    ("DesignBudget", "design", "/$defs/budget"),
    ("DesignBoundary", "design", "/$defs/boundary"),
    ("DesignPublish", "design", "/$defs/publish"),
    ("DesignVar", "design", "/$defs/var"),

    ("Loop", "loop", ""),
    ("VarDecl", "loop", "/properties/vars/additionalProperties"),
    ("Node", "loop", "/$defs/node"),
    ("Retry", "loop", "/$defs/node/properties/retry"),
    ("ParamsAgent", "loop", "/$defs/params_agent"),
    ("ParamsModel", "loop", "/$defs/params_model"),
    ("ParamsProgramNodeFile", "loop", "/$defs/params_program/oneOf/0"),
    ("ParamsProgramArgv", "loop", "/$defs/params_program/oneOf/1"),
    ("Publish", "loop", "/properties/publish"),
    ("PublishedPayload", "event", "/$defs/p_published"),
    ("ParamsCheck", "loop", "/$defs/params_check"),
    ("ParamsJudge", "loop", "/$defs/params_judge"),
    ("ParamsGate", "loop", "/$defs/params_gate"),
    ("ParamsNotify", "loop", "/$defs/params_notify"),
    ("Edge", "loop", "/$defs/edge"),
    ("ConditionEquals", "loop", "/$defs/condition/oneOf/0"),
    ("ConditionIn", "loop", "/$defs/condition/oneOf/1"),
    ("ConditionElse", "loop", "/$defs/condition/oneOf/2"),
    ("ConditionOnFailure", "loop", "/$defs/condition/oneOf/3"),
    ("RuleProgram", "loop", "/$defs/rule/oneOf/1"),
    ("RuleJudge", "loop", "/$defs/rule/oneOf/2"),
    ("Iteration", "loop", "/$defs/iteration"),
    ("Metric", "loop", "/$defs/iteration/properties/metrics/items"),
    ("SelectTop", "loop", "/$defs/iteration/properties/select/oneOf/1"),
    ("SelectIds", "loop", "/$defs/iteration/properties/select/oneOf/2"),
    ("Prune", "loop", "/$defs/iteration/properties/prune"),
    ("Restart", "loop", "/$defs/iteration/properties/restart"),
    ("RestartProgram", "loop", "/$defs/iteration/properties/restart/properties/from/oneOf/1"),
    ("Reentry", "loop", "/$defs/iteration/properties/reentry"),
    ("Boundary", "loop", "/$defs/boundary"),
    ("Commands", "loop", "/$defs/boundary/properties/commands"),
    ("Budget", "loop", "/$defs/boundary/properties/budget"),
    ("UserProgramNodeFile", "loop", "/$defs/user_program/oneOf/0"),
    ("UserProgramArgv", "loop", "/$defs/user_program/oneOf/1"),
    ("ProgramNode", "node", ""),
    ("NodeCommand", "node", "/properties/command"),
    ("Event", "event", ""),
    ("EmptyPayload", "event", "/$defs/p_empty"),
    ("RunStartedPayload", "event", "/$defs/p_run_started"),
    ("RoundStartedPayload", "event", "/$defs/p_round_started"),
    ("NodeStartedPayload", "event", "/$defs/p_node_started"),
    ("NodeProgressPayload", "event", "/$defs/p_node_progress"),
    ("NodeResultPayload", "event", "/$defs/p_node_result"),
    ("RetryPayload", "event", "/$defs/p_retry"),
    ("ViolationPayload", "event", "/$defs/p_violation"),
    ("ViolationItem", "event", "/$defs/p_violation/properties/violations/items"),
    ("PausedPayload", "event", "/$defs/p_paused"),
    ("PauseOption", "event", "/$defs/p_paused/properties/options/items"),
    ("HumanActionPayload", "event", "/$defs/p_human"),
    ("ResumedPayload", "event", "/$defs/p_resumed"),
    ("RoundFinishedPayload", "event", "/$defs/p_round_finished"),
    ("DecisionPayload", "event", "/$defs/p_decision"),
    ("BranchCreatedPayload", "event", "/$defs/p_branch_created"),
    ("RunFinishedPayload", "event", "/$defs/p_run_finished"),
    ("RunTotals", "event", "/$defs/p_run_finished/properties/totals"),
    ("BoundaryResolvedPayload", "event", "/$defs/p_boundary_resolved"),
    ("NodeResult", "result", ""),
    ("ResultError", "result", "/properties/error"),
    ("ModelCall", "result", "/properties/call"),
    ("Usage", "result", "/$defs/usage"),
    ("WorkspaceTrees", "result", "/properties/workspace"),
    ("AgentOutput", "result", "/$defs/out_agent"),
    ("JudgeOutput", "result", "/$defs/out_judge"),
    ("JudgeDecision", "result", "/$defs/out_judge/properties/decision"),
    ("GateOutput", "result", "/$defs/out_gate"),
    ("NotifyOutput", "result", "/$defs/out_notify"),
    ("LoopOutput", "result", "/$defs/out_loop"),
    ("SubloopOutcome", "result", "/$defs/out_loop/properties/outcome"),
    ("CheckerResult", "checker", ""),
    ("Finding", "checker", "/properties/findings/items"),
    ("CheckerInfo", "checker", "/properties/checker"),
    ("Catalog", "catalog", ""),
    ("CatalogNodes", "catalog", "/properties/nodes"),
    ("CatalogNode", "catalog", "/properties/nodes/properties/agent"),
    ("CatalogParam", "catalog", "/properties/nodes/properties/agent/properties/params/items"),
    ("CatalogPatterns", "catalog", "/properties/patterns"),
    ("CatalogPattern", "catalog", "/properties/patterns/properties/then"),
    ("CatalogCommand", "catalog", "/properties/commands/items"),
    ("CatalogTemplate", "catalog", "/properties/templates/items"),
    ("CatalogInstalled", "catalog", "/properties/installed"),
    ("InstalledBackend", "catalog", "/properties/installed/properties/backends/items"),
    ("InstalledModels", "catalog", "/properties/installed/properties/models/items"),
    ("InstalledProvider", "catalog", "/properties/installed/properties/providers/items"),
    ("InstalledChannel", "catalog", "/properties/installed/properties/channels/items"),
    ("InstalledProgram", "catalog", "/properties/installed/properties/programs/items"),
    ("CommandResponse", "catalog", "/$defs/response"),
    ("ResponseError", "catalog", "/$defs/response/properties/errors/items"),
    ("NextStep", "catalog", "/$defs/response/properties/next/items"),
    ("ResponseSummary", "catalog", "/$defs/response/properties/summary"),
    ("ExecutorsConfig", "executors", ""),
    ("Executor", "executors", "/$defs/executor"),
    ("Subscription", "executors", "/$defs/subscription"),
    ("QuotaLimit", "executors", "/$defs/limit"),
    ("SkippedExecutor", "executors", "/$defs/skipped"),
    ("LedgerUsage", "executors", "/$defs/ledger_usage"),
    ("LedgerCharge", "executors", "/$defs/ledger_charge"),
    ("LedgerExhausted", "executors", "/$defs/ledger_exhausted"),
    ("LedgerLogin", "executors", "/$defs/ledger_login"),
    ("LedgerReset", "executors", "/$defs/ledger_reset"),
    ("LedgerSnapshot", "executors", "/$defs/ledger_snapshot"),
    ("LedgerSnapshotWindow", "executors", "/$defs/ledger_snapshot/properties/windows/items"),
    ("ExecutorSelectedPayload", "event", "/$defs/p_executor_selected"),
]

# oneOf 的联合类型：(名字, schema, pointer)。成员按 oneOf 顺序映射。
UNIONS = [
    ("ParamsProgram", "loop", "/$defs/params_program"),
    ("Condition", "loop", "/$defs/condition"),
    ("Rule", "loop", "/$defs/rule"),
    ("UserProgram", "loop", "/$defs/user_program"),
    ("LedgerEntry", "executors", "/$defs/ledger_entry"),
]


def load_all() -> dict[str, dict]:
    return {n: json.loads((CONTRACTS / f"{n}.schema.json").read_text(encoding="utf-8")) for n in SCHEMAS}


def resolve(docs: dict, schema: str, pointer: str):
    node = docs[schema]
    for part in [p for p in pointer.split("/") if p]:
        part = part.replace("~1", "/").replace("~0", "~")
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class Gen:
    def __init__(self, docs: dict):
        self.docs = docs
        self.by_ptr: dict[tuple[str, str], str] = {}
        self.by_content: dict[str, str] = {}
        for name, schema, ptr in ENUMS + TYPEDDICTS + UNIONS:
            node = resolve(docs, schema, ptr)
            assert (schema, ptr) not in self.by_ptr, (schema, ptr)
            self.by_ptr[(schema, ptr)] = name
            key = canon(node.get("enum")) if (name, schema, ptr) in ENUMS else canon(node)
            self.by_content.setdefault(key, name)

    def ref(self, schema: str, ref: str) -> tuple[str, str] | None:
        if ref.startswith(META):
            return None
        target, _, ptr = ref.partition("#")
        if target:
            schema = target.removesuffix(".schema.json").rsplit("/", 1)[-1]
        return schema, ptr

    def named(self, schema: str, ptr: str, node) -> str | None:
        if (schema, ptr) in self.by_ptr:
            return self.by_ptr[(schema, ptr)]
        if isinstance(node, dict) and "enum" in node and canon(node["enum"]) in self.by_content:
            return self.by_content[canon(node["enum"])]
        if isinstance(node, dict) and "properties" in node and canon(node) in self.by_content:
            return self.by_content[canon(node)]
        return None

    def t(self, schema: str, ptr: str, node, top: bool = False) -> str:
        """把一个子 schema 翻成类型表达式。生成的名字一律加引号，避免定义顺序问题。"""
        if not isinstance(node, dict):
            return "Any"
        name = None if top else self.named(schema, ptr, node)
        if name:
            return repr(name)
        if "$ref" in node:
            target = self.ref(schema, node["$ref"])
            if target is None:
                return "dict[str, Any]"
            return self.t(target[0], target[1], resolve(self.docs, *target))
        if "const" in node:
            return f"Literal[{node['const']!r}]"
        if "enum" in node:
            return "Literal[" + ", ".join(repr(v) for v in node["enum"]) + "]"
        if "oneOf" in node or "anyOf" in node:
            key = "oneOf" if "oneOf" in node else "anyOf"
            parts = [self.t(schema, f"{ptr}/{key}/{i}", sub) for i, sub in enumerate(node[key])]
            return union(parts)
        if "allOf" in node and any(isinstance(s, dict) and s.get("$ref", "").startswith(META) for s in node["allOf"]):
            return "dict[str, Any]"
        typ = node.get("type")
        if isinstance(typ, list):
            return union([self.t(schema, ptr, {**node, "type": x}) for x in typ])
        if typ == "string":
            return "str"
        if typ == "integer":
            return "int"
        if typ == "number":
            return "float"
        if typ == "boolean":
            return "bool"
        if typ == "null":
            return "None"
        if typ == "array":
            items = node.get("items")
            return f"list[{self.t(schema, ptr + '/items', items)}]" if items else "list[Any]"
        if typ == "object" or "properties" in node:
            ap = node.get("additionalProperties")
            if isinstance(ap, dict) and "properties" not in node:
                return f"dict[str, {self.t(schema, ptr + '/additionalProperties', ap)}]"
            return "dict[str, Any]"
        return "Any"

    def typeddict(self, name: str, schema: str, ptr: str) -> str:
        node = resolve(self.docs, schema, ptr)
        assert isinstance(node, dict) and (node.get("type") == "object" or "properties" in node or "required" in node), name
        required = set(node.get("required", []))
        lines = []
        doc = node.get("description") or node.get("title")
        lines.append(f"# {schema}.schema.json#{ptr}" + (f"：{first_sentence(doc)}" if doc else ""))
        fields = node.get("properties", {})
        if not fields:
            lines.append(f"{name} = TypedDict({name!r}, {{}})")
            return "\n".join(lines)
        items = []
        for key, sub in fields.items():
            typ = self.t(schema, f"{ptr}/properties/{key}", sub)
            if key not in required:
                typ = f"NotRequired[{typ}]"
            items.append(f"{key!r}: {typ},")
        one = f"{name} = TypedDict({name!r}, {{" + " ".join(items).rstrip(",") + "})"
        if len(one) <= WIDTH:
            lines.append(one)
            return "\n".join(lines)
        # 字段按行宽装箱，控制生成物行数
        lines.append(f"{name} = TypedDict({name!r}, {{")
        row = "   "
        for item in items:
            if len(row) + 1 + len(item) > WIDTH and row.strip():
                lines.append(row)
                row = "   "
            row += " " + item
        lines.append(row)
        lines.append("})")
        return "\n".join(lines)

    def union_def(self, name: str, schema: str, ptr: str) -> str:
        node = resolve(self.docs, schema, ptr)
        parts = [self.t(schema, f"{ptr}/oneOf/{i}", sub) for i, sub in enumerate(node["oneOf"])]
        # 联合类型写在所有 TypedDict 之后，成员可以直接引用，不必加引号
        parts = [p[1:-1] if p.startswith("'") and p.endswith("'") else p for p in parts]
        return f"# {schema}.schema.json#{ptr}\n{name} = {union(parts)}"

    def enum_def(self, name: str, schema: str, ptr: str) -> str:
        node = resolve(self.docs, schema, ptr)
        values = node["enum"]
        lines = [f"class {name}(str, Enum):", f'    """{schema}.schema.json#{ptr}"""']
        for v in values:
            member = "".join(c if c.isalnum() else "_" for c in v).upper()
            lines.append(f"    {member} = {v!r}")
        return "\n".join(lines)


def union(parts: list[str]) -> str:
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return seen[0] if len(seen) == 1 else "Union[" + ", ".join(seen) + "]"


def first_sentence(text: str) -> str:
    for sep in ("。", "\n"):
        if sep in text:
            text = text.split(sep, 1)[0]
    return text.strip()


HEADER = '''"""由 tools/gen_types.py 生成，不手改。

contracts/*.schema.json 的 Python 映像：闭集枚举、主要结构的 TypedDict、内嵌的 schema 原文、
以及 validate()。改 schema 后重新运行 python3 tools/gen_types.py。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from enum import Enum
from functools import cache
from typing import Any, Literal, NotRequired, TypedDict, Union

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from jsonschema_specifications import REGISTRY as _SPECS
from referencing import Registry, Resource
'''

VALIDATE = '''
SCHEMAS: dict[str, dict] = {name: json.loads(text) for name, text in _SCHEMA_TEXT.items()}
SCHEMA_IDS: dict[str, str] = {name: schema["$id"] for name, schema in SCHEMAS.items()}
# 不是独立文件、但常单独校验的子 schema
SUBSCHEMAS: dict[str, tuple[str, str]] = {"response": ("catalog", "/$defs/response")}

FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("date-time")
def _rfc3339(value: object) -> bool:
    """RFC 3339 date-time：日期与时刻由 fromisoformat 核对；时区偏移的小时 00–23、分钟 00–59 单独核对。"""
    if not isinstance(value, str):
        return True
    m = re.fullmatch(r"\\d{4}-\\d{2}-\\d{2}[Tt]\\d{2}:\\d{2}:\\d{2}(\\.\\d+)?(?:[Zz]|[+-](\\d{2}):(\\d{2}))", value)
    if not m:
        return False
    if m.group(2) is not None and (int(m.group(2)) > 23 or int(m.group(3)) > 59):
        return False
    try:
        datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _registry() -> Registry:
    reg = _SPECS
    for name, schema in SCHEMAS.items():
        res = Resource.from_contents(schema)
        reg = reg.with_resource(schema["$id"], res).with_resource(f"{name}.schema.json", res)
    return reg


_REGISTRY = _registry()
_VALIDATORS: dict[str, Draft202012Validator] = {}


# 这三份契约引用 draft 2020-12 元模式；仅它们的动态锚点查询需要预遍历离线资源。
@cache
def _meta_registry() -> Registry:
    return _REGISTRY.crawl()


def validator(schema_name: str) -> Draft202012Validator:
    """schema_name：八份之一（loop node event result checker catalog design executors），或 response，或 "loop#/$defs/edge" 形式。"""
    if schema_name not in _VALIDATORS:
        if schema_name in SUBSCHEMAS:
            base, pointer = SUBSCHEMAS[schema_name]
        else:
            base, _, pointer = schema_name.partition("#")
        if base not in SCHEMA_IDS:
            raise KeyError(f"未知 schema：{schema_name}")
        schema = {"$ref": f"{SCHEMA_IDS[base]}#{pointer}"} if pointer else SCHEMAS[base]
        registry = _meta_registry() if base in ("node", "loop", "catalog") else _REGISTRY
        _VALIDATORS[schema_name] = Draft202012Validator(schema, registry=registry, format_checker=FORMAT_CHECKER)
    return _VALIDATORS[schema_name]


def validate(schema_name: str, obj: object) -> list[ValidationError]:
    """返回全部错误，按位置排序；空列表表示通过。"""
    errors = validator(schema_name).iter_errors(obj)
    return sorted(errors, key=lambda e: ("/".join(str(p) for p in e.absolute_path), e.message))
'''


def render() -> str:
    docs = load_all()
    gen = Gen(docs)
    out = [HEADER]
    out.append("\n# ---- 闭集枚举 ----\n")
    for name, schema, ptr in ENUMS:
        out.append(gen.enum_def(name, schema, ptr) + "\n\n")
    out.append("\n# ---- 结构 ----\n")
    for name, schema, ptr in TYPEDDICTS:
        out.append(gen.typeddict(name, schema, ptr) + "\n\n")
    for name, schema, ptr in UNIONS:
        out.append(gen.union_def(name, schema, ptr) + "\n\n")
    out.append("\n# ---- schema 原文（紧凑 JSON，键序与源文件一致） ----\n")
    out.append("_SCHEMA_TEXT: dict[str, str] = {\n")
    for name in SCHEMAS:
        text = json.dumps(docs[name], ensure_ascii=False, separators=(",", ":"))
        out.append(f"    {name!r}: {text!r},\n")
    out.append("}\n")
    out.append(VALIDATE)
    return "".join(out)


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print(f"{OUT} 与 contracts 不一致，运行 python3 tools/gen_types.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
