"""reducer：事件日志 → 状态。纯函数，不做 IO。

State 是 frozen dataclass，字段里的容器全部深冻结（dict → MappingProxyType，list → tuple），
所以没人能原地改状态。to_plain 给 inspect/demo 等消费者提供可 JSON 序列化的独立投影。

规则（违反即抛 ReduceError，store 在写盘前先 reduce，所以非法事件进不了日志）：
- 幂等：id 已见过的事件原样返回 state。
- seq 必须连续：等于 last_seq + 1。
- 第一个事件必须是 run_started；之后的 run_started 只能是 resume（resumed_from_seq == last_seq）。
- run_finished 之后任何新事件抛 TerminalError。
- node_finished/node_failed 外层 node/attempt 必须等于 result 内的，且对应已 node_started、还在跑的同一尝试，
  result.input_digest 等于 node_started 登记的值（结果绑定输入）。
- 用量只从 node_progress、node_finished/node_failed 的 result.usage、run_finished.totals 来。
  usage 是该次尝试到此刻的累计值，按字段合并：后报里有的字段覆盖，没有的保留旧值。按节点、支线、运行更新小计。
  cost 按币种精确累加，放在 costs 里；浮点列保留从左向右的原累加顺序。
- run_finished status=success 必须至少有一轮 round_finished outcome=success；stop_reason 为 rounds 或 budget 时
  还必须至少有一轮 accepted=true（R43）。
- 事件 id 必须是字符串。挂节点的 paused 核对定义节点与当前尝试号；retry_scheduled 的触发者本轮最近一次已结束的
  尝试是失败、对应配额没用完，业务失败的重试回到触发者的 retry.from；带轮号的事件轮号是该支线已开始的轮，attempt
  不跳号；接纳一轮时（给了 loop）该支线本轮没有可派发的节点，调度器也未判失败（J 线封闭清单，docs/decisions/2026-11-17-kernel-log6.md，
  T 线补的两条见 docs/decisions/2026-11-18-smallfix6.md；这些新核对在事件原有处理之后做）。
"""
from __future__ import annotations

import decimal
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, fields, replace
from types import MappingProxyType  # 标准库 types，不是 kernel/types.py
from typing import Any, Iterable, Mapping

from .events import digest

EMPTY: Mapping = MappingProxyType({})
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens", "seconds")
# 回答暂停的动作（schema 要求必带 pause_seq）
ANSWERS = {"approve", "reject", "select", "allow", "revert_files", "reject_round", "continue"}
RESOLUTIONS = {"allow", "revert_files", "reject_round"}
INFRA_ERROR_KINDS = frozenset({"backend_error", "provider_error", "invalid_output", "timeout", "idle_timeout", "killed"})
# 额度用完/限流：不在 INFRA_ERROR_KINDS 里——不消耗 infra_retries、不原地重跑，也不走 retry.from
# （回去让同一执行者重做没有意义）。它是终结失败，只走失败边（on_failure）；唯一的例外是带 params.executors 的节点：
# 可以发 retry_scheduled(switch=true) 换下一个候选原地重跑自身，次数另记 switches，上限是候选数。
# scheduler 只为这种节点排 switch 重试；reducer 拒绝其余以它为触发的 retry_scheduled（日志层兜底）。
QUOTA_ERROR_KINDS = frozenset({"quota_exhausted"})


class ReduceError(ValueError):
    """事件与当前状态不相容。"""


class TerminalError(ReduceError):
    """run 已结束，终态不可逆。"""


def freeze(x: Any) -> Any:
    if isinstance(x, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in x.items()})
    if isinstance(x, (list, tuple)):
        return tuple(freeze(v) for v in x)
    return x


def thaw(x: Any) -> Any:
    if isinstance(x, Mapping):
        return {k: thaw(v) for k, v in x.items()}
    if isinstance(x, (tuple, _Rounds)):
        return [thaw(v) for v in x]
    return x


def assoc(m: Mapping, key: Any, value: Any) -> Mapping:
    return MappingProxyType({**m, key: value})


def _empty() -> Mapping:
    return EMPTY


@dataclass(frozen=True, slots=True)
class _Buckets:
    children: Mapping


def _lookup(tree: Mapping | _Buckets, key: Any, code: int) -> Any:
    while isinstance(tree, _Buckets):
        tree = tree.children.get(code & 63, EMPTY)
        code >>= 6
    return tree[key]


def _insert(tree: Mapping | _Buckets, key: Any, value: Any, code: int, depth: int = 0) -> Mapping | _Buckets:
    if not isinstance(tree, _Buckets):
        if len(tree) < 64 or key in tree or depth >= 11:
            return assoc(tree, key, value)
        # Only a full leaf grows a new level. Colliding Python hashes stay in a leaf.
        grown = _Buckets(EMPTY)
        for k, v in tree.items():
            grown = _insert(grown, k, v, hash(k) >> (6 * depth), depth)
        tree = grown
    bucket = code & 63
    child = _insert(tree.children.get(bucket, EMPTY), key, value, code >> 6, depth + 1)
    return _Buckets(assoc(tree.children, bucket, child))


@dataclass(frozen=True, slots=True)
class _Key:
    key: Any
    previous: _Key | None


@dataclass(frozen=True, slots=True, eq=False)
class _Index(Mapping):
    """有序持久映射：修改只复制哈希路径及一个叶桶，旧版本共享其余内容。"""
    tree: Mapping | _Buckets = field(default_factory=_empty)
    tail: _Key | None = None
    size: int = 0

    def entry(self, key: Any) -> tuple[int, Any]:
        return _lookup(self.tree, key, hash(key))

    def __getitem__(self, key: Any) -> Any:
        return self.entry(key)[1]

    def __contains__(self, key: Any) -> bool:
        try:
            self.entry(key)
        except KeyError:
            return False
        return True

    def __len__(self) -> int:
        return self.size

    def __iter__(self):
        keys = []
        tail = self.tail
        while tail is not None:
            keys.append(tail.key)
            tail = tail.previous
        return reversed(keys)

    def set(self, key: Any, value: Any) -> _Index:
        try:
            position, _ = self.entry(key)
        except KeyError:
            return _Index(_insert(self.tree, key, (self.size, value), hash(key)),
                          _Key(key, self.tail), self.size + 1)
        return _Index(_insert(self.tree, key, (position, value), hash(key)), self.tail, self.size)


@dataclass(frozen=True, slots=True, eq=False)
class _Rounds(Sequence):
    records: Mapping | _Buckets = field(default_factory=_empty)
    size: int = 0

    def __len__(self) -> int:
        return self.size

    def __getitem__(self, index):
        if isinstance(index, slice):
            return tuple(self[i] for i in range(*index.indices(len(self))))
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        return _lookup(self.records, index, index)

    def __iter__(self):
        return (self[i] for i in range(len(self)))

    def __eq__(self, other):
        if isinstance(other, (_Rounds, tuple)):
            return tuple(self) == tuple(other)
        return NotImplemented

    def set(self, index: int, record: Mapping) -> _Rounds:
        return _Rounds(_insert(self.records, index, record, index), max(self.size, index + 1))


@dataclass(frozen=True)
class State:
    status: str = "empty"                 # empty | running | paused | finished
    last_seq: int = 0
    seen: Mapping = field(default_factory=_empty)       # 事件 id → seq
    run: Mapping | None = None            # run_id loop_name loop_digest vars workspace baseline_commit started_at resumed_from_seq
    round: int = 0                        # 最近一个事件的轮次
    branch: str | None = None             # 最近一个事件的支线
    nodes: Mapping = field(default_factory=_empty)      # branch → node → {status attempts last_result usage ...}，每轮重置
    pause: Mapping | None = None          # seq round branch reason prompt options frontier answer answer_seq
    human: tuple = ()                     # 人工动作历史
    rounds: Sequence = field(default_factory=_Rounds)                    # 每轮：round branch base_commit base_tree parent_round finished outcome tree accepted accepted_by commit metrics
    frontier: tuple = ()                  # 活着的支线，按创建顺序
    pruned: tuple = ()
    selection: tuple | None = None        # 最近一次人选的支线
    ledger: Mapping = field(default_factory=_Index)     # branch → "round/node/attempt" → 该尝试最近上报的 usage
    usage_by_branch: Mapping = field(default_factory=_Index)
    usage: Mapping = field(default_factory=_empty)
    violations: tuple = ()                # seq round branch node attempt diff_digest violations resolver resolution reverted resolved_seq
    last_decision: Mapping | None = None
    result: Mapping | None = None         # run_finished：status stop_reason outcome rounds
    branches: Mapping = field(default_factory=_empty)   # branch → {created_commit, from_branch, from_round, created_seq}
    published: tuple = ()                 # seq round branch to source commit previous

    _round_indices: _Index = field(default_factory=_Index, repr=False, compare=False)
    _active_rounds: _Index = field(default_factory=_Index, repr=False, compare=False)
    _max_round: int = field(default=1, repr=False, compare=False)
    _branch_usage: _Index = field(default_factory=_Index, repr=False, compare=False)
    _usage_by_node: _Index = field(default_factory=_Index, repr=False, compare=False)
    _run_usage: _UsageGroup = field(default_factory=lambda: _EMPTY_USAGE, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.seen, (_Index, MappingProxyType)):
            object.__setattr__(self, "seen", MappingProxyType(dict(self.seen)))
        if not isinstance(self.ledger, _Index) or (self._run_usage is _EMPTY_USAGE and self.ledger):
            books, branches, nodes, run = _restore_usage(self.ledger)
            object.__setattr__(self, "ledger", books)
            object.__setattr__(self, "_branch_usage", branches)
            object.__setattr__(self, "_usage_by_node", nodes)
            object.__setattr__(self, "_run_usage", run)
        if not isinstance(self.usage_by_branch, _Index):
            summaries = _Index()
            for branch, summary in self.usage_by_branch.items():
                summaries = summaries.set(branch, freeze(summary))
            object.__setattr__(self, "usage_by_branch", summaries)
        # 保留由调用方直接用轮记录构造 State 的方式；reducer 路径已经带有索引。
        if isinstance(self.rounds, _Rounds) and (self._round_indices or not self.rounds):
            return
        rounds, indices, active = _Rounds(), _Index(), _Index()
        for i, r in enumerate(self.rounds):
            rounds = rounds.set(i, freeze(r))
            indices = indices.set((r["branch"], r["round"]), i)
            if not r["finished"]:
                active = active.set(r["branch"], i)
        object.__setattr__(self, "rounds", rounds)
        object.__setattr__(self, "_round_indices", indices)
        object.__setattr__(self, "_active_rounds", active)
        object.__setattr__(self, "_max_round", max((r["round"] for r in rounds), default=1))

    def active_round(self, branch: str) -> Mapping | None:
        index = self._active_rounds.get(branch)
        return self.rounds[index] if index is not None else None

    def spent(self, currency: str) -> int | decimal.Decimal:
        if self.status != "finished" and self._run_usage.book:
            return self._run_usage.total.get("costs", EMPTY).get(currency, 0)
        # 终态以 run_finished.totals 为准，未提供尝试的 State 使用公开用量。
        return decimal.Decimal(str(self.usage.get("costs", EMPTY).get(currency, 0)))

    def open_violations(self, branch: str) -> tuple:
        """该支线上还没有 boundary_resolved 的越界（seq 列表）。存在时不能接纳本轮。"""
        return tuple(v["seq"] for v in self.violations if v["branch"] == branch and v["resolution"] is None)

    @property
    def stop_reason(self) -> str | None:
        return self.result["stop_reason"] if self.result else None

    def node(self, name: str, branch: str | None = None) -> Mapping | None:
        return self.nodes.get(branch or self.branch or "", EMPTY).get(name)

    def round_record(self, round: int, branch: str) -> Mapping | None:
        i = _round_index(self, round, branch)
        return self.rounds[i] if i >= 0 else None


def to_plain(state: State) -> dict:
    return {f.name: thaw(getattr(state, f.name)) for f in fields(State) if not f.name.startswith("_")}


# ---- 用量 ----

# 有限 JSON 整数至多 4300 位（Python 解析上限），float 的最短表示跨度不到 700 位。
_AMOUNT_CONTEXT = decimal.Context(prec=6000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _usage_fields(item: Mapping) -> Mapping:
    out = {}
    for k in USAGE_KEYS:
        if k in item:
            v = item[k]
            if isinstance(v, float) and not math.isfinite(v):
                raise ReduceError(f"{k} 用量超出有限 JSON 数范围")
            out[k] = v
    if "cost" in item:
        value = item["cost"]
        if isinstance(value, float) and not math.isfinite(value):
            raise ReduceError("cost 用量超出有限 JSON 数范围")
        out["costs"] = MappingProxyType({item.get("currency", "USD"):
                                         value if isinstance(value, int) and not isinstance(value, bool)
                                         else decimal.Decimal(repr(value))})
    return MappingProxyType(out)


def _add_number(left: Any, right: Any, key: str) -> Any:
    try:
        total = left + right
    except OverflowError:
        raise ReduceError(f"{key} 累计用量超出有限 JSON 数范围") from None
    if isinstance(total, float) and not math.isfinite(total):
        raise ReduceError(f"{key} 累计用量超出有限 JSON 数范围")
    return total


def _add_usage(left: Mapping, right: Mapping) -> Mapping:
    """合并小计。金额用 Decimal 或原精度 int，键序与顺序遍历原记录相同。"""
    result = {k: v for k, v in left.items() if k != "costs"}
    for k, v in right.items():
        if k != "costs":
            result[k] = _add_number(result.get(k, 0), v, k)
    costs = dict(left.get("costs", EMPTY))
    for currency, amount in right.get("costs", EMPTY).items():
        costs[currency] = costs.get(currency, 0) + amount
    if costs:
        result["costs"] = MappingProxyType(costs)
    return MappingProxyType(result)


def _json_usage(total: Mapping) -> Mapping:
    for k in USAGE_KEYS:
        if k in total:
            v = total[k]
            if isinstance(v, float) and not math.isfinite(v):
                raise ReduceError(f"{k} 累计用量超出有限 JSON 数范围")
    costs = {}
    for currency, value in total.get("costs", EMPTY).items():
        amount = float(value) if isinstance(value, decimal.Decimal) else value
        if isinstance(amount, float) and not math.isfinite(amount):
            raise ReduceError(f"{currency} 费用总额超出有限 JSON 数范围")
        costs[currency] = amount
    return assoc(total, "costs", MappingProxyType(costs)) if costs else total


def sum_usage(items: Iterable[Mapping]) -> Mapping:
    """用量按字段求和。费用由最短十进制表示精确累加，投影仍为原整数或最接近的有限 float。"""
    total = EMPTY
    with decimal.localcontext(_AMOUNT_CONTEXT):
        for item in items:
            total = _add_usage(total, _usage_fields(item))
    return _json_usage(total)


@dataclass(frozen=True, slots=True)
class _UsageTree:
    total: Mapping
    left: _UsageTree | None = None
    right: _UsageTree | None = None


def _update_usage(tree: _UsageTree | None, size: int, index: int, value: Mapping) -> _UsageTree:
    if size == 1:
        return _UsageTree(value)
    half = size // 2
    left, right = (tree.left, tree.right) if tree else (None, None)
    if index < half:
        left = _update_usage(left, half, index, value)
    else:
        right = _update_usage(right, half, index - half, value)
    total = _add_usage(left.total if left else EMPTY, right.total) if right else left.total
    return _UsageTree(total, left, right)


@dataclass(frozen=True, slots=True)
class _UsageGroup:
    """按账本位置汇总尝试；后报替换原位置，树上只更新受影响的小计。"""
    book: _Index = field(default_factory=_Index)
    tree: _UsageTree | None = None
    capacity: int = 1
    total: Mapping = field(default_factory=_empty)
    before_last: Mapping = field(default_factory=_empty)

    def set(self, key: str, item: Mapping, parts: Mapping) -> _UsageGroup:
        size = len(self.book)
        index, old = self.book.entry(key) if key in self.book else (size, EMPTY)
        book = self.book.set(key, item)
        tree, capacity = self.tree, self.capacity
        if index == capacity:
            tree, capacity = _UsageTree(tree.total, tree), 2 * capacity
        tree = _update_usage(tree, capacity, index, parts)

        # seconds（以及旧日志里的整值 float token）保持原先从左到右的 +。
        # 新增或覆盖最后一项可复用前缀；只有历史位置改动的浮点列需要按原顺序重算。
        total = dict(tree.total)
        last = book[book.tail.key]
        if index == len(book) - 1:
            prefix = self.total if index == size else self.before_last
            for k in USAGE_KEYS:
                if isinstance(total.get(k), float):
                    total[k] = _add_number(prefix.get(k, 0), item[k], k) if k in item else prefix[k]
        else:
            prefix = {}
            for k in USAGE_KEYS:
                if k not in total:
                    continue
                if not isinstance(total[k], float):
                    prefix[k] = total[k] - last.get(k, 0)
                elif old.get(k) == item.get(k) and type(old.get(k)) is type(item.get(k)):
                    total[k], prefix[k] = self.total[k], self.before_last.get(k, 0)
                else:
                    subtotal = 0
                    for i, v in enumerate(book.values()):
                        if i == len(book) - 1:
                            prefix[k] = subtotal
                        if k in v:
                            subtotal = _add_number(subtotal, v[k], k)
                    total[k] = subtotal
        return _UsageGroup(book, tree, capacity, MappingProxyType(total), MappingProxyType(dict(prefix)))


_EMPTY_USAGE = _UsageGroup()


def _ordered_branch_usage(total: Mapping) -> Mapping:
    # 运行投影历来以 USAGE_KEYS 的顺序从各支线取值。
    return MappingProxyType({k: total[k] for k in (*USAGE_KEYS, "costs") if k in total})


def _restore_usage(ledger: Mapping) -> tuple[_Index, _Index, _Index, _UsageGroup]:
    """从公开账本依原始顺序重建小计，保留公开的用量投影。"""
    books, branches, nodes = _Index(), _Index(), _Index()
    run = _EMPTY_USAGE
    with decimal.localcontext(_AMOUNT_CONTEXT):
        for branch, attempts in ledger.items():
            group = _EMPTY_USAGE
            for attempt, raw in attempts.items():
                item = freeze(raw)
                parts = _usage_fields(item)
                group = group.set(attempt, item, parts)
                node_key = (branch, attempt.rpartition("/")[0])
                node_group = nodes.get(node_key, _EMPTY_USAGE)
                nodes = nodes.set(node_key, node_group.set(attempt, item, parts))
            books = books.set(branch, group.book)
            branches = branches.set(branch, group)
            ordered = _ordered_branch_usage(group.total)
            run = run.set(branch, ordered, ordered)
    return books, branches, nodes, run


def _int_key(value: Any, what: str) -> int:
    """将轮号或尝试号归一为 int，防止 1 与 1.0 生成不同账本键导致重复计费。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReduceError(f"{what} 必须是整数，收到 {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ReduceError(f"{what} 必须是有限整数，收到 {value!r}")
        return int(value)
    return value


def _with_usage(s: State, ev: Mapping, usage: Mapping) -> dict:
    """合并一次尝试的累计上报，更新节点、支线与运行三份小计。"""
    b, node = ev["branch"], ev["node"]
    rnd = _int_key(ev["round"], "round")
    attempt = _int_key(ev["attempt"], "attempt")
    prefix = f"{rnd}/{node}"
    key = f"{prefix}/{attempt}"
    group = s._branch_usage.get(b, _EMPTY_USAGE)
    item = MappingProxyType({**group.book.get(key, EMPTY), **usage})
    node_key = (b, prefix)
    node_group = s._usage_by_node.get(node_key, _EMPTY_USAGE)
    with decimal.localcontext(_AMOUNT_CONTEXT):
        parts = _usage_fields(item)
        group = group.set(key, item, parts)
        node_group = node_group.set(key, item, parts)
        ordered = _ordered_branch_usage(group.total)
        run_group = s._run_usage.set(b, ordered, ordered)
    return {
        "ledger": s.ledger.set(b, group.book),
        "usage_by_branch": s.usage_by_branch.set(b, _json_usage(group.total)),
        "usage": _json_usage(run_group.total),
        "_branch_usage": s._branch_usage.set(b, group),
        "_usage_by_node": s._usage_by_node.set(node_key, node_group),
        "_run_usage": run_group,
        "_node_usage": _json_usage(node_group.total),
    }


# ---- 辅助 ----

def _round_index(s: State, round: int, branch: str) -> int:
    return s._round_indices.get((branch, round), -1)


def _require_round(s: State, ev: Mapping) -> int:
    i = _round_index(s, ev["round"], ev["branch"])
    if i < 0 or s.rounds[i]["finished"]:
        raise ReduceError(f"支线 {ev['branch']} 上第 {ev['round']} 轮不在进行中，不能接受 {ev['type']}")
    return i


# since：最近一次 node_started/node_skipped 的 seq；retry_seq：最近一次以它为目标的 retry_scheduled 的 seq。
# scheduler 用两者判断下游结果是否因上游重跑而作废。override：人对挂在本节点上的暂停的回答（带 attempt 与 seq）。
# tree_before：node_started 登记的尝试起始工作树（中断恢复按它回滚）；finished_seq：最近一次结束事件的 seq
# （终点冲突时按它取最先完成的 ends 节点）。
NEW_NODE = freeze({"status": "pending", "attempts": 0, "next_attempt": None, "last_result": None,
                   "usage": {}, "input_digest": None, "session_id": None, "note": None,
                   "since": None, "retry_seq": None, "override": None, "retries": 0,
                   "tree_before": None, "finished_seq": None})
# retries：本轮里以本节点为触发者排过几次业务重试；infra_retries 是基础设施原地重跑计数，
# switches 是额度用完后换执行者重跑的次数（上限是 params.executors 的候选数）；两者都只在首次出现后写进节点投影，
# 旧快照与没有这类重跑的回放形状不变。都不按会被作废抬高的 attempts 算。


def _get_node(s: State, ev: Mapping) -> Mapping:
    return s.nodes.get(ev["branch"], EMPTY).get(ev["node"], NEW_NODE)


def _put_node(s: State, ev: Mapping, ns: Mapping, **changes: Any) -> Mapping:
    ns = MappingProxyType({**ns, **{k: freeze(v) for k, v in changes.items()}})
    return assoc(s.nodes, ev["branch"], assoc(s.nodes.get(ev["branch"], EMPTY), ev["node"], ns))


def _not_stale(ns: Mapping, ev: Mapping) -> None:
    a = ev["attempt"]
    if a < ns["attempts"]:
        raise ReduceError(f"{ev['node']} 已到第 {ns['attempts']} 次尝试，第 {a} 次的 {ev['type']} 过期")
    if a == ns["attempts"] and ns["status"] in ("finished", "failed"):
        raise ReduceError(f"{ev['node']} 第 {a} 次尝试已结束，不能再接受 {ev['type']}")


def _after_seq(s: State, p: Mapping) -> None:
    if p["after_seq"] > s.last_seq:
        raise ReduceError(f"after_seq {p['after_seq']} 超过日志末尾 {s.last_seq}")


# ---- 每种事件的处理 ----

def _run_started(s: State, ev: Mapping) -> State:
    p = ev["payload"]
    if s.run is None:
        run = {"run_id": ev["run_id"], "loop_name": p["loop_name"], "loop_digest": p["loop_digest"], "vars": p["vars"],
               "workspace": p["workspace"], "baseline_commit": p["baseline_commit"], "started_at": ev["ts"],
               "resumed_from_seq": None}
        first = {"created_commit": p["baseline_commit"], "from_branch": None, "from_round": None, "created_seq": ev["seq"]}
        return replace(s, run=freeze(run), status="running", frontier=(ev["branch"],),
                       branches=freeze({ev["branch"]: first}))
    if p.get("resumed_from_seq") != s.last_seq:
        raise ReduceError(f"run 已开始；再次 run_started 只能是恢复，且 resumed_from_seq 必须是 {s.last_seq}")
    if p["loop_digest"] != s.run["loop_digest"]:
        raise ReduceError("恢复时 loop 定义变了（loop_digest 不一致），运行中定义不许变")
    return replace(s, run=assoc(s.run, "resumed_from_seq", p["resumed_from_seq"]))


def _round_started(s: State, ev: Mapping) -> State:
    b, p = ev["branch"], ev["payload"]
    if b not in s.frontier:
        raise ReduceError(f"支线 {b} 不存在或已被剪掉")
    if _round_index(s, ev["round"], b) >= 0:
        raise ReduceError(f"支线 {b} 上第 {ev['round']} 轮已经开始过")
    if s.active_round(b) is not None:
        raise ReduceError(f"支线 {b} 上一轮还没结束")
    rec = freeze({"round": ev["round"], "branch": b, "base_commit": p["base_commit"], "base_tree": p["base_tree"],
                  "parent_round": p.get("parent_round"), "finished": False, "outcome": None, "tree": None,
                  "accepted": None, "accepted_by": None, "commit": None, "metrics": None, "rules": (),
                  "human_passes": (), "candidate_tree": None, "candidate_files": None,
                  "invalidated_rules": ()})
    i = len(s.rounds)
    return replace(s, rounds=s.rounds.set(i, rec), nodes=assoc(s.nodes, b, EMPTY),
                   _round_indices=s._round_indices.set((b, ev["round"]), i),
                   _active_rounds=s._active_rounds.set(b, i), _max_round=max(s._max_round, ev["round"]))


def _node_started(s: State, ev: Mapping) -> State:
    _require_round(s, ev)
    ns, a = _get_node(s, ev), ev["attempt"]
    if ns["status"] == "running":
        raise ReduceError(f"{ev['node']} 正在跑，不能开始新的尝试")
    want = ns["next_attempt"]
    if (want is not None and a != want) or (want is None and a <= ns["attempts"]):
        raise ReduceError(f"{ev['node']} 下一次应是第 {want or ns['attempts'] + 1} 次尝试，收到第 {a} 次")
    p = ev["payload"]
    return replace(s, nodes=_put_node(s, ev, ns, status="running", attempts=a, next_attempt=None, note=None,
                                      input_digest=p["input_digest"], session_id=p.get("session_id"),
                                      tree_before=p.get("tree_before"), since=ev["seq"]))


def _next_attempt(ns: Mapping) -> int:
    """节点下一次将开始的尝试号：排了重试用 next_attempt，否则已开始的最大尝试号 + 1。"""
    return ns["next_attempt"] if ns["next_attempt"] is not None else ns["attempts"] + 1


def _current_attempts(ns: Mapping) -> set:
    """挂节点暂停可以指的尝试：最近一次已开始的尝试；节点没在跑时还有下一次将开始的尝试
    （gate 等人的暂停在它的 node_started 之前发）。"""
    return {ns["attempts"]} | (set() if ns["status"] == "running" else {_next_attempt(ns)})


def _require_running(ns: Mapping, ev: Mapping) -> None:
    """节点事件必须对应已 node_started、还在跑的同一尝试。"""
    _not_stale(ns, ev)
    if ns["status"] != "running" or ns["attempts"] != ev["attempt"]:
        raise ReduceError(f"{ev['node']} 第 {ev['attempt']} 次尝试没有 node_started，不能接受 {ev['type']}")


def _node_progress(s: State, ev: Mapping) -> State:
    _require_round(s, ev)
    ns = _get_node(s, ev)
    _require_running(ns, ev)
    p, changes = ev["payload"], {}
    if "note" in p:
        changes["note"] = p["note"]
    if "session_id" in p:
        changes["session_id"] = p["session_id"]
    for k in ("lines", "bytes"):
        if k in p:
            changes[k] = p[k]
    extra: dict = {}
    if "usage" in p:
        extra = _with_usage(s, ev, p["usage"])
        changes["usage"] = extra.pop("_node_usage")
    return _advance(s, ev, nodes=_put_node(s, ev, ns, **changes), **extra)


def _executor_selected(s: State, ev: Mapping) -> State:
    """只记录选择：本轮在进行中即可，不查节点状态、不改状态（选择发生在 node_started 前后都合法，
    是否写进节点状态由使用它的层决定）。"""
    _require_round(s, ev)
    return s


def _node_result(s: State, ev: Mapping) -> State:
    r = ev["payload"]["result"]
    if r["node"] != ev["node"] or r["attempt"] != ev["attempt"]:
        raise ReduceError(f"事件说是 {ev['node']} 第 {ev['attempt']} 次，结果里却是 {r['node']} 第 {r['attempt']} 次")
    _require_round(s, ev)
    ns = _get_node(s, ev)
    _require_running(ns, ev)
    if r["input_digest"] != ns["input_digest"]:
        raise ReduceError(f"{ev['node']} 第 {ev['attempt']} 次的结果绑定的输入 {r['input_digest']} "
                          f"不是开始时登记的 {ns['input_digest']}")
    # interrupted：宿主崩溃窗口里没跑完的尝试。不算失败、不计重试、不走失败边，scheduler 以下一尝试号重派
    interrupted = ev["type"] == "node_failed" and (r.get("error") or EMPTY).get("kind") == "interrupted"
    status = "finished" if ev["type"] == "node_finished" else "interrupted" if interrupted else "failed"
    changes: dict = {"status": status, "attempts": ev["attempt"], "next_attempt": None, "last_result": r,
                     "finished_seq": ev["seq"]}
    extra: dict = {}
    if "usage" in r:
        extra = _with_usage(s, ev, r["usage"])
        changes["usage"] = extra.pop("_node_usage")
    out = r.get("output") or EMPTY
    if status == "finished" and r["kind"] == "gate" and out.get("verdict") == "pass" and out.get("by") == "human":
        # 发布的动态门禁查这个事实：本轮有 gate 被人批准通过
        i = _round_index(s, ev["round"], ev["branch"])
        rec = s.rounds[i]
        passes = rec.get("human_passes", ()) + (freeze({"node": ev["node"], "attempt": ev["attempt"], "seq": ev["seq"]}),)
        extra["rounds"] = s.rounds.set(i, assoc(rec, "human_passes", passes))
    return replace(s, nodes=_put_node(s, ev, ns, **changes), **extra)


def _node_skipped(s: State, ev: Mapping, loop: Mapping | None = None) -> State:
    _require_round(s, ev)
    ns = _get_node(s, ev)
    if ns["status"] == "running":
        raise ReduceError(f"{ev['node']} 正在跑，不能跳过")
    if ns["status"] in ("finished", "failed"):
        # 已有结果的节点改判跳过，必须有作废依据：某个祖先在它之后被安排了重跑。
        # 祖先关系从 loop 的图证明（reduce 已要求 node_skipped 必须给 loop）。
        from .graph import _Graph
        since = ns.get("since") if ns.get("since") is not None else -1
        branch = s.nodes.get(ev["branch"], EMPTY)
        pool = _Graph(loop).ancestors(ev["node"])
        if not any(((branch.get(a) or EMPTY).get("retry_seq") or -1) > since for a in pool):
            raise ReduceError(f"{ev['node']} 已有本轮结果且没有上游重跑把它作废，不能改判跳过")
    return replace(s, nodes=_put_node(s, ev, ns, status="skipped", since=ev["seq"]))


def _retry_scheduled(s: State, ev: Mapping, loop: Mapping | None = None) -> State:
    _require_round(s, ev)
    p, ns = ev["payload"], _get_node(s, ev)
    if ns["status"] == "running":
        raise ReduceError(f"{ev['node']} 正在跑，不能安排重试")
    if p["next_attempt"] != ev["attempt"] + 1:
        raise ReduceError(f"重试的下一次尝试应是 {ev['attempt'] + 1}，收到 {p['next_attempt']}")
    if ev["attempt"] < ns["attempts"]:
        raise ReduceError(f"{ev['node']} 已到第 {ns['attempts']} 次尝试，第 {ev['attempt']} 次的重试过期")
    trig = {"branch": ev["branch"], "node": p["trigger"]}
    _retry_basis(s, ev, trig, loop)   # B-05：在改目标节点之前按触发者的失败事实核对
    nodes = _put_node(s, ev, ns, status="retry_scheduled", attempts=ev["attempt"],
                      next_attempt=p["next_attempt"], note=p.get("note"), retry_seq=ev["seq"])
    s2 = replace(s, nodes=nodes)
    tn = _get_node(s2, trig)
    result = tn.get("last_result") or EMPTY
    error_kind = (result.get("error") or EMPTY).get("kind")
    if p.get("switch"):
        return _switch_executor(s2, ev, trig, tn, error_kind, loop)
    if error_kind in QUOTA_ERROR_KINDS:
        raise ReduceError(f"{p['trigger']} 因额度用完（{error_kind}）失败，是终结失败，不能为它安排重试")
    if ev["node"] == p["trigger"] and error_kind in INFRA_ERROR_KINDS:
        return replace(s2, nodes=_put_node(s2, trig, tn, infra_retries=tn.get("infra_retries", 0) + 1))
    return replace(s2, nodes=_put_node(s2, trig, tn, retries=tn.get("retries", 0) + 1))


def _retry_basis(s: State, ev: Mapping, trig: Mapping, loop: Mapping) -> None:
    """retry_scheduled 的依据核对（B-05 封闭清单）：
    ① trigger 本轮有已结束的尝试（finished 或 failed；没开始、在跑、已排重试、interrupted 都不是依据）；
    ② 那次尝试是失败（T2，原 B-05①）：node_failed，或 node_finished 而业务判决不通过——check fail、judge block、
       gate fail、retry.when 命中，判定与 scheduler 排业务重试时认的是同一份（_View._verdict，含人对 needs_human 的改判）；
    ③ 那次失败不是基础设施错误、也不是额度用完时（业务失败），外层 node 必须是 trigger 的 retry.from（T2，原 B-05②）；
       基础设施失败的外层 node 可以是 trigger 自身（原地重跑），也可以是 retry.from（旧日志形状，B-05③ 维持不收紧）；
    ④ 对应类别的配额还没用完：基础设施原地重跑（外层 node 等于 trigger 且 error.kind 属于基础设施错误）看 infra_retries
       （缺省 1），其余按业务重试、有 retry 配置时看 retry.max。
    额度用完（quota_exhausted）不走 ③④：switch（换执行者）另由 _switch_executor 核对，其余在 _retry_scheduled 照旧拒绝。"""
    from .scheduler import _View
    trigger = trig["node"]
    tn = _get_node(s, trig)
    if tn["status"] not in ("finished", "failed"):
        raise ReduceError(f"{trigger} 本轮没有已结束的尝试（{tn['status']}），不能以它为触发安排重试")
    verdict = _View(loop, s, ev["branch"])._verdict(trigger, tn)
    if verdict != "fail":
        raise ReduceError(f"{trigger} 本轮最近一次已结束的尝试（第 {tn['attempts']} 次）没有失败（判定 {verdict}），"
                          f"不能以它为触发安排重试")
    if ev["payload"].get("switch"):
        return
    error_kind = ((tn.get("last_result") or EMPTY).get("error") or EMPTY).get("kind")
    spec = loop["nodes"][trigger]
    if error_kind in QUOTA_ERROR_KINDS:
        return   # 额度用完是终结失败：_retry_scheduled 照旧拒绝，报原来的错
    infra = tn["status"] == "failed" and error_kind in INFRA_ERROR_KINDS
    retry_from = (spec.get("retry") or EMPTY).get("from")
    if not infra and ev["node"] != retry_from:
        raise ReduceError(f"{trigger} 是业务失败，重试只能回到它的 retry.from={retry_from}，事件却是 {ev['node']}")
    if tn["status"] == "failed" and error_kind in INFRA_ERROR_KINDS and ev["node"] == trigger:
        limit, used = spec.get("infra_retries", 1), tn.get("infra_retries", 0)
        if used >= limit:
            raise ReduceError(f"{trigger} 的基础设施重试已用 {used} 次，达到上限 {limit}")
        return
    retry = spec.get("retry")
    if error_kind not in QUOTA_ERROR_KINDS and retry and tn.get("retries", 0) >= retry["max"]:
        raise ReduceError(f"{trigger} 的业务重试已用 {tn.get('retries', 0)} 次，达到 retry.max={retry['max']}")


def switch_limit(loop: Mapping | None, node: str) -> int:
    """节点能换执行者的次数上限 = params.executors 的候选数；没有 executors 是 0。"""
    params = ((loop or EMPTY).get("nodes") or EMPTY).get(node, EMPTY).get("params") or EMPTY
    return len(params.get("executors") or ())


def _switch_executor(s2: State, ev: Mapping, trig: Mapping, tn: Mapping, error_kind: str | None,
                     loop: Mapping | None) -> State:
    """quota_exhausted 的唯一例外：带 params.executors 的节点换下一个候选原地重跑自身。
    只记 switches，不碰 retries 与 infra_retries；对不带 executors 的节点、非额度失败、非原地重跑一律拒绝。"""
    node = ev["node"]
    if node != ev["payload"]["trigger"]:
        raise ReduceError(f"换执行者重跑只能原地重跑失败节点自身，收到 node={node} trigger={ev['payload']['trigger']}")
    if error_kind not in QUOTA_ERROR_KINDS:
        raise ReduceError(f"{node} 的失败不是额度用完（{error_kind}），不能换执行者重跑")
    limit = switch_limit(loop, node)
    if limit <= 0:
        raise ReduceError(f"{node} 没有 params.executors，额度用完是终结失败，不能换执行者重跑")
    done = tn.get("switches", 0)
    if done >= limit:
        raise ReduceError(f"{node} 已换过 {done} 次执行者，达到候选数 {limit} 的上限")
    return replace(s2, nodes=_put_node(s2, trig, tn, switches=done + 1))


def _boundary_violation(s: State, ev: Mapping) -> State:
    _require_round(s, ev)
    p = ev["payload"]
    rec = freeze({"seq": ev["seq"], "round": ev["round"], "branch": ev["branch"], "node": ev["node"],
                  "attempt": ev["attempt"], "diff_digest": p["diff_digest"], "violations": p["violations"],
                  "resolver": None, "resolution": None, "reverted": None, "resolved_seq": None})
    return replace(s, violations=s.violations + (rec,))


def _boundary_resolved(s: State, ev: Mapping) -> State:
    p = ev["payload"]
    idx = next((i for i, v in enumerate(s.violations) if v["seq"] == p["violation_seq"]), -1)
    if idx < 0:
        raise ReduceError(f"第 {p['violation_seq']} 号事件不是越界事件")
    if s.violations[idx]["resolution"] is not None:
        raise ReduceError(f"第 {p['violation_seq']} 号越界已经裁决过")
    if s.violations[idx]["branch"] != ev["branch"]:
        raise ReduceError(f"第 {p['violation_seq']} 号越界属于支线 {s.violations[idx]['branch']}，不能在 {ev['branch']} 上裁决")
    if "pause_seq" in p and (s.pause is None or s.pause["seq"] != p["pause_seq"]):
        raise ReduceError(f"第 {p['pause_seq']} 号暂停不是当前暂停")
    if s.pause is not None and (s.pause["violation_seq"] != p["violation_seq"] or s.pause["branch"] != ev["branch"]):
        raise ReduceError(f"当前第 {s.pause['seq']} 号暂停（支线 {s.pause['branch']}）等的越界是 "
                          f"{s.pause['violation_seq']}，不是 {p['violation_seq']}")
    if p["resolver"] == "human" and (s.pause is None or s.pause["answer"] != p["resolution"]):
        # 同一暂停内、human_action 之后、resumed 之前即可，不要求紧邻（pause 还在说明还没 resumed）
        raise ReduceError("resolver=human 的裁决必须在当前暂停里、人选了同样处理的 human_action 之后")
    v = MappingProxyType({**s.violations[idx], "resolver": p["resolver"], "resolution": p["resolution"],
                          "reverted": freeze(p.get("reverted")), "resolved_seq": ev["seq"]})
    pause = s.pause if s.pause is None else assoc(s.pause, "resolved", True)
    return replace(s, violations=s.violations[:idx] + (v,) + s.violations[idx + 1:], pause=pause)


def _paused(s: State, ev: Mapping, loop: Mapping | None = None) -> State:
    if s.pause is not None:
        raise ReduceError(f"已经在第 {s.pause['seq']} 号暂停中，同一时刻只能有一个暂停")
    p = ev["payload"]
    _after_seq(s, p)
    vseq = None
    if p["reason"] == "boundary_violation":
        # paused 没直接记 violation_seq：取本支线最近一条未裁决的越界，裁决时比对
        open_ = [v["seq"] for v in s.violations if v["branch"] == ev["branch"] and v["resolution"] is None]
        if not open_:
            raise ReduceError(f"支线 {ev['branch']} 没有未裁决的越界，不能以 boundary_violation 暂停")
        vseq = open_[-1]
    pause = {"seq": ev["seq"], "round": ev["round"], "branch": ev["branch"], "reason": p["reason"],
             "prompt": p["prompt"], "options": p["options"], "frontier": p.get("frontier"),
             "violation_seq": vseq, "answer": None, "answer_seq": None, "resolved": False,
             "node": ev.get("node"), "attempt": ev.get("attempt")}
    if p.get("no_executor"):   # 执行者调度暂停的结构化字段（2026-10-19）；旧日志没有，状态也不补
        pause["no_executor"] = True
        if p.get("earliest_recovery"):
            pause["earliest_recovery"] = p["earliest_recovery"]
    node = ev.get("node")
    borrowed = p["reason"] == "boundary_violation" and node is not None and node.startswith("candidate_")
    if node is not None and loop is not None and not (borrowed and node not in loop["nodes"]):
        # B-04：挂节点的暂停核对定义里的节点与它当前的尝试号（轮与支线的核对在 reduce 的 _check_round）。
        # 唯一例外：轮末候选树漂移的越界借用定义外的 candidate_<i>（services/rounds.py _check_candidate）
        if node not in loop["nodes"]:
            raise ReduceError(f"节点 {node} 在 loop 定义中不存在")
        ns = _get_node(s, ev)
        if ev.get("attempt") not in _current_attempts(ns):
            raise ReduceError(f"{node} 当前的尝试号是 {sorted(_current_attempts(ns))}，暂停却挂在第 {ev.get('attempt')} 次")
    return replace(s, pause=freeze(pause), status="paused")


def _human_action(s: State, ev: Mapping) -> State:
    p, action = ev["payload"], ev["payload"]["action"]
    pause, selection = s.pause, s.selection
    _after_seq(s, p)
    if action in ANSWERS and "pause_seq" not in p:
        raise ReduceError(f"{action} 是回答暂停的动作，必须带 pause_seq")
    if "pause_seq" in p and action != "note":
        if pause is None or pause["seq"] != p["pause_seq"]:
            raise ReduceError(f"第 {p['pause_seq']} 号暂停不是当前暂停，回答作废")
        if pause["answer"] is not None:
            raise ReduceError(f"第 {pause['seq']} 号暂停已经被回答过（{pause['answer']}）")
        if action not in {o["action"] for o in pause["options"]}:
            raise ReduceError(f"当前暂停的选项里没有 {action}")
        pause = MappingProxyType({**pause, "answer": action, "answer_seq": ev["seq"]})
    if action == "select":
        pool = (s.pause["frontier"] if s.pause and s.pause["frontier"] else None) or s.frontier
        resolved = []
        for reference in p["selection"]:
            matches = {branch for branch in pool if reference in (branch, digest(branch))}
            if not matches:
                raise ReduceError(f"选的支线不在前沿里：{reference}")
            if len(matches) != 1:
                raise ReduceError(f"选的支线无法在前沿中唯一匹配：{reference}")
            resolved.append(matches.pop())
        selection = tuple(resolved)
    nodes = s.nodes
    if pause is not None and pause["node"] and action in ("approve", "reject") and pause["answer_seq"] == ev["seq"]:
        # 挂在节点上的暂停（human gate、judge needs_human）：回答记到该节点，按尝试号生效
        target = {"branch": pause["branch"], "node": pause["node"]}
        override = {"action": action, "by": p["by"], "note": p.get("note"), "seq": ev["seq"], "attempt": pause["attempt"]}
        nodes = _put_node(s, target, _get_node(s, target), override=override)
    rec = {"seq": ev["seq"], "round": ev["round"], "branch": ev["branch"], **p}
    if action == "select":
        rec["selection"] = selection
    rec = freeze(rec)
    return replace(s, human=s.human + (rec,), pause=pause, selection=selection, nodes=nodes)


def _resumed(s: State, ev: Mapping) -> State:
    if s.pause is None or s.pause["seq"] != ev["payload"]["pause_seq"]:
        raise ReduceError(f"第 {ev['payload']['pause_seq']} 号暂停不是当前暂停，不能解除")
    if s.pause["answer"] in RESOLUTIONS and not s.pause["resolved"]:
        raise ReduceError("人选了越界处理，boundary_resolved 必须在 resumed 之前")
    return replace(s, pause=None, status="running")


def _round_finished(s: State, ev: Mapping, loop: Mapping | None = None) -> State:
    i = _require_round(s, ev)
    if s.pause is not None:
        raise ReduceError("暂停中不能结束本轮，暂停优先于结束")
    p = ev["payload"]
    if p["outcome"] == "failure" and p["accepted"]:
        raise ReduceError("失败的轮不能接纳")
    if any(ns["status"] == "running" for ns in s.nodes.get(ev["branch"], EMPTY).values()):
        raise ReduceError("本轮还有节点正在跑，不能结束本轮")
    if p["accepted"] and s.open_violations(ev["branch"]):
        raise ReduceError(f"支线 {ev['branch']} 上还有未裁决的越界 {list(s.open_violations(ev['branch']))}，不能接纳本轮")
    from .scheduler import plan
    from .template import TemplateError

    ended_by = p.get("ended_by")
    settled = None
    if ended_by is not None:
        # ended_by 是真正收尾的节点：本轮已完成且定义里带 ends。
        if loop is None:
            raise ReduceError("没有 loop 定义，无法核对 ended_by 是否带 ends")
        ends = (loop["nodes"].get(ended_by) or EMPTY).get("ends")
        if not ends:
            raise ReduceError(f"ended_by={ended_by} 在 loop 定义里不存在或没有 ends")
        ns = s.nodes.get(ev["branch"], EMPTY).get(ended_by)
        if ns is None or ns["status"] != "finished":
            raise ReduceError(f"ended_by={ended_by} 本轮没有完成，不能作为收尾节点")
        settled = plan(loop, s, branch=ev["branch"])
        if settled.round_outcome != p["outcome"] or settled.ended_by != ended_by:
            raise ReduceError(f"ended_by={ended_by} 与 scheduler 的本轮收尾判定不一致")
    if p["accepted"] and loop is not None:
        if settled is None:
            try:
                settled = plan(loop, s, branch=ev["branch"])
            except TemplateError:
                pass  # gate 提示模板展开失败沿用历史兼容口径
        if settled is not None:
            if settled.ready:
                ready = [r.node for r in settled.ready]
                raise ReduceError(f"支线 {ev['branch']} 本轮还有可派发的节点 {ready}，不能接纳本轮")
            if settled.round_outcome == "failure":
                raise ReduceError(f"支线 {ev['branch']} 本轮已判失败，不能接纳本轮")
    rec = MappingProxyType({**s.rounds[i], "finished": True, "outcome": p["outcome"], "tree": p["tree"],
                            "accepted": p["accepted"], "accepted_by": p["accepted_by"], "commit": p.get("commit"),
                            "metrics": freeze(p.get("metrics")), "ended_by": ended_by})
    return replace(s, rounds=s.rounds.set(i, rec), _active_rounds=s._active_rounds.set(ev["branch"], None))


def _decision(s: State, ev: Mapping) -> State:
    if ev["payload"]["action"] == "pause" and "pause_reason" not in ev["payload"]:
        raise ReduceError("decision(pause) 必带 pause_reason")
    return replace(s, last_decision=freeze({"seq": ev["seq"], "round": ev["round"], "branch": ev["branch"],
                                            **ev["payload"]}))


def _branch_created(s: State, ev: Mapping) -> State:
    b, src = ev["branch"], ev["payload"]["from_branch"]
    if b in s.frontier or b in s.pruned:
        raise ReduceError(f"支线 {b} 已经存在")
    if src not in s.frontier and src not in s.pruned:
        raise ReduceError(f"来源支线 {src} 不存在")
    rec = {"created_commit": ev["payload"]["commit"], "from_branch": src, "from_round": ev["payload"].get("from_round"),
           "created_seq": ev["seq"]}
    return replace(s, frontier=s.frontier + (b,), branches=assoc(s.branches, b, freeze(rec)))


def _branch_pruned(s: State, ev: Mapping) -> State:
    b = ev["branch"]
    if b not in s.frontier:
        raise ReduceError(f"支线 {b} 不在前沿里，不能剪")
    return replace(s, frontier=tuple(x for x in s.frontier if x != b), pruned=s.pruned + (b,))


def _run_finished(s: State, ev: Mapping) -> State:
    p = ev["payload"]
    if p["status"] == "success" and not any(r["outcome"] == "success" for r in s.rounds):
        raise ReduceError("没有任何一轮成功，run 不能以 success 结束")
    if p["status"] == "success" and p["stop_reason"] in ("rounds", "budget") and not any(r["accepted"] for r in s.rounds):
        # B-02②（R43）：轮次或预算用完按全程接纳作结，一轮都没接纳不能算成功；其它 stop_reason 不加约束
        raise ReduceError(f"stop_reason={p['stop_reason']} 时全程没有任何一轮被接纳，run 不能以 success 结束")
    totals = p["totals"]
    by_branch = s.usage_by_branch
    if "per_branch" in totals:
        by_branch = freeze({b: sum_usage([u]) for b, u in totals["per_branch"].items()})
    result = freeze({"status": p["status"], "stop_reason": p["stop_reason"], "outcome": p.get("outcome"),
                     "rounds": totals["rounds"]})
    run = assoc(s.run, "reason", p["reason"]) if p.get("reason") is not None else s.run
    usage = dict(totals["usage"])
    if "costs" in totals:
        # 多币种按 costs 汇总；usage.cost/currency 只在单币种时填，填了必须与 costs 一致
        costs = dict(totals["costs"])
        if "cost" in usage and costs != {usage.get("currency"): usage["cost"]}:
            raise ReduceError("totals.usage.cost 只在单币种时填，且必须等于 totals.costs 里唯一的那一项")
        usage.pop("cost", None), usage.pop("currency", None)
        agg = sum_usage([usage] + [{"cost": v, "currency": k} for k, v in costs.items()])
    else:
        agg = sum_usage([usage])
    return replace(s, status="finished", pause=None, result=result, run=run, usage=agg, usage_by_branch=by_branch)


def _published(s: State, ev: Mapping, loop: Mapping | None = None) -> State:
    """source 绑定本支线最近被接纳轮的 commit，事件轮号等于那一轮；同轮只发一次。
    默认只许快进（commit == source）；fast_forward_only=false 允许目标 commit 为合并提交。
    动态门禁要求该轮有 human gate 被人批准；没给 loop 无法核对，拒绝。"""
    p, b = ev["payload"], ev["branch"]
    last = next((r for r in reversed(s.rounds) if r["branch"] == b and r["finished"] and r["accepted"]), None)
    if last is None or last["commit"] != p["source"]:
        raise ReduceError(f"支线 {b} 最近接纳的轮与 source {p['source'][:7]} 不一致，不能发布")
    if ev["round"] != last["round"]:
        raise ReduceError(f"要发布的是第 {last['round']} 轮，事件却记在第 {ev['round']} 轮")
    if any(x["branch"] == b and x["round"] == last["round"] for x in s.published):
        raise ReduceError(f"支线 {b} 第 {last['round']} 轮已经发布过")
    if loop is None:
        raise ReduceError("没有 loop 定义，无法核对发布门禁，不能发布")
    publish = loop.get("publish") or {}
    if publish.get("fast_forward_only", True) is not False and p["commit"] != p["source"]:
        raise ReduceError("只许快进发布时 commit 必须等于 source")
    if publish.get("require_human", True) is not False:
        human_gates = {n for n, d in loop["nodes"].items()
                       if d["kind"] == "gate" and (d.get("params") or {}).get("mode") == "human"}
        if not any(h["node"] in human_gates for h in last.get("human_passes", ())):
            raise ReduceError(f"第 {last['round']} 轮没有 mode=human 的 gate 被人批准通过，发布要人批准")
    rec = freeze({"seq": ev["seq"], "round": last["round"], "branch": b, **p})
    return replace(s, published=s.published + (rec,))


def _rule_evaluated(s: State, ev: Mapping) -> State:
    """记到 (round, branch) 那一轮的 rules 里；轮末判定在 round_finished 之后，所以已结束的轮也收。"""
    i = _round_index(s, ev["round"], ev["branch"])
    if i < 0:
        raise ReduceError(f"支线 {ev['branch']} 上没有第 {ev['round']} 轮")
    p = ev["payload"]
    _after_seq(s, p)
    bad = p.get("invalidated", False)
    rec = {"seq": ev["seq"], "slot": p["slot"], "key": p["key"], "output": p["output"],
           "output_digest": p["output_digest"], "usage": p.get("usage"), "invalidated": bad}
    old = s.rounds[i]
    r = MappingProxyType({**old, "rules": old.get("rules", ()) + (freeze(rec),),
                          # 作废的判定（程序改了树或越界）：services 据此知道该轮这些判定不能用
                          "invalidated_rules": old.get("invalidated_rules", ()) + ((ev["seq"],) if bad else ())})
    extra: dict = {}
    if "usage" in p:  # 程序的用量也进账本，键与节点尝试区分开
        extra = _with_usage(s, {**ev, "node": "@rule", "attempt": ev["seq"]}, p["usage"])
        extra.pop("_node_usage")
    return replace(s, rounds=s.rounds.set(i, r), **extra)


def _round_candidate(s: State, ev: Mapping) -> State:
    """候选树记到轮记录；只在该轮还没 round_finished 时接受，同轮重复以后者为准（判定程序改树回滚后可能重记）。"""
    i = _require_round(s, ev)
    p = ev["payload"]
    r = MappingProxyType({**s.rounds[i], "candidate_tree": p["tree"], "candidate_files": freeze(p.get("changed_files"))})
    return replace(s, rounds=s.rounds.set(i, r))


def run_totals(state: State) -> dict:
    """给 run_finished 用的 totals：usage 只在单币种时带 cost/currency，多币种全放 costs。"""
    u = {k: v for k, v in state.usage.items() if k != "costs"}
    costs = dict(state.usage.get("costs", EMPTY))
    if len(costs) == 1:
        (cur, amount), = costs.items()
        u.update(cost=amount, currency=cur)
    out = {"rounds": max((r["round"] for r in state.rounds if r["finished"]), default=0), "usage": u}
    return {**out, "costs": costs} if costs else out


# B-06：带轮号的事件，轮号必须是该支线已经开始的轮。round_candidate、boundary_violation（轮还在进行）、
# rule_evaluated（轮存在）、published（等于被发布的接纳轮）在各自的处理里已核对；下面六种由 _check_round 核对。
# 回答暂停的 human_action 与 resumed 沿用 pause_seq 关联：轮与支线等于被回答的暂停。run_finished 严格核对：有轮时
# 必须是该支线已开始的轮，一轮都没开始时只能记第 1 轮（services 取最近开始的一轮及其支线）。不回答暂停的
# human_action（stop、note）记"当前轮"，只要求不超过已开始的最大轮号（一轮都没开始时为 1）。
# 这些核对与 ATTEMPT_EVENTS 的核对都在各事件自己的处理之后做：原来就拒绝的形状报原来的错。
ROUND_EVENTS = frozenset({"paused", "human_action", "resumed", "decision", "boundary_resolved", "run_finished"})
# B-06：attempt 不得跳号。retry_scheduled 的 attempt 是目标刚结束的尝试，不得大于已开始的最大尝试号；
# 其余几种可以在尝试开始之前发出（选执行者、跳过、gate 等人；kernel golden 里越界也记在已排未开始的下一次），
# 不得大于下一次将开始的尝试号。node_started/progress/finished/failed 另有更严的生命周期核对。
ATTEMPT_EVENTS = frozenset({"executor_selected", "node_skipped", "paused", "boundary_violation", "retry_scheduled"})


def _check_round(s: State, ev: Mapping) -> None:
    t, p = ev["type"], ev["payload"]
    if t == "resumed" or (t == "human_action" and "pause_seq" in p and p["action"] != "note"):
        pause = s.pause
        if pause is not None and pause["seq"] == p["pause_seq"] and (ev["round"], ev["branch"]) != (pause["round"], pause["branch"]):
            raise ReduceError(f"第 {pause['seq']} 号暂停在支线 {pause['branch']} 第 {pause['round']} 轮，"
                              f"{t} 却记在支线 {ev['branch']} 第 {ev['round']} 轮")
        return   # 暂停对不上时由各自的处理拒绝
    if t == "run_finished":   # J2-1
        if s.rounds and _round_index(s, ev["round"], ev["branch"]) < 0:
            raise ReduceError(f"支线 {ev['branch']} 上第 {ev['round']} 轮没有开始，不能接受 run_finished")
        if not s.rounds and ev["round"] != 1:
            raise ReduceError(f"一轮都没开始，run_finished 只能记第 1 轮，收到第 {ev['round']} 轮")
        return
    if t == "human_action":
        top = s._max_round
        if ev["round"] > top:
            raise ReduceError(f"当前轮是第 {top} 轮，run 级事件 {t} 不能记在第 {ev['round']} 轮")
        return
    if _round_index(s, ev["round"], ev["branch"]) < 0:
        raise ReduceError(f"支线 {ev['branch']} 上第 {ev['round']} 轮没有开始，不能接受 {t}")


def _check_attempt(s: State, ev: Mapping, loop: Mapping | None) -> None:
    if ev.get("node") is None or ev.get("attempt") is None:
        return
    if loop is not None and ev["node"] not in loop["nodes"]:
        return   # 定义外节点：NODE_EVENTS 与挂节点暂停各自拒绝，越界借用的 candidate_<i> 没有节点记录
    ns = _get_node(s, ev)
    limit = ns["attempts"] if ev["type"] == "retry_scheduled" else _next_attempt(ns)
    if ev["attempt"] > limit:
        raise ReduceError(f"{ev['node']} 已开始到第 {ns['attempts']} 次尝试，{ev['type']} 不能记第 {ev['attempt']} 次")


# 外层 node 必须是 loop 里的节点（N1，2026-11-12）。boundary_violation 不在内：
# services 的轮末候选树漂移用定义外的 candidate_<i> 记越界（services/rounds.py _check_candidate）。
NODE_EVENTS = ("node_started", "node_finished", "node_failed", "node_skipped", "executor_selected", "retry_scheduled")

HANDLERS = {
    "run_started": _run_started, "round_started": _round_started, "node_started": _node_started,
    "executor_selected": _executor_selected, "node_progress": _node_progress, "node_finished": _node_result, "node_failed": _node_result,
    "node_skipped": _node_skipped, "retry_scheduled": _retry_scheduled,
    "boundary_violation": _boundary_violation, "boundary_resolved": _boundary_resolved, "paused": _paused,
    "human_action": _human_action, "resumed": _resumed, "round_finished": _round_finished,
    "decision": _decision, "branch_created": _branch_created, "branch_pruned": _branch_pruned,
    "run_finished": _run_finished, "rule_evaluated": _rule_evaluated, "published": _published,
    "round_candidate": _round_candidate,
}


def _advance(s: State, ev: Mapping, **changes: Any) -> State:
    seen, eid, seq = s.seen, ev["id"], ev["seq"]
    if isinstance(seen, _Index):
        seen = seen.set(eid, seq)
    elif len(seen) < 96:
        seen = assoc(seen, eid, seq)
    else:
        index = _Index()
        for key, value in seen.items():
            index = index.set(key, value)
        seen = index.set(eid, seq)
    return replace(s, last_seq=seq, seen=seen, round=ev["round"], branch=ev["branch"], **changes)


def reduce(state: State, event: Mapping, *, loop: Mapping | None = None) -> State:
    """折叠一个事件。纯函数：不改入参，返回新状态。
    NODE_EVENTS 必须给 loop 核对节点存在（retry_scheduled 还核对 trigger），结果事件还核对种类；
    跳过与发布也用它核对依据。"""
    etype = event.get("type")
    if isinstance(etype, str) and etype in NODE_EVENTS and loop is None:
        raise ReduceError(f"没有 loop 定义，不能接受 {etype}")
    eid = event.get("id")
    if not isinstance(eid, str):   # B-11：去重查找前核对类型；数组、对象不可哈希，数字也不是 id
        raise ReduceError(f"事件 id 必须是字符串，收到 {type(eid).__name__}")
    if eid in state.seen:
        return state
    if state.status == "finished":
        raise TerminalError(f"run 已结束（{state.stop_reason}），不再接受 {event.get('type')}")
    if event.get("seq") != state.last_seq + 1:
        raise ReduceError(f"seq 应为 {state.last_seq + 1}，收到 {event.get('seq')}")
    if not isinstance(etype, str):
        raise ReduceError(f"事件 type 必须是字符串，收到 {type(etype).__name__}")
    if etype not in HANDLERS:
        raise ReduceError(f"未知事件类型 {etype}")
    if state.run is None and etype != "run_started":
        raise ReduceError("第一个事件必须是 run_started")
    if state.run is not None and event.get("run_id") != state.run["run_id"]:
        raise ReduceError(f"事件属于 run {event.get('run_id')}，当前是 {state.run['run_id']}")
    ev = freeze(event)
    try:
        if etype in NODE_EVENTS:
            node = loop["nodes"].get(ev["node"])
            if node is None:
                raise ReduceError(f"节点 {ev['node']} 在 loop 定义中不存在")
            if etype == "retry_scheduled" and ev["payload"]["trigger"] not in loop["nodes"]:
                raise ReduceError(f"节点 {ev['payload']['trigger']} 在 loop 定义中不存在")
            if etype in ("node_finished", "node_failed") and ev["payload"]["result"]["kind"] != node["kind"]:
                raise ReduceError(f"{ev['node']} 的 result.kind 必须等于定义里的 {node['kind']}")
        if etype == "node_progress":  # 处理器一次写齐节点状态和事件位置。
            return _node_progress(state, ev)
        if etype in ("node_skipped", "published", "round_finished", "retry_scheduled", "paused"):  # 这几种要看图或定义
            handler = {"node_skipped": _node_skipped, "published": _published, "paused": _paused,
                       "round_finished": _round_finished, "retry_scheduled": _retry_scheduled}[etype]
            new = handler(state, ev, loop)
        else:
            new = HANDLERS[etype](state, ev)
        if etype in ROUND_EVENTS:   # B-06，按事件前的状态核对
            _check_round(state, ev)
        if etype in ATTEMPT_EVENTS:
            _check_attempt(state, ev, loop)
    except KeyError as e:
        raise ReduceError(f"{etype} 缺字段 {e}") from None
    return _advance(new, ev)


def fold(events: Iterable[Mapping], state: State | None = None, *, loop: Mapping | None = None) -> State:
    s = state or State()
    for ev in events:
        s = reduce(s, ev, loop=loop)
    return s
