"""执行者调度器内核：纯函数，不读文件、不读时钟、不读环境、不随机、不调模型。

给定 候选执行者 + 本机额度源配置（executors.schema.json）+ 账本折叠出的状态 + 当前时间，
算出这一次用哪个执行者，并给出每个被跳过候选的理由。同样的输入永远得到同样的输出。
账本的纯函数在 ledger.py，文件读写在 runtime/ledger_io.py；接进运行流程（发 executor_selected、记账、暂停）是 services 的事。

术语：
  执行者 executor   {backend, model, effort?}。额度源按 backend+model 认领，effort 不参与认领。
  额度源 subscription  一个 backend 下按精确 id 或 * 通配匹配的一组模型，带窗口上限与默认冷却。
  账本 ledger         charge（记账）/ exhausted（额度用完）/ login（登录检查）/ reset（人清冷却）/ snapshot（探测）五种条目。
                      charge 带 charge_id（一次尝试的消费身份，全局唯一）时按身份只算一次；没带的旧条目每条单独算。

时刻：已发生的（各条目的 at）用 iso_exact 原样保留精度；未来的（恢复、重置）用 iso 向上取整到秒。

窗口语义：滑动窗口。条目 at 落在窗口内当且仅当 now - window < at <= now。
  at 恰好等于 now - window 的那一刻已经滑出窗口；at 晚于 now（时钟漂移）的条目不计入。
unit 语义：usd 只累加 currency=USD 的 cost；credits/tokens 累加对应字段；calls 累加 calls。
  对某个 unit 没有对应字段的条目（别的币种、缺 cost、缺 tokens……）对这个 unit "不适用"：
  不累加，也绝不当 0 算；select 会在 warnings 里点名有多少条没算进去。

冷却：所有未被 reset 清掉的 exhausted 各算一个到期点，取最大值；到期点优先级 reset_at（须晚于 at）
  > at + retry_after_seconds（>0，封顶 30 天）> at + 额度源 cooldown。cooldown_scope=model 的额度源，
  exhausted 只冷却同一个 backend+model 的执行者；窗口累计仍按额度源算。

skip 判断顺序固定，每个候选只报第一个命中的：
  not_in_any_subscription → capability_mismatch（调用方给）→ not_logged_in → cooling_down → window_exhausted
"""
from __future__ import annotations

import decimal
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Collection, Iterable, Mapping

DEFAULT_COOLDOWN = "1h"
DEFAULT_PROBE_EVERY = "30m"      # 额度源 probe.every 的缺省：快照保鲜期与探测间隔
DEFAULT_PROBE_THRESHOLD = 95.0   # 额度源 probe.threshold_pct 的缺省：窗口已用达到它就跳过
MAX_DURATION = 366 * 86400        # 窗口与冷却的上限
MAX_RETRY_AFTER = 30 * 86400      # 后端给的 retry_after_seconds 封顶 30 天
SCOPES = ("subscription", "model")
UNITS = ("usd", "credits", "calls", "tokens")
SNAPSHOT_WINDOWS = ("5h", "7d", "1d")   # 探测快照的规范窗口名（浮层的 5-hour/Weekly/Daily）

_WINDOW_LABELS = {"5h": "5 小时", "1d": "1 天", "7d": "每周"}


def window_label(window: str) -> str:
    """探测窗口的人话名：5h → "5 小时"，7d → "每周"，1d → "1 天"。"""
    return _WINDOW_LABELS.get(window, window)


def fmt_pct(x: float) -> str:
    """百分比的人话写法：95.0 → "95"，97.5 → "97.5"。"""
    return f"{x:g}"


class ExecutorsError(ValueError):
    """输入不合法（配置、账本条目、候选、时间）。纯函数不静默纠正。"""


# ---------------------------------------------------------------- 小工具

_DUR = re.compile(r"(?=[0-9])(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


def parse_duration(text: Any) -> int:
    """人话时长 → 秒。数字加 d/h/m/s，可组合（5h、1d、7d、30d、1h30m）。必须大于 0。"""
    m = _DUR.fullmatch(text) if isinstance(text, str) else None
    if m is None:
        raise ExecutorsError(f"不是合法时长：{text!r}（写法如 5h、1d、7d、30d、1h30m）")
    d, h, mi, s = (int(x or 0) for x in m.groups())
    total = ((d * 24 + h) * 60 + mi) * 60 + s
    if total <= 0:
        raise ExecutorsError(f"时长必须大于 0：{text!r}")
    if total > MAX_DURATION:
        raise ExecutorsError(f"时长不许超过 366d：{text!r}")
    return total


def fmt_duration(seconds: int) -> str:
    """秒 → 中文时长：18000 → "5 小时"，604800 → "7 天"，5400 → "1 小时 30 分"。"""
    seconds = int(seconds)
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    parts = [f"{n} {unit}" for n, unit in ((d, "天"), (h, "小时"), (m, "分"), (s, "秒")) if n]
    return " ".join(parts) or "0 秒"


def parse_time(text: Any) -> datetime:
    """RFC 3339 → 带时区的 UTC datetime。无时区的按 UTC。"""
    if not isinstance(text, str):
        raise ExecutorsError(f"不是时间字符串：{text!r}")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise ExecutorsError(f"不是合法时间：{text!r}") from None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _aware(now: Any) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ExecutorsError("now 必须是带时区的 datetime（内核不读时钟，由调用方传入）")
    return now.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    """未来时刻（恢复、重置）的 UTC ISO，向上取整到秒（取整后一定不早于真实时刻，按它恢复不会早一步）。
    已发生的时刻不能用它：取整会把刚发生的事推到未来，窗口 (now - window, now] 在这一秒内看不见它。"""
    dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        dt = dt.replace(microsecond=0) + timedelta(seconds=1)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_exact(dt: datetime) -> str:
    """已发生时刻（记账、额度用完、探测、登录检查、reset）的 UTC ISO：不取整，保留原精度。
    整秒不带小数（与旧条目逐字相同），整毫秒写 3 位（服务时钟的精度），否则写 6 位微秒。"""
    dt = dt.astimezone(timezone.utc)
    if not dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt.microsecond % 1000 == 0:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _clock(dt: datetime, now: datetime, *, future: bool) -> str:
    """给人看的时刻：与 now 同一 UTC 日只写 HH:MM，否则带月日；一律标 UTC。
    future=True（冷却到期、恢复时间）向上取整到分钟：按显示的时刻恢复不会早一步。
    future=False（登录检查、额度用完、记账等已发生的时刻）向下取整：04:17:33 显示 04:17，
    不显示成还没到的 04:18。取整方向不同但精度都是分钟，显示风格一致。"""
    dt = dt.astimezone(timezone.utc)
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + (timedelta(minutes=1) if future else timedelta(0))
    if dt.date() == now.date():
        return f"{dt:%H:%M} UTC"
    return f"{dt:%m-%d %H:%M} UTC"


# 额度比较与聚合用的本地十进制上下文（B-09）：不受调用方 decimal 上下文影响；账本里的整数最多 4300 位
# （Python 整数解析上限），额度 max 能转成有限 float（不到 310 位），6000 位精度下加减与 normalize 都是精确的。
_CTX = decimal.Context(prec=6000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _dec(x: Any) -> Decimal:
    d = Decimal(str(x))
    if not d.is_finite():
        raise ExecutorsError(f"不是有限数：{x!r}")
    return d


def _trim(d: Decimal) -> str:
    return format(d.normalize(), "f")


def label(executor: Mapping) -> str:
    """执行者的一句人话标识：backend:model，有强度再加 @effort。"""
    s = f"{executor['backend']}:{executor['model']}"
    return f"{s}@{executor['effort']}" if executor.get("effort") else s


def _plain(executor: Mapping) -> dict:
    """候选的规范形：只留 backend、model、effort。"""
    try:
        backend, model = executor["backend"], executor["model"]
    except (KeyError, TypeError):
        raise ExecutorsError(f"执行者要有 backend 和 model：{executor!r}") from None
    if not (isinstance(backend, str) and backend and isinstance(model, str) and model):
        raise ExecutorsError(f"执行者的 backend 和 model 必须是非空字符串：{executor!r}")
    out = {"backend": backend, "model": model}
    if executor.get("effort") is not None:
        out["effort"] = executor["effort"]
    return out


def model_matches(pattern: str, model: str) -> bool:
    """精确 id，或只含 * 的简单通配：* 匹配任意字符（含 /、含空串），没有别的元字符。
    双指针 glob，遇到 * 只记一个回退点，最坏 O(len(pattern) * len(model))，没有指数回溯。"""
    p = s = 0
    star, mark = -1, 0
    while s < len(model):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, s
            p += 1
        elif p < len(pattern) and pattern[p] == model[s]:
            p += 1
            s += 1
        elif star != -1:
            p, mark = star + 1, mark + 1
            s = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def owners(config: Mapping, executor: Mapping) -> list[str]:
    """执行者落在哪些额度源里（backend 相同且某条 models 模式命中），按 id 排序。"""
    out = []
    for sid, sub in (config.get("subscriptions") or {}).items():
        if sub.get("backend") == executor["backend"] and any(model_matches(p, executor["model"]) for p in sub.get("models", [])):
            out.append(sid)
    return sorted(out)


def keep_windows(config: Mapping) -> dict[str, int]:
    """每个额度源最长窗口的秒数（没有 limits 的是 0）。compact 的 keep 参数用它。"""
    return {sid: max((parse_duration(l["window"]) for l in sub.get("limits") or []), default=0)
            for sid, sub in (config.get("subscriptions") or {}).items()}


# ---------------------------------------------------------------- 配置检查

_BAD_PATTERN_CHARS = re.compile(r"[\s?\[\]{}]")


def _finite_number(value: Any) -> bool:
    """数值必须能无溢出地转换为有限 float，不能让巨大 JSON 整数击穿校验。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (ValueError, OverflowError, TypeError):
        return False


def _invalid_number_repr(value: Any) -> str:
    try:
        return repr(value)
    except (ValueError, OverflowError, TypeError):
        return f"<无法显示的 {type(value).__name__}>"


def check_config(config: Mapping) -> list[dict]:
    """跨字段检查，形状由 executors.schema.json 管。返回问题列表（空即通过），每项 {code, path, message}，
    按 path 稳定排序。检查：模型写法、窗口/冷却可解析、大于 0 且不超过 366d、同一额度源不重复声明同窗口同单位（按解析秒数比，5h 与 300m 算重复）、cooldown_scope 合法、
    池成员恰好落在一个额度源、同一池内不重复。"""
    problems: list[dict] = []

    def add(code: str, path: str, message: str) -> None:
        problems.append({"code": code, "path": path, "message": message})

    subs = config.get("subscriptions") or {}
    for sid in sorted(subs):
        sub = subs[sid]
        base = f"subscriptions.{sid}"
        for i, pat in enumerate(sub.get("models") or []):
            if not isinstance(pat, str) or not pat or _BAD_PATTERN_CHARS.search(pat):
                add("BAD_MODEL_PATTERN", f"{base}.models[{i}]",
                    f"额度源 {sid} 的模型写法 {pat!r} 不合法：只许精确 id 或只含 * 的通配，不许空白和 ? [ ] {{ }}")
        seen = set()
        for i, lim in enumerate(sub.get("limits") or []):
            secs = None
            try:
                secs = parse_duration(lim.get("window"))
            except (ValueError, OverflowError, TypeError) as e:
                add("BAD_WINDOW", f"{base}.limits[{i}].window", f"额度源 {sid} 的窗口：{e}")
            if lim.get("unit") not in UNITS:
                add("BAD_UNIT", f"{base}.limits[{i}].unit", f"额度源 {sid} 的单位 {lim.get('unit')!r} 不在 {'/'.join(UNITS)} 里")
            mx = lim.get("max")
            if not _finite_number(mx) or not mx > 0:
                add("BAD_LIMIT_MAX", f"{base}.limits[{i}].max", f"额度源 {sid} 的上限必须是大于 0 的有限数：{_invalid_number_repr(mx)}")
            if secs is not None:
                key = (secs, lim.get("unit"))      # 按解析后的秒数比较：5h 与 300m 是同一个窗口
                if key in seen:
                    add("DUPLICATE_LIMIT", f"{base}.limits[{i}]",
                        f"额度源 {sid} 重复声明了同一窗口同一单位的上限：{lim.get('window')}（{fmt_duration(secs)}）{lim.get('unit')}")
                seen.add(key)
        if "cooldown" in sub:
            try:
                parse_duration(sub["cooldown"])
            except (ValueError, OverflowError, TypeError) as e:
                add("BAD_COOLDOWN", f"{base}.cooldown", f"额度源 {sid} 的冷却：{e}")
        if sub.get("cooldown_scope", "subscription") not in SCOPES:
            add("BAD_COOLDOWN_SCOPE", f"{base}.cooldown_scope",
                f"额度源 {sid} 的 cooldown_scope {sub.get('cooldown_scope')!r} 不在 {'/'.join(SCOPES)} 里")
        probe = sub.get("probe")
        if probe is not None:
            if not isinstance(probe, Mapping):
                add("BAD_PROBE", f"{base}.probe", f"额度源 {sid} 的 probe 必须是对象：{probe!r}")
            else:
                if "every" in probe:
                    try:
                        parse_duration(probe["every"])
                    except (ValueError, OverflowError, TypeError) as e:
                        add("BAD_PROBE", f"{base}.probe.every", f"额度源 {sid} 的探测间隔：{e}")
                th = probe.get("threshold_pct", DEFAULT_PROBE_THRESHOLD)
                if not _finite_number(th) or not 0 < th <= 100:
                    add("BAD_PROBE", f"{base}.probe.threshold_pct",
                        f"额度源 {sid} 的探测阈值必须是 (0, 100] 的有限数：{_invalid_number_repr(th)}")

    pools = config.get("pools") or {}
    for pname in sorted(pools):
        members = pools[pname]
        if not members:
            add("EMPTY_POOL", f"pools.{pname}", f"池 {pname} 没有成员")
            continue
        seen_keys: dict[tuple, int] = {}
        for i, ex in enumerate(members):
            path = f"pools.{pname}[{i}]"
            try:
                ex = _plain(ex)
            except ExecutorsError as e:
                add("BAD_EXECUTOR", path, f"池 {pname} 第 {i + 1} 个成员：{e}")
                continue
            if "*" in ex["model"]:
                add("BAD_EXECUTOR", path, f"池 {pname} 第 {i + 1} 个成员 {label(ex)} 的模型不许通配，要写精确 id")
                continue
            owned = owners(config, ex)
            if not owned:
                add("POOL_MEMBER_UNOWNED", path, f"池 {pname} 的成员 {label(ex)} 不属于任何额度源")
            elif len(owned) > 1:
                add("POOL_MEMBER_AMBIGUOUS", path,
                    f"池 {pname} 的成员 {label(ex)} 同时属于多个额度源：{'、'.join(owned)}")
            k = (ex["backend"], ex["model"], ex.get("effort"))
            if k in seen_keys:
                add("POOL_DUPLICATE_MEMBER", path, f"池 {pname} 的成员 {label(ex)} 重复（与第 {seen_keys[k] + 1} 个相同）")
            else:
                seen_keys[k] = i
    return sorted(problems, key=lambda p: (p["path"], p["code"], p["message"]))


# ---------------------------------------------------------------- 账本折叠

@dataclass(frozen=True)
class Charge:
    """一条记账折成各 unit 的可计量值。某 unit 不适用时是 None（绝不是 0）。"""
    at: datetime
    calls: int
    usd: Decimal | None = None
    credits: Decimal | None = None
    tokens: int | None = None

    def sort_key(self) -> tuple:
        z = Decimal(-1)
        return (self.at, self.calls, self.usd if self.usd is not None else z,
                self.credits if self.credits is not None else z, self.tokens if self.tokens is not None else -1)

    def measure(self, unit: str) -> Decimal | None:
        if unit == "usd":
            return self.usd
        if unit == "credits":
            return self.credits
        if unit == "tokens":
            return None if self.tokens is None else Decimal(self.tokens)
        if unit == "calls":
            return Decimal(self.calls)
        raise ExecutorsError(f"未知单位 {unit!r}")


@dataclass(frozen=True)
class Exhausted:
    at: datetime
    reset_at: datetime | None = None
    retry_after_seconds: int | None = None
    message_digest: str = ""
    executor: tuple[str, str] = ("", "")   # (backend, model)：cooldown_scope=model 时只冷却同一个


@dataclass(frozen=True)
class Login:
    at: datetime
    ok: bool
    message: str | None = None


@dataclass(frozen=True)
class SnapshotWindow:
    """探测快照里的一个用量窗口：规范名（5h/7d/1d）、已用百分比、重置时刻（探测没报是 None）。"""
    window: str
    used_pct: float
    resets_at: datetime | None = None


@dataclass(frozen=True)
class Snapshot:
    """一次额度探测（usage_probe）的结果。credits_used_pct / requests_this_period 只用于显示，不参与跳过。"""
    at: datetime
    windows: tuple[SnapshotWindow, ...] = ()
    credits_used_pct: float | None = None
    requests_this_period: int | None = None


@dataclass(frozen=True)
class SubState:
    charges: tuple[Charge, ...] = ()
    exhausted: tuple[Exhausted, ...] = ()   # 所有未被 reset 清掉的额度用完记录（按内容排序，去重）
    login: Login | None = None           # 最近一次登录检查
    last_reset: datetime | None = None   # 最近一次人手动清冷却
    snapshot: Snapshot | None = None     # 最近一次额度探测快照（无论是否过期都在；过不过期由 select 按 probe.every 判）


@dataclass(frozen=True)
class QuotaState:
    subs: Mapping[str, SubState] = field(default_factory=dict)
    # 同一 charge_id 出现在不同额度源下的冲突（裁定 6）：(charge_id, 计入的额度源, 没计入的额度源)，按内容排序
    conflicts: tuple[tuple[str, str, str], ...] = ()

    def get(self, subscription: str) -> SubState:
        return self.subs.get(subscription, SubState())


def _exhausted_key(x: Exhausted) -> tuple:
    return (x.at, x.reset_at or datetime.min.replace(tzinfo=timezone.utc),
            -1 if x.retry_after_seconds is None else x.retry_after_seconds, x.message_digest, x.executor)


def _login_key(x: Login) -> tuple:
    return (x.at, 0 if x.ok else 1, x.message or "")   # 同一时刻失败压过成功（保守）


def _canon(entry: Mapping) -> str:
    return json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)


def _snapshot_key(at: datetime, entry: Mapping) -> tuple:
    """同一时刻多条快照的取舍由内容决定（规范 JSON 字典序），不看出现先后。"""
    return (at, _canon(normalize_snapshot(entry)))


def _integer(value: Any, field: str) -> int:
    """按 JSON Schema 的 integer 语义取整数，保留原有任意精度的 int。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    raise ExecutorsError(f"{field} 必须是整数：{value!r}")


def normalize_snapshot(entry: Mapping) -> Mapping:
    """统一快照整数字段，再按规范 JSON 比较同一时刻的记录。"""
    value = entry.get("requests_this_period")
    if isinstance(value, float):
        return {**entry, "requests_this_period": _integer(value, "requests_this_period")}
    return entry


def _num(x: Any, what: str) -> float:
    if not _finite_number(x):
        raise ExecutorsError(f"{what} 必须是有限数：{_invalid_number_repr(x)}")
    return float(x)


def fold(entries: Iterable[Mapping]) -> QuotaState:
    """账本条目 → 状态。与条目顺序无关：同 at 的取舍也由条目内容决定，不看出现先后。
    charge 带 charge_id 的按身份去重（同一额度源同一 charge_id 只算一次，补写、重放、写入报错其实已落盘都不会重复计；
    内容不一致时取 sort_key 大的那条，保守且与顺序无关）；没有 charge_id 的旧条目每条单独算，不按内容合并。
    charge_id 全局唯一（裁定 6，与 ledger.contains/missing 同一个身份）：同一 id 出现在不同额度源下是冲突，
    只计账本里先出现的那条所在的额度源，别的额度源下的同 id 记录不计，记进 QuotaState.conflicts（select 报告）。
    只有冲突时结果与条目顺序有关：先出现的就是先写进只追加账本的那条。
    reset 清掉严格早于它的 exhausted（同一时刻不清，保守），未被清掉的 exhausted 全部保留（冷却取各自到期点的最大值）；
    login 只被之后的 login 覆盖；snapshot 每个额度源只留最近一条（折叠不判过期，过不过期由 select 按 probe.every 判）；
    at 不晚于该额度源最近一次 reset 的 snapshot 不留（reset 是人的决定，探测要重新来过）。
    条目须已过 ledger_entry schema（runtime/ledger_io.read_entries 做这件事）；
    非有限数（NaN、Infinity）等不合法内容一律抛 ExecutorsError，不让 decimal 异常漏出去。"""
    charges: dict[str, list[Charge]] = {}
    identified: dict[str, tuple[str, tuple, Charge]] = {}   # charge_id → (计入的额度源, 取舍键, 记账)
    conflicts: set[tuple[str, str, str]] = set()
    exhausted: dict[str, set[Exhausted]] = {}
    logins: dict[str, Login] = {}
    resets: dict[str, datetime] = {}
    snapshots: dict[str, tuple[tuple, Snapshot]] = {}
    for e in entries:
        try:
            kind, sub, at = e["kind"], e["subscription"], parse_time(e["at"])
            if kind == "charge":
                u = e.get("usage") or {}
                cost = u.get("cost")
                usd = _dec(cost) if cost is not None and u.get("currency") == "USD" else None
                credits = _dec(u["credits"]) if u.get("credits") is not None else None
                tokens = u.get("tokens")
                tokens = _integer(tokens, "tokens") if tokens is not None else None
                c = Charge(at, _integer(e["calls"], "calls"), usd, credits, tokens)
                cid = e.get("charge_id")
                if cid is None:
                    charges.setdefault(sub, []).append(c)
                else:
                    key = (c.sort_key(), _canon(e))
                    if cid in identified and identified[cid][0] != sub:
                        conflicts.add((cid, identified[cid][0], sub))   # 别的额度源已记过这个身份：不计
                    elif cid not in identified or key > identified[cid][1]:
                        identified[cid] = (sub, key, c)
            elif kind == "exhausted":
                ra = e.get("retry_after_seconds")
                ra = _integer(ra, "retry_after_seconds") if ra is not None else None
                ex = e["executor"]
                exhausted.setdefault(sub, set()).add(Exhausted(
                    at, parse_time(e["reset_at"]) if e.get("reset_at") else None, ra, e["message_digest"],
                    (ex["backend"], ex["model"])))
            elif kind == "login":
                x = Login(at, bool(e["ok"]), e.get("message"))
                if sub not in logins or _login_key(x) > _login_key(logins[sub]):
                    logins[sub] = x
            elif kind == "reset":
                if sub not in resets or at > resets[sub]:
                    resets[sub] = at
            elif kind == "snapshot":
                wins = []
                for w in e.get("windows") or []:
                    if w.get("window") not in SNAPSHOT_WINDOWS:
                        raise ExecutorsError(f"未知探测窗口 {w.get('window')!r}")
                    wins.append(SnapshotWindow(w["window"], _num(w["used_pct"], "used_pct"),
                                               parse_time(w["resets_at"]) if w.get("resets_at") else None))
                credits = _num(e["credits_used_pct"], "credits_used_pct") if e.get("credits_used_pct") is not None else None
                requests = e.get("requests_this_period")
                requests = _integer(requests, "requests_this_period") if requests is not None else None
                key = _snapshot_key(at, e)
                if sub not in snapshots or key > snapshots[sub][0]:
                    snapshots[sub] = (key, Snapshot(at, tuple(wins), credits, requests))
            else:
                raise ExecutorsError(f"未知账本条目种类 {kind!r}")
        except ExecutorsError:
            raise
        except (KeyError, TypeError, ArithmeticError, ValueError) as ex:
            raise ExecutorsError(f"账本条目不合法（{type(ex).__name__}: {ex}）：{json.dumps(e, ensure_ascii=False, default=str)[:200]}") from None
    for sub, _, c in identified.values():
        charges.setdefault(sub, []).append(c)
    subs = {}
    for sub in sorted(set(charges) | set(exhausted) | set(logins) | set(resets) | set(snapshots)):
        rs = resets.get(sub)
        live = [x for x in exhausted.get(sub, ()) if rs is None or not rs > x.at]
        snap = snapshots.get(sub)
        if snap is not None and rs is not None and snap[1].at <= rs:
            snap = None   # 人手动 reset 之后才算数：reset 当时或之前探到的快照不参与跳过（人已确认可以用了）
        subs[sub] = SubState(tuple(sorted(charges.get(sub, ()), key=Charge.sort_key)),
                             tuple(sorted(live, key=_exhausted_key)), logins.get(sub), rs,
                             snap[1] if snap else None)
    return QuotaState(subs, tuple(sorted(conflicts)))


def conflict_warning(conflict: tuple[str, str, str]) -> str:
    """一条 charge_id 冲突的人话（进 select 的 warnings）。"""
    cid, kept, other = conflict
    short = cid.removeprefix("sha256:")[:12]
    return (f"账本里同一次调用（charge_id {short}…）同时记在额度源 {kept} 与 {other} 下：charge_id 全局唯一，"
            f"只按先记的 {kept} 计一次，{other} 下的那条没有计入")


# ---------------------------------------------------------------- 选择

@dataclass(frozen=True)
class _Blocker:
    reason: str
    detail: str
    available_at: datetime | None   # 最早可以重新选择的时刻；None 表示不会自动恢复（要人介入或根本不可用）
    window_reset: datetime | None = None   # 探测快照报的额度窗口重置时刻（只用于提示，可能晚于 available_at）


def probe_configured(sub_cfg: Mapping) -> bool:
    """额度源配没配 probe：有 probe 键就算配了，{} 也算（两个字段取缺省）；只有缺键才是没配。
    运行时选择、select 的阈值跳过、executors status 的过期判断都用它，口径一致。"""
    return sub_cfg.get("probe") is not None


def probe_params(sub_cfg: Mapping) -> tuple[int, float]:
    """额度源 probe 配置 → (保鲜期秒数, 阈值百分比)，缺省 30m / 95。"""
    probe = sub_cfg.get("probe") or {}
    return (parse_duration(probe.get("every", DEFAULT_PROBE_EVERY)),
            float(probe.get("threshold_pct", DEFAULT_PROBE_THRESHOLD)))


def snapshot_fresh(sub_cfg: Mapping, snap: Snapshot | None, now: datetime) -> bool:
    """快照还能用来判断吗：年龄不超过 probe.every（未来时刻按新鲜算），并且没有"已达阈值但按快照里的重置时刻
    早已重置"的窗口——那种窗口的用量说的是过去，要重新探测才知道现在多少。"""
    if snap is None:
        return False
    every, threshold = probe_params(sub_cfg)
    if (now - snap.at).total_seconds() > every:
        return False
    return not any(w.used_pct >= threshold and w.resets_at is not None and w.resets_at <= now for w in snap.windows)


def cooldown_until(sub_cfg: Mapping, exhausted: Exhausted) -> datetime:
    """一条 exhausted 的冷却到期点，优先级：reset_at（须晚于 at，陈旧的视为没给）
    > at + retry_after_seconds（须 > 0，0 视为没给；封顶 30 天）> at + 额度源 cooldown（缺省 1h）。"""
    if exhausted.reset_at is not None and exhausted.reset_at > exhausted.at:
        return exhausted.reset_at
    ra = exhausted.retry_after_seconds
    if ra is not None and ra > 0:
        return exhausted.at + timedelta(seconds=min(ra, MAX_RETRY_AFTER))
    return exhausted.at + timedelta(seconds=parse_duration(sub_cfg.get("cooldown", DEFAULT_COOLDOWN)))


def cooling_until(sub_cfg: Mapping, st: SubState, cand: Mapping) -> datetime | None:
    """候选所在额度源的冷却到期点：所有相关 exhausted 各自到期点的最大值（没有则 None）。
    cooldown_scope=model 时只算同一个 backend+model 的 exhausted。"""
    scope = sub_cfg.get("cooldown_scope", "subscription")
    key = (cand["backend"], cand["model"])
    ends = [cooldown_until(sub_cfg, x) for x in st.exhausted if scope != "model" or x.executor == key]
    return max(ends) if ends else None


def usage_in_window(sub: SubState, unit: str, window_seconds: int, now: datetime) -> tuple[Decimal, list[tuple[datetime, Decimal]], int]:
    """窗口 (now - window, now] 内某 unit 的已用量、可计量条目 [(at, 量)]（按 at 升序）、对该 unit 不适用的条目数。
    求和在本地十进制上下文里做（B-09），整数计量精确。"""
    lo = now - timedelta(seconds=window_seconds)
    items: list[tuple[datetime, Decimal]] = []
    unmeasured = 0
    for c in sub.charges:
        if not (lo < c.at <= now):
            continue
        v = c.measure(unit)
        if v is None:
            unmeasured += 1
        else:
            items.append((c.at, v))
    with decimal.localcontext(_CTX):
        return sum((v for _, v in items), Decimal(0)), items, unmeasured


def _amount(unit: str, used: Decimal, mx: Decimal) -> str:
    if unit == "usd":
        return f"${format(used, '.2f')} / ${_trim(mx)}"
    suffix = {"credits": " credits", "tokens": " token", "calls": " 次调用"}[unit]
    return f"{_trim(used)} / {_trim(mx)}{suffix}"


def _evaluate(cand: dict, config: Mapping, state: QuotaState, now: datetime, incapable: Mapping[str, str],
              warnings: list[str]) -> tuple[str | None, list[_Blocker]]:
    owned = owners(config, cand)
    if len(owned) != 1:
        if not owned:
            return None, [_Blocker("not_in_any_subscription", f"{label(cand)} 不属于任何额度源", None)]
        return None, [_Blocker("not_in_any_subscription", f"{label(cand)} 同时属于多个额度源：{'、'.join(owned)}，配置有歧义", None)]
    sid = owned[0]
    sub_cfg = config["subscriptions"][sid]
    st = state.get(sid)
    blockers: list[_Blocker] = []
    for conflict in state.conflicts:              # 涉及本额度源的 charge_id 冲突（裁定 6）：交给人看
        if sid in conflict[1:] and (w := conflict_warning(conflict)) not in warnings:
            warnings.append(w)

    why = incapable.get(label(cand)) or incapable.get(f"{cand['backend']}:{cand['model']}")
    if why is not None:
        blockers.append(_Blocker("capability_mismatch", f"{label(cand)} 能力不符：{why}", None))

    if st.login is not None and not st.login.ok:
        # 不带后端消息原文：它会进事件日志
        blockers.append(_Blocker("not_logged_in", f"{sid} 未登录：最近一次登录检查失败（{_clock(st.login.at, now, future=False)}）", None))

    until = cooling_until(sub_cfg, st, cand)
    if until is not None and now < until:
        who = f"{sid} 的 {cand['model']}" if sub_cfg.get("cooldown_scope") == "model" else sid
        blockers.append(_Blocker("cooling_down", f"{who} 冷却到 {_clock(until, now, future=True)}", until))

    for lim in sub_cfg.get("limits") or []:
        unit, win, mx = lim["unit"], parse_duration(lim["window"]), _dec(lim["max"])
        used, items, unmeasured = usage_in_window(st, unit, win, now)
        if unmeasured:
            w = f"{sid} {fmt_duration(win)}窗口内有 {unmeasured} 条记账对 {unit} 不适用（缺对应用量或币种不是 USD），未计入已用量"
            if w not in warnings:
                warnings.append(w)
        if used >= mx:
            remaining, recover = used, None
            for at, v in items:             # 窗口滑动：最早的先滑出，直到已用量回到上限以下
                remaining -= v
                if remaining < mx:
                    recover = at + timedelta(seconds=win)
                    break
            blockers.append(_Blocker("window_exhausted", f"{sid} {fmt_duration(win)}窗口已用 {_amount(unit, used, mx)}", recover))

    snap = st.snapshot
    if probe_configured(sub_cfg) and snap is not None:
        every, threshold = probe_params(sub_cfg)
        if (now - snap.at).total_seconds() <= every:   # 过期快照忽略，回到原有规则；未来时刻（时钟漂移）按新鲜算
            # 保鲜期含右端点。取下一微秒作为解禁点，最终由 iso 向上取整到秒。
            # 窗口真正重置的时刻另记在 window_reset，只进提示文字。
            expires = snap.at + timedelta(seconds=every, microseconds=1)
            for w in snap.windows:
                if w.resets_at is not None and w.resets_at <= now:
                    continue   # 这个窗口按快照里的时刻已经重置过了：快照说的已用量作废，不拿它跳过
                if w.used_pct >= threshold:
                    recover = w.resets_at if w.resets_at is not None else snap.at + timedelta(
                        seconds=parse_duration(sub_cfg.get("cooldown", DEFAULT_COOLDOWN)))
                    if recover <= now:
                        continue   # 没给重置时刻时按冷却估的恢复点也已过：同样不再拦（恢复时间不会是过去）
                    blockers.append(_Blocker(
                        "window_exhausted",
                        f"{sid} {window_label(w.window)}窗口已用 {fmt_pct(w.used_pct)}%（/usage {_clock(snap.at, now, future=False)} 探测）",
                        min(recover, expires), w.resets_at))
    return sid, blockers


def _incapable_map(incapable: Any) -> dict[str, str]:
    if not incapable:
        return {}
    if isinstance(incapable, Mapping):
        return {str(k): str(v) for k, v in incapable.items()}
    return {str(k): "不满足本次步骤的要求" for k in incapable}


def select(candidates: Iterable[Mapping], config: Mapping, state: QuotaState, now: datetime, need: Mapping,
           incapable: Mapping[str, str] | Collection[str] | None = None) -> dict:
    """按候选顺序取第一个可用的执行者。纯函数。

    need: {read_only: bool, effort: str|None}。内核不认识各后端的能力，不解释 need；
      调用方（services/编译期）据 need 和后端能力算出 incapable 传进来。这里只校验形状，免得拼写错被静默忽略。
    incapable: 能力不符的执行者。Mapping[标识, 原因] 或标识的集合；标识是 label() 的写法
      "backend:model@effort" 或不带强度的 "backend:model"（后者对所有强度生效）。

    返回（全是 JSON 可序列化的值）：
      chosen              被选中的执行者 {backend, model, effort?}；没有可用的是 None
      subscription        被选中者的额度源 id；chosen 为 None 时是 None
      skipped             排在被选者前面（全不可用时是全部）被跳过的候选，形状同 event 的 skipped 项：
                          {executor, subscription?, reason, detail}
      earliest_recovery   chosen 为 None 时：最早可以重新选择的时刻（UTC ISO，向上取整到秒；裁定 5）。
                          只算能靠时间恢复的候选：冷却到期、窗口滑出、探测快照过期（过期后重新探测或按原有规则选，
                          快照造成的阻碍最晚到 snapshot.at + probe.every 为止），其余阻碍（未登录、能力不符、
                          不在额度源）不会自己恢复；一个候选有多个阻碍时取最晚的那个点（那时才真的能重新选）。
                          没有任何候选会自己恢复时是 None（要人介入）。chosen 有值时是 None
      window_resets_at    只在 chosen 为 None 且有探测快照报了窗口重置时刻时给：被快照跳过的候选里，额度窗口最早
                          重置的时刻（每个候选取它各窗口里最晚的那个）。只用于提示，不是 earliest_recovery
      warnings            确定性的提醒，如某额度源窗口内有记账对该 unit 不适用而未计入
    额度的比较、窗口滑出的扣减与显示都在本地十进制上下文里做（B-09），调用方改小 Decimal 精度不影响结果。
    """
    with decimal.localcontext(_CTX):
        return _select(candidates, config, state, now, need, incapable)


def _select(candidates: Iterable[Mapping], config: Mapping, state: QuotaState, now: datetime, need: Mapping,
            incapable: Mapping[str, str] | Collection[str] | None) -> dict:
    now = _aware(now)
    if not isinstance(need, Mapping) or set(need) - {"read_only", "effort"}:
        raise ExecutorsError(f"need 只许 read_only、effort 两个键：{need!r}")
    inc = _incapable_map(incapable)
    skipped: list[dict] = []
    recoveries: list[datetime] = []
    resets: list[datetime] = []
    warnings: list[str] = []
    cands = [_plain(raw) for raw in candidates]
    for cand in cands:                      # 先全部检查：即使前面的已能选中，后面写错的候选也要报
        if "*" in cand["model"]:
            raise ExecutorsError(f"候选执行者的模型不许通配，要写精确 id：{label(cand)}")
    for cand in cands:
        sid, blockers = _evaluate(cand, config, state, now, inc, warnings)
        if not blockers:
            return {"chosen": cand, "subscription": sid, "skipped": skipped, "earliest_recovery": None, "warnings": warnings}
        first = blockers[0]
        detail = first.detail
        if first.reason == "window_exhausted":
            detail = "；".join(b.detail for b in blockers if b.reason == "window_exhausted")
        item: dict[str, Any] = {"executor": cand, "reason": first.reason, "detail": detail}
        if sid is not None:
            item["subscription"] = sid
        skipped.append(item)
        if all(b.available_at is not None for b in blockers):
            recoveries.append(max(b.available_at for b in blockers))
        known = [b.window_reset for b in blockers if b.window_reset is not None]
        if known:
            resets.append(max(known))
    out = {"chosen": None, "subscription": None, "skipped": skipped,
           "earliest_recovery": iso(min(recoveries)) if recoveries else None, "warnings": warnings}
    if resets:
        out["window_resets_at"] = iso(min(resets))
    return out


# ---------------------------------------------------------------- 压缩

def _exhausted_bound(e: Mapping, at: datetime) -> tuple[str, datetime]:
    """不知道配置时对一条 exhausted 到期点的描述：("fixed", 确定的到期点) 或 ("cool", at)（到期点 = at + 未知的 cooldown，
    cooldown 最长 366d）。与 cooldown_until 的优先级一致。"""
    if e.get("reset_at"):
        r = parse_time(e["reset_at"])
        if r > at:
            return "fixed", r
    ra = e.get("retry_after_seconds")
    if ra is not None and ra > 0:
        return "fixed", at + timedelta(seconds=min(ra, MAX_RETRY_AFTER))
    return "cool", at


def _dominates(j: tuple[str, datetime], i: tuple[str, datetime]) -> bool:
    """无论配置里的 cooldown 是多少，j 的到期点都不早于 i 的到期点。"""
    (kj, tj), (ki, ti) = j, i
    horizon = timedelta(seconds=MAX_DURATION)
    if kj == "fixed" and ki == "fixed":
        return tj >= ti
    if kj == "cool" and ki == "cool":
        return tj >= ti
    if kj == "fixed" and ki == "cool":
        return tj >= ti + horizon
    return False


def compact(entries: Iterable[Mapping], now: datetime, keep: Mapping[str, float] | float) -> list[dict]:
    """账本压缩：纯函数，只返回该保留的条目（保持原顺序），不自动执行、不写文件。

    keep: 额度源 → 保留 charge 的秒数（用 keep_windows(config) 得到各额度源最长窗口；没有 limits 的额度源是 0，
      即不留 charge）；也可以是一个数，对所有额度源生效。keep 里没有的额度源，charge 全留（保守）。
    保留：at > now - keep 的 charge（含 at 晚于 now 的）；未被之后的 reset 清掉、也没被同额度源同 backend+model 的
      另一条 exhausted 压过的 exhausted（压过 = 无论 cooldown 配多少，对方的到期点都不早于它；已过期的也丢）；
      每个额度源最近一次 login（仅当它是失败：成功与没有记录等价）；每个额度源最新一条 snapshot
      （select 只用最新一条，丢掉旧的不改变任何时刻的选择结果；at 不晚于该额度源最近一次 reset 的不留，fold 本来就不认它）。
    丢弃：滑出最长窗口的 charge、被取代或已过期的 exhausted/login、已无可清对象的 reset、被取代的 snapshot。
    charge_id 冲突组（T5）：同一个 charge_id 出现在多条 charge 上（不论是否同一额度源）算一组；组里任何一条按上面的
      规则该保留，整组保留，否则整组丢弃。fold 只计组里先出现的那条所在的额度源，拆开留会让计入的额度源换人。
    保证：对任何 t >= now，fold(compact(es)) 与 fold(es) 在同一配置下 select 的结果相同（keep >= 最长窗口时）。
    """
    now = _aware(now)
    rows = [dict(e) for e in entries]
    kept_login: dict[str, tuple] = {}
    kept_snap: dict[str, tuple] = {}
    resets: dict[str, datetime] = {}
    live: list[tuple[int, str, tuple[str, str], tuple[str, datetime]]] = []   # (行号, 额度源, 执行者, 到期点描述)
    for i, e in enumerate(rows):
        sub, kind = e["subscription"], e["kind"]
        at = parse_time(e["at"])
        if kind == "login":
            k = _login_key(Login(at, bool(e["ok"]), e.get("message")))
            if sub not in kept_login or k > kept_login[sub][0]:
                kept_login[sub] = (k, i, bool(e["ok"]))
        elif kind == "snapshot":
            rows[i] = e = normalize_snapshot(e)
            k = _snapshot_key(at, e)
            if sub not in kept_snap or k > kept_snap[sub][0]:
                kept_snap[sub] = (k, i)
        elif kind == "reset":
            resets[sub] = max(at, resets.get(sub, at))
    for i, e in enumerate(rows):
        if e["kind"] != "exhausted":
            continue
        sub, at = e["subscription"], parse_time(e["at"])
        if sub in resets and resets[sub] > at:
            continue
        kind, when = _exhausted_bound(e, at)
        expires = when if kind == "fixed" else when + timedelta(seconds=MAX_DURATION)
        if expires <= now:
            continue
        live.append((i, sub, (e["executor"]["backend"], e["executor"]["model"]), (kind, when)))
    keep_rows = set()
    for i, sub, ex, b in live:
        group = [(j, bj) for j, s2, e2, bj in live if s2 == sub and e2 == ex and j != i]
        dominated = any(_dominates(bj, b) and (not _dominates(b, bj) or j < i) for j, bj in group)
        if not dominated:
            keep_rows.add(i)
    def recent(e: Mapping) -> bool:
        span = keep.get(e["subscription"]) if isinstance(keep, Mapping) else keep
        return span is None or parse_time(e["at"]) > now - timedelta(seconds=span)
    # T5：带 charge_id 的 charge 按身份成组，组里有一条该留就整组留
    group_kept: dict[str, bool] = {}
    for e in rows:
        if e["kind"] == "charge" and e.get("charge_id") is not None:
            group_kept[e["charge_id"]] = group_kept.get(e["charge_id"], False) or recent(e)
    out = []
    for i, e in enumerate(rows):
        sub, kind = e["subscription"], e["kind"]
        if kind == "charge":
            cid = e.get("charge_id")
            if group_kept[cid] if cid is not None else recent(e):
                out.append(e)
        elif kind == "exhausted":
            if i in keep_rows:
                out.append(e)
        elif kind == "login":
            hit = kept_login.get(sub)
            if hit and hit[1] == i and not hit[2]:
                out.append(e)
        elif kind == "snapshot":
            hit = kept_snap.get(sub)
            if hit and hit[1] == i and not (sub in resets and parse_time(e["at"]) <= resets[sub]):
                out.append(e)   # 不晚于 reset 的快照 fold 不认，留着只会占地方
        elif kind != "reset":
            raise ExecutorsError(f"未知账本条目种类 {kind!r}")
    return out
