"""创建期程序绑定：只读 node_file 和 params_schema，不执行程序。

整串模板的值由运行时绑定，创建期只延后该值的校验；缺字段、未知参数仍拒绝。
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, validators

from ..kernel import types
from ..kernel.graph import output_schema_errors


def _defer_template(check):
    def validate(validator, constraint, instance, schema):
        if isinstance(instance, str) and re.fullmatch(r"{{\s*[^{}]+\s*}}", instance):
            return
        yield from check(validator, constraint, instance, schema)
    return validate


ParamsValidator = validators.extend(Draft202012Validator, {
    name: _defer_template(check) for name, check in Draft202012Validator.VALIDATORS.items()
})


MERGE_TAG = "tag:yaml.org,2002:merge"


class StrictLoader(yaml.SafeLoader):
    """node_file 的 YAML 口径，与 runtime/nodes/program.py 的 UniqueSafeLoader 同一份规则（两层不许互相依赖，
    tests/authoring/test_strict_node_yaml.py 逐例核对两份结论与措辞）：重复键按构造后的值比较（true/True、~/null 也算）、
    合并键 << 拒绝；不可哈希的键交给 SafeLoader 报 YAML 无效。"""

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key_node, _ in node.value:
            line = f"（第 {key_node.start_mark.line + 1} 行）"
            if key_node.tag == MERGE_TAG:
                raise ValueError(f"node_file 不支持 YAML 合并键 <<{line}")
            key = self.construct_object(key_node, deep=deep)
            try:
                seen = key in keys
            except TypeError:
                continue
            if seen:
                raise ValueError(f"node_file 含重复键 {key!r}{line}")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def load_yaml(text: str):
    """严格读 .node.yaml 文本；解析层的问题一律 ValueError（措辞与运行层相同）。"""
    try:
        return yaml.load(text, Loader=StrictLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise ValueError("node_file YAML 无效" + (f"（第 {mark.line + 1} 行）" if mark else "")) from exc


def _error(code: str, message: str, at: str) -> dict:
    return {"code": code, "message": message, "at": at, "fix": "catalog",
            "hint": "按可用程序及 params_schema 修正 node_file/args 后重发"}


class _ProgramFiles:
    """单次校验的文件快照，按文件的设备号和 inode 去重，错误位置仍由每个引用来定。"""

    def __init__(self, directory: Path):
        self.directory = directory
        self.documents: dict[tuple[int, int], tuple[Any, str | None]] = {}
        self.definitions: dict[tuple[int, int], tuple[str | None, str | None]] = {}

    def read(self, ref: str) -> tuple[tuple[int, int] | None, Any, str | None]:
        try:
            # 保留原拼写，让操作系统检查 .. 之前的每个分量，包括路径末尾的 /。
            raw = os.path.join(self.directory, ref)
            info = os.stat(raw)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("node_file 必须指向普通文件")
            identity = info.st_dev, info.st_ino
            if identity not in self.documents:
                text = Path(raw).read_text(encoding="utf-8")
                if not os.path.samestat(info, os.stat(raw)):
                    raise ValueError("读取期间 node_file 已被替换")
                try:
                    entry = load_yaml(text), None
                except ValueError as exc:
                    entry = None, str(exc)
                self.documents[identity] = entry
        except (OSError, ValueError, TypeError) as exc:
            return None, None, str(exc)
        return identity, *self.documents[identity]

    def verify(self, identity: tuple[int, int], doc: Any) -> tuple[str | None, str | None]:
        if identity not in self.definitions:
            errors = types.validate("node", doc)
            schema_error = None
            if not errors:
                try:
                    ParamsValidator.check_schema(doc.get("params_schema", {}))
                except Exception as exc:
                    schema_error = f"params_schema 无效：{type(exc).__name__}: {exc}"
            self.definitions[identity] = (errors[0].message if errors else None, schema_error)
        return self.definitions[identity]


def check(params: dict, directory: Path, *, at: str = "/params",
          available: set[str] | None = None, boundary: dict | None = None,
          _files: _ProgramFiles | None = None) -> list[dict]:
    """检查一个带 node_file 的参数对象；available 给定时精确匹配 catalog 名字。"""
    ref = params.get("node_file")
    if ref is None:
        return []
    if available is not None and ref not in available:
        return [_error("UNKNOWN_PROGRAM", f"程序 {ref!r} 不在 catalog；可用：{', '.join(sorted(available)) or '无'}",
                       at + "/node_file")]
    files = _files if _files is not None else _ProgramFiles(directory)
    identity, doc, read_error = files.read(ref)
    if read_error is not None:
        return [_error("NODE_FILE", f"无法读取程序 {ref!r}：{read_error}", at + "/node_file")]
    definition_error, schema_error = files.verify(identity, doc)
    if definition_error is not None:
        return [_error("NODE_FILE", f"程序 {ref!r} 定义无效：{definition_error}", at + "/node_file")]
    errors = output_schema_errors(doc.get("output_schema"), at + "/node_file/output_schema")
    if doc.get("network") and (boundary or {}).get("network", True) is False:
        errors.append({"code": "NETWORK_CONFLICT", "message": f"程序 {ref!r} 声明要联网，但 boundary.network 是 false",
                       "at": at + "/node_file", "fix": "set boundary.network true",
                       "hint": "或改用不需要联网的程序"})
    if schema_error is not None:
        return errors + [_error("NODE_FILE", schema_error, at + "/node_file")]
    schema = doc.get("params_schema", {})
    try:
        return errors + [_error("PROGRAM_ARGS", e.message, at + "/args" + ''.join('/' + str(p) for p in e.path))
                for e in ParamsValidator(schema, registry=types.validator("node")._registry).iter_errors(params.get("args", {}))]
    except Exception as e:  # JSON Schema 引用解析错误也应成为创建反馈，不发起远程解析。
        return errors + [_error("NODE_FILE", f"params_schema 无效：{type(e).__name__}: {e}", at + "/node_file")]


# 种类默认总时限，口径是 loop.schema 的 timeout_seconds 描述（agent 4 小时，judge/check/program 1 小时，其余 2 分钟），
# 与 runtime/nodes/base.py 的 DEFAULT_TIMEOUT/OTHER_TIMEOUT 同一套；authoring 不许依赖 runtime，这里留一份，
# tests/authoring/test_compile_fix6.py 钉住与 runtime、services/explain 三处一致。
DEFAULT_TIMEOUT = {"agent": 4 * 3600, "judge": 3600, "check": 3600, "program": 3600}
OTHER_TIMEOUT = 120


def own_program(node: dict) -> bool:
    """节点跑的是 node_file 程序（总时限另由程序定义参与）：program 带 node_file，或 script 检查器的 args 带 node_file。
    与运行层取种类默认的条件相同（有 node_file 就不用种类默认）。"""
    params = node.get("params") or {}
    if node.get("kind") == "check" and params.get("provider") == "script":
        params = params.get("args") or {}
    return node.get("kind") in ("program", "check") and isinstance(params, dict) and "node_file" in params


def effective_timeout(node: dict, program_timeout: int | None = None) -> int | None:
    """实际生效的总时限（秒）：node_file 程序取节点显式值与程序定义里短的那个；其余取显式值，没写取种类默认。
    node_file 程序两者都不知道时返回 None。"""
    explicit = node.get("timeout_seconds")
    if own_program(node):
        known = [t for t in (explicit, program_timeout) if t is not None]
        return min(known) if known else None
    return explicit if explicit is not None else DEFAULT_TIMEOUT.get(node.get("kind"), OTHER_TIMEOUT)


def human_seconds(n: int) -> str:
    h, rest = divmod(n, 3600)
    m, s = divmod(rest, 60)
    return "".join(f"{v}{u}" for v, u in ((h, "h"), (m, "m"), (s, "s")) if v) or "0s"


def limit_errors(loop: dict, directory: Path, *, _files: _ProgramFiles | None = None) -> list[dict]:
    """创建期：节点的 idle_timeout_seconds 不得超过实际生效的总时限（显式值、程序定义的值、种类默认里生效的那个）。
    node_file 程序读程序文件的 timeout_seconds；读不了的由 check_loop 报，这里跳过。"""
    errors = []
    files = _files if _files is not None else _ProgramFiles(directory)
    for nid, node in (loop.get("nodes") or {}).items():
        idle = node.get("idle_timeout_seconds") if isinstance(node, dict) else None
        if not isinstance(idle, int):
            continue
        program_timeout, source = None, "节点 timeout_seconds" if "timeout_seconds" in node else f"{node.get('kind')} 的默认值"
        if own_program(node):
            params = node.get("params") or {}
            ref = (params.get("args") or {}).get("node_file") if node.get("kind") == "check" else params.get("node_file")
            _, doc, read_error = files.read(ref)
            if read_error is not None:
                continue
            program_timeout = doc.get("timeout_seconds") if isinstance(doc, dict) else None
            if not isinstance(program_timeout, int):
                continue
            if node.get("timeout_seconds") is None or program_timeout < node["timeout_seconds"]:
                source = f"程序 {ref} 定义的 timeout_seconds"
        total = effective_timeout(node, program_timeout)
        if total is not None and idle > total:
            errors.append({"code": "IDLE_OVER_TIMEOUT",
                           "message": f"{nid} 的 idle={human_seconds(idle)} 比生效的总时限 {human_seconds(total)}（{source}）还长，永远等不到",
                           "at": f"/nodes/{nid}/idle_timeout_seconds", "fix": "catalog",
                           "hint": f"把设计稿里 {nid} 的 idle 改得不超过 {human_seconds(total)}，或删掉 idle 用默认；改设计稿后重新编译"})
    return errors


def reference_holders(loop: dict) -> list[tuple[str, dict]]:
    """契约定义的程序引用位置，(JSON pointer, 带 node_file 的对象)，与运行层解析 node_file 的位置一致
    （services/run.py 的节点参数、services/rounds.py 的 iteration 用户程序）：
    program 节点的 params；check 节点的 params.args（script 等检查器的程序）；iteration 的 decide、
    accept/exit/pause/restart.when 里的 {program} 规则（契约 $defs/rule 的全部使用点）、restart.from.program。
    不递归：program 的 args 是交给程序的业务参数，各处 schema、vars 是数据，里面同名的 node_file 键原样保留。"""
    found = []
    for nid, node in (loop.get("nodes") or {}).items():
        params = node.get("params") if isinstance(node, dict) else None
        if not isinstance(params, dict):
            continue
        if node.get("kind") == "program":
            found.append((f"/nodes/{nid}/params", params))
        elif node.get("kind") == "check" and isinstance(params.get("args"), dict):
            found.append((f"/nodes/{nid}/params/args", params["args"]))
    iteration = loop.get("iteration")
    if isinstance(iteration, dict):
        found.append(("/iteration/decide", iteration.get("decide")))
        restart = iteration.get("restart") if isinstance(iteration.get("restart"), dict) else {}
        slots = [(f"/iteration/{key}", iteration.get(key)) for key in ("accept", "exit", "pause")]
        slots.append(("/iteration/restart/when", restart.get("when")))
        for base, rules in slots:
            for i, rule in enumerate(rules if isinstance(rules, list) else [rules]):
                at = base + (f"/{i}" if isinstance(rules, list) else "")
                found.append((at + "/program", rule.get("program") if isinstance(rule, dict) else None))
        start = restart.get("from")
        found.append(("/iteration/restart/from/program", start.get("program") if isinstance(start, dict) else None))
    return [(at, holder) for at, holder in found if isinstance(holder, dict) and "node_file" in holder]


def check_loop(loop: dict, directory: Path, *, limits: bool = False) -> list[dict]:
    """检查契约定义位置上的每个 node_file。创建期可在同一次读取上检查生效时限。"""
    files = _ProgramFiles(directory)
    errors = []
    for at, holder in reference_holders(loop):
        errors.extend(check(holder, directory, at=at, boundary=loop.get("boundary"), _files=files))
    if limits:
        errors.extend(limit_errors(loop, directory, _files=files))
    return errors
