"""额度账本的纯函数部分：条目校验、规范行、字节解析。零 IO。

账本是全局、只追加的 jsonl（~/.pulseloop/quota/ledger.jsonl，一行一条 pulseloop.ledger/1 条目），跨运行、跨仓库共享。
读写文件、加锁、fsync 都在 runtime/ledger_io.py：事件日志（store.py）是 fail-closed 的，坏一行就拒绝；
账本是 fail-soft 的，坏账跳过并报告，副作用和等锁归 runtime。这里只放不碰文件的东西：

  check_entry(entry)  过 schema（按 kind 对到具体分支，错误指到字段）并要求所有数都是有限数
  line_of(entry)      一条记录的字节：规范 JSON 加换行
  parse(raw)          账本字节 → LedgerRead(entries, problems)：坏行（含 NaN/Infinity）、不合 schema 的行、
                      末尾没有换行的半行都跳过并在 problems 里报告，不抛
  compact             见 executors.compact（纯函数，不自动执行）
  charge_key/contains/missing  条目身份：带 charge_id 的 charge 按身份认（全局唯一，不分额度源，与 executors.fold
                      一致），其余逐字（补写去重用）
"""
from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import types
from .events import canonical_json
from .executors import normalize_snapshot

SCHEMA = "pulseloop.ledger/1"


class LedgerError(Exception):
    """账本不可用：条目不合法（写入前拒绝），或文件 IO 失败（runtime/ledger_io.py 把 OSError 包成它）。"""


@dataclass(frozen=True)
class LedgerRead:
    entries: list[dict]
    problems: list[dict] = field(default_factory=list)   # {line, kind: torn_tail|bad_json|invalid, detail}


_KIND_DEF = {"charge": "ledger_charge", "exhausted": "ledger_exhausted", "login": "ledger_login",
             "reset": "ledger_reset", "snapshot": "ledger_snapshot"}
_INTEGER_FIELDS = {"charge": ("calls", "round", "attempt"), "exhausted": ("retry_after_seconds",)}


def _non_finite(obj: Any, path: str = "") -> str | None:
    if isinstance(obj, bool):
        return None
    if isinstance(obj, (int, float)):
        try:
            finite = math.isfinite(obj)
        except OverflowError:
            finite = False
        if not finite:
            return path or "/"
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            hit = _non_finite(v, f"{path}/{k}")
            if hit:
                return hit
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            hit = _non_finite(v, f"{path}/{i}")
            if hit:
                return hit
    return None


def check_entry(entry: Any) -> list[str]:
    """过 ledger_entry schema，返回错误描述（空即合法）。按 kind 直接对到具体分支：
    与整体 oneOf 等价（每个分支的 kind 是 const），但错误信息指到具体字段而不是“不满足任何一个分支”。
    schema 的 number 放行 NaN/Infinity/1e400，这里另查：任何位置出现非有限数都不合法。"""
    if not isinstance(entry, Mapping):
        return ["不是对象"]
    kind = entry.get("kind")
    if not isinstance(kind, str):
        return [f"kind 必须是字符串：{kind!r}"]
    d = _KIND_DEF.get(kind)
    if d is None:
        return [f"kind 必须是 {'、'.join(_KIND_DEF)} 之一：{entry.get('kind')!r}"]
    bad = _non_finite(entry)
    if bad:
        return [f"{bad} 不是有限数（NaN/Infinity 不能进账本）"]
    errs = types.validate(f"executors#/$defs/{d}", dict(entry))
    return [f"/{'/'.join(map(str, e.absolute_path))} {e.message}" for e in errs]


def line_of(entry: Mapping) -> bytes:
    """一条记录的字节：规范 JSON 加换行。"""
    return canonical_json(entry) + b"\n"


def charge_key(entry: Mapping) -> str | None:
    """带消费身份的 charge 返回它的 charge_id；其余条目（含没有 charge_id 的旧 charge）返回 None。"""
    return entry.get("charge_id") if entry.get("kind") == "charge" else None


def _legacy_key(value: Any) -> Any:
    """JSON 对象键序无关，数组保持顺序；数值的整数写法等价，布尔值单独匹配。"""
    if isinstance(value, Mapping):
        return (dict, tuple((k, _legacy_key(value[k])) for k in sorted(value)))
    if isinstance(value, (list, tuple)):
        return (type(value), tuple(map(_legacy_key, value)))
    if isinstance(value, bool):
        return (bool, value)
    return value


def _same_boolean_kinds(left: Any, right: Any) -> bool:
    """Python 已判值相等，继续核对其中的布尔值从未与数字抵消。"""
    if left is right:
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if isinstance(left, Mapping):
        return all(_same_boolean_kinds(v, right[k]) for k, v in left.items())
    if isinstance(left, (list, tuple)):
        return all(_same_boolean_kinds(a, b) for a, b in zip(left, right))
    return True


def _same_legacy(left: Mapping, right: Mapping) -> bool:
    return left == right and _same_boolean_kinds(left, right)


def _legacy_bucket(entry: Mapping) -> tuple:
    return entry.get("at"), entry.get("subscription"), entry.get("kind")


def contains(entries: list[Mapping], entry: Mapping) -> bool:
    """账本里是否已有这一条：带 charge_id 的 charge 按身份认（内容不比，额度源也不比：charge_id 全局唯一，
    与 executors.fold 同一个身份，裁定 6），其余逐字相同才算。"""
    key = charge_key(entry)
    if key is None:
        return any(charge_key(e) is None and _same_legacy(e, entry) for e in entries)
    return any(charge_key(e) == key for e in entries)


def missing(present: list[Mapping], items: list[Mapping]) -> list[dict]:
    """items 里 present 还没有的条目（保持顺序）。带 charge_id 的 charge 按身份：present 里有同一身份就算已有，
    items 里同一身份只留第一条——同一次调用写多少遍都只算一次；不同身份即使内容完全相同也都留下。
    其余条目逐字一条抵一条（多重集）：没有身份可认，只能把"写入报错但其实已落盘"的那一条对掉。"""
    if not items:
        return []
    seen = set()
    legacy: dict[tuple, list[Mapping] | Counter] = {}
    for row in present:
        key = charge_key(row)
        if key is None:
            legacy.setdefault(_legacy_bucket(row), []).append(row)
        else:
            seen.add(key)
    out: list[dict] = []
    for entry in items:
        key = charge_key(entry)
        if key is not None:
            if key not in seen:
                seen.add(key)
                out.append(dict(entry))
            continue
        bucket = _legacy_bucket(entry)
        left = legacy.get(bucket)
        if isinstance(left, list) and len(left) > 8:
            # 多条同一时刻的旧行仍需保证匹配成本，整行索引只为这种桶建立。
            legacy[bucket] = left = Counter(map(_legacy_key, left))
        if isinstance(left, Counter):
            identity = _legacy_key(entry)
            if left[identity]:
                left[identity] -= 1
                continue
        elif left:
            for i, row in enumerate(left):
                if _same_legacy(row, entry):
                    left.pop(i)
                    break
            else:
                out.append(dict(entry))
            continue
        out.append(dict(entry))
    return out


class _NonFinite(ValueError):
    pass


def _reject_constant(name: str):
    raise _NonFinite(f"含非有限数 {name}")


def parse(raw: bytes) -> LedgerRead:
    """把账本字节解析成条目与问题。末尾没有换行的一段是崩溃半行：不论它是不是碰巧合法 JSON 都丢弃（和 store 一致）。
    NaN/Infinity（标准库默认放行）在解析时拒绝，1e400 这类溢出成无穷的数由 check_entry 拒绝；都按 invalid 报告。"""
    lines = raw.split(b"\n")
    tail = lines.pop()
    entries: list[dict] = []
    problems: list[dict] = []
    for i, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            obj: Any = json.loads(line, parse_constant=_reject_constant)
        except _NonFinite as e:
            problems.append({"line": i, "kind": "invalid", "detail": f"第 {i} 行不合法：{e}"})
            continue
        except (ValueError, UnicodeError) as e:
            problems.append({"line": i, "kind": "bad_json", "detail": f"第 {i} 行不是合法 JSON：{e}"})
            continue
        errs = check_entry(obj)
        if errs:
            problems.append({"line": i, "kind": "invalid", "detail": f"第 {i} 行不合 schema：" + "；".join(errs)[:300]})
            continue
        # 校验已确认这些 float 有限且为数学整数。number 字段保留原值。
        for key in _INTEGER_FIELDS.get(obj["kind"], ()):
            if isinstance(obj.get(key), float):
                obj[key] = int(obj[key])
        usage = obj.get("usage") or {}
        if isinstance(usage.get("tokens"), float):
            usage["tokens"] = int(usage["tokens"])
        if obj["kind"] == "snapshot":
            obj = normalize_snapshot(obj)
        entries.append(obj)
    if tail.strip():
        problems.append({"line": len(lines) + 1, "kind": "torn_tail",
                         "detail": f"末尾 {len(tail)} 字节没有换行，按崩溃遗留的半行丢弃"})
    return LedgerRead(entries, problems)
