"""本机执行者配置的唯一入口：配置文件位置、加载与校验、账本位置、候选执行者的能力判断。

D1（运行时切换）和 D2（创建层与命令）都从这里读配置、问"这个候选能不能用"，不各写一份。
本模块只读文件、查 entry point，不调度、不记账、不切换。

effort 在这里判一层：incapable() 按后端类的 efforts(model) 把不支持该档的候选标成不能用，交给 kernel.executors.select 跳过；
后端类没有 efforts 或查询出错时这里不判。编译期另由 D2 用 catalog.efforts_for 核对；运行时真遇到不支持的 effort，仍由后端报 backend_error。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping

from pulseloop.kernel import types
from pulseloop.kernel.executors import check_config

from . import support
from .ledger_io import DEFAULT_PATH as DEFAULT_LEDGER_PATH

CONFIG_ENV = "PULSELOOP_EXECUTORS"
LEDGER_ENV = "PULSELOOP_LEDGER"
DEFAULT_CONFIG_PATH = Path.home() / ".pulseloop" / "executors.json"


class ExecutorsConfigError(Exception):
    """配置文件存在但不能用。message 已含配置文件路径和逐条问题。"""

    def __init__(self, path: Path, problems: list[str]):
        self.path = path
        self.problems = list(problems)
        super().__init__(f"执行者配置 {path} 不能用：\n" + "\n".join(f"- {p}" for p in self.problems))


def config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    return Path(env).expanduser() if env else DEFAULT_CONFIG_PATH


def ledger_path() -> Path:
    env = os.environ.get(LEDGER_ENV)
    return Path(env).expanduser() if env else DEFAULT_LEDGER_PATH


class _NonFinite(ValueError):
    pass


def _reject_constant(name: str):
    raise _NonFinite(f"含非有限数 {name}")


def _where(parts) -> str:
    out = ""
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out or "（顶层）"


def _numeric_error_path(value: Any, parts: tuple = ()) -> str | None:
    """异常兜底时定位无法转 float 的数字，不替内核做配置判定。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            float(value)
        except (ValueError, OverflowError, TypeError):
            return _where(parts)
    elif isinstance(value, dict):
        for key, item in value.items():
            hit = _numeric_error_path(item, (*parts, key))
            if hit is not None:
                return hit
    elif isinstance(value, list):
        for i, item in enumerate(value):
            hit = _numeric_error_path(item, (*parts, i))
            if hit is not None:
                return hit
    return None


def load_config(path: str | os.PathLike | None = None) -> dict | None:
    """读本机执行者配置。文件不存在返回 None；存在但读不了、JSON 坏、含非有限数、schema 不过、
    跨字段检查有问题都抛 ExecutorsConfigError。"""
    p = Path(path) if path is not None else config_path()
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ExecutorsConfigError(p, [f"读不了文件：{e}"]) from None
    try:
        config: Any = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except _NonFinite as e:
        raise ExecutorsConfigError(p, [f"{e}（NaN、Infinity 不是合法数值）"]) from None
    except (ValueError, UnicodeError) as e:
        raise ExecutorsConfigError(p, [f"不是合法 JSON：{e}"]) from None
    try:
        errors = types.validate("executors", config)
        problems = [] if errors else check_config(config)
    except (ValueError, OverflowError, TypeError) as e:
        parts = getattr(e, "absolute_path", None)
        at = _where(parts) if parts is not None else (_numeric_error_path(config) or _where(()))
        raise ExecutorsConfigError(p, [f"{at}：{type(e).__name__}: {e}"]) from None
    if errors:
        raise ExecutorsConfigError(
            p, [f"{_where(e.absolute_path)}：{e.message}" for e in errors])
    if problems:
        raise ExecutorsConfigError(p, [f"{x['path']}：{x['message']}" for x in problems])
    return config


def _backend_meta(name: str) -> tuple[Mapping | None, str | None]:
    """返回 (META, 不可用的原因)。只加载类取 META，不实例化、不查二进制。"""
    try:
        matches = list(support.entry_points(group="pulseloop.backends", name=name))
    except Exception as e:  # 元数据查询本身坏了，不让它击穿调用方
        return None, f"查不了 {name} 后端：{e}"
    if len(matches) != 1:
        return None, f"本机没装 {name} 后端"
    try:
        cls = matches[0].load()
    except Exception as e:
        return None, f"{name} 后端装了但加载失败：{type(e).__name__}: {e}"
    meta = getattr(cls, "META", None)
    return (meta if isinstance(meta, Mapping) else {}), None


def _backend_efforts(name: str, model: str) -> tuple | None:
    """后端类的 efforts(model)：该模型支持的强度档位。后端没声明这个方法、或查询出错，返回 None（不判断，交给后端运行时报错）。"""
    try:
        cls = list(support.entry_points(group="pulseloop.backends", name=name))[0].load()
        fn = getattr(cls, "efforts", None)
        return tuple(fn(model)) if callable(fn) else None
    except Exception:
        return None


def incapable(candidates: Iterable[Mapping], *, read_only: bool, effort: str | None = None) -> dict[str, str]:
    """候选里不能用的执行者：{标识: 人话理由}，直接交给 kernel.executors.select 的 incapable。
    判三件事：后端没装（找不到 entry point）；要求只读但后端 META.read_only_capable 不为真；
    要求的强度后端类的 efforts(model) 不含。模型级原因（后端缺失、只读不支持）直接记在 backend:model
    并停止该候选后续检查；强度属于候选级，候选自带 effort 时标识是 backend:model@effort（只影响这一档），
    否则是 backend:model（select 先按 label 匹配，没自带 effort 的候选 label 就是不带 @ 的写法）。"""
    result: dict[str, str] = {}
    metas: dict[str, tuple[Mapping | None, str | None]] = {}
    efforts_cache: dict[tuple[str, str], tuple | None] = {}
    for cand in candidates:
        backend, model = cand["backend"], cand["model"]
        key = f"{backend}:{model}"
        if backend not in metas:
            metas[backend] = _backend_meta(backend)
        meta, why = metas[backend]
        if why:
            result.setdefault(key, why)
            continue
        if read_only and not meta.get("read_only_capable"):
            result.setdefault(key, f"{backend} 后端不支持只读模式，不能做只读步骤")
            continue
        wanted = cand.get("effort") or effort
        if wanted:
            ckey = (backend, model)
            if ckey not in efforts_cache:
                efforts_cache[ckey] = _backend_efforts(backend, model)
            supported = efforts_cache[ckey]
            if supported is not None and wanted not in supported:
                target_key = f"{key}@{wanted}" if cand.get("effort") else key
                result.setdefault(target_key, f"{backend}（{model}）不支持 effort={wanted}")
    return result
