"""参数模板展开与输入身份。纯函数。

模板：{{vars.X}} {{inputs.NODE.a.b}} {{workspace}} {{run_dir}}，写法与 graph.TEMPLATE 同一个正则。
- 模板独占整个字符串（两边可有空白）时返回原值，保留类型（数字、布尔、对象、列表）。
- 否则做字符串插值：字符串原样，其他值写成紧凑 JSON（true、null、{"a":1}）。
- 递归处理 dict/list；键名为 output_schema 的子树是内嵌 JSON Schema，不展开。
- 引用不存在抛 TemplateError，带模板原文和它在参数里的位置；数组下标只认 ASCII 数字，越界与非法下标同此。
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from .events import digest
from .graph import TEMPLATE, ptr

SKIP_KEYS = frozenset({"output_schema"})


class TemplateError(ValueError):
    def __init__(self, message: str, ref: str, at: str):
        super().__init__(f"{at or '/'}：{{{{{ref}}}}} {message}")
        self.ref, self.at = ref, at


def resolve(ref: str, ctx: Mapping, at: str = "") -> Any:
    """解析一个模板引用（不含花括号）。"""
    if ref in ("workspace", "run_dir"):
        if ref not in ctx:
            raise TemplateError("没有提供", ref, at)
        return ctx[ref]
    head, _, rest = ref.partition(".")
    if head == "vars" and rest and "." not in rest:
        vars_ = ctx.get("vars", {})
        if rest not in vars_:
            raise TemplateError("变量没有值", ref, at)
        return vars_[rest]
    if head == "inputs" and rest:
        node, *path = rest.split(".")
        inputs = ctx.get("inputs", {})
        if node not in inputs:
            raise TemplateError(f"{node} 没有输出可读（不是本节点实际走过的上游）", ref, at)
        value = inputs[node]
        for i, seg in enumerate(path):
            if isinstance(value, Mapping) and seg in value:
                value = value[seg]
            elif isinstance(value, (list, tuple)) and seg.isascii() and seg.isdigit() and int(seg) < len(value):
                # 下标只认 ASCII 数字（"²" 也过 isdigit），其余与越界同一口径抛 TemplateError（B-10）
                value = value[int(seg)]
            else:
                raise TemplateError(f"{node} 的输出里没有 {'.'.join(path[:i + 1])}", ref, at)
        return value
    raise TemplateError("不是可用的模板", ref, at)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(_plain(value), ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _plain(value: Any) -> Any:
    """State 里的输出是冻结的（MappingProxyType、tuple），转回普通 JSON 值。"""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def expand(value: Any, ctx: Mapping, at: str = "") -> Any:
    """展开 value 里的全部模板。ctx = {vars, inputs: {node: output}, workspace, run_dir}。"""
    if isinstance(value, str):
        whole = TEMPLATE.fullmatch(value.strip())
        if whole:
            return _plain(resolve(whole.group(1), ctx, at))
        return TEMPLATE.sub(lambda m: _text(resolve(m.group(1), ctx, at)), value)
    if isinstance(value, Mapping):
        return {k: (_plain(v) if k in SKIP_KEYS else expand(v, ctx, at + ptr(k))) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [expand(v, ctx, at + ptr(i)) for i, v in enumerate(value)]
    return value


def input_digest(node_def: Mapping, params_expanded: Any, inputs: Mapping, vars: Mapping,
                 tree_before: str | None, env_values: Mapping[str, str]) -> str:
    """输入身份 = {node 定义, 展开后的 params, inputs, vars, tree_before, env 值} 规范 JSON 的 sha256。
    env 值只进 digest，不进日志。工作区变了（tree_before）身份就变。"""
    return digest({"node": _plain(node_def), "params": _plain(params_expanded), "inputs": _plain(inputs),
                   "vars": _plain(vars), "tree_before": tree_before, "env": _plain(env_values)})
