"""运行时的执行者调度：启动前检查、每次尝试前选执行者、记账、额度用完后的换人与人话。

节点 params 带 executors（编译时从池展开并冻结进 loop 的有序候选）才走这里；不带的节点与老 loop 一个字都不变。
选择完全由程序决定（kernel/executors.py 的纯函数）：读账本 → fold → select。本模块只做三件事：
  - 把配置、账本、时钟接到 select 上（Picker），账本写失败只产生 warning，不让运行失败；
  - 把选中的 backend/model/effort 换进交给 runtime 节点的 params，runtime 不认识调度器；
  - 拼人话（选了谁、为什么跳过、换了谁、全部不可用时最早什么时候恢复）和账本条目。
事件（executor_selected、retry_scheduled(switch)、paused budget_exceeded）由 run.py 的 Runner 发，这里不碰日志。

记账身份：每个交给 runtime 跑完的尝试一个 charge_id（charge_id()：首条 run_started 的 id 与 ts + 支线、轮、节点、尝试号），
同时写进账本 charge 与该尝试的结果事件 payload。账本只认身份不认内容：同一身份补写多少次都只算一次，
不同身份用量和时刻完全相同也分别累计。换了运行器（resume）时 Picker.reconcile 按日志里带 charge_id 的结果补记账本缺的。
"""
from __future__ import annotations

import asyncio
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from pulseloop.kernel import executors as X
from pulseloop.kernel import types
from pulseloop.kernel import ledger as L
from pulseloop.kernel.events import NO_EXECUTOR_OPTION_LABEL, SKIP_REASON_LABEL, digest
from pulseloop.kernel.ledger import LedgerError
from pulseloop.kernel.state import thaw
from pulseloop.runtime import executors_config as cfg
from pulseloop.runtime import ledger_io, support

POOL_KINDS = ("agent", "judge")
LEDGER_SCHEMA = L.SCHEMA   # 账本条目的 schema 名只在 kernel.ledger 定义一份
EXECUTOR_OPTIONS = [{"key": "c", "label": NO_EXECUTOR_OPTION_LABEL, "action": "continue"},
                    {"key": "s", "label": "停止运行", "action": "stop"}]
RESULT_EVENTS = ("node_finished", "node_failed")
CONFIG_FIX = "写好本机执行者配置（模板见 docs/plans/2026-10-18-executors/executors.example.json），或用 PULSELOOP_EXECUTORS 指向它"
# 探测子进程只需要这些宿主变量（services/executors.py 的登录检查也用这一份；其余宿主变量不进子进程）
PROBE_ENV = ("HOME", "DEEPSEEK_API_KEY", "COMMAND_CODE_API_KEY")


def probe_env() -> dict:
    return {k: os.environ[k] for k in PROBE_ENV if os.environ.get(k)}


def load_backend(name: str):
    """按 entry point 加载后端实例（Picker 探测用）；没装抛 RuntimeFailure。"""
    return support.plugin("backends", name)


def snapshot_entry(subscription: str, result: Mapping, *, at: str) -> dict:
    """quota_status 的成功结果 → 账本 snapshot 条目。只取契约里的字段：百分比、计数、重置时刻；
    后端返回的其它东西（用户名、链接、原文）一概不进账本。"""
    windows = []
    for w in result.get("windows") or []:
        item: dict[str, Any] = {"window": w["window"], "used_pct": float(w["used_pct"])}
        if w.get("resets_at"):
            item["resets_at"] = utc(w["resets_at"])
        windows.append(item)
    entry: dict[str, Any] = {"schema": LEDGER_SCHEMA, "kind": "snapshot", "at": occurred(at),
                             "subscription": subscription, "source": "usage_probe", "windows": windows}
    if result.get("credits_used_pct") is not None:
        entry["credits_used_pct"] = float(result["credits_used_pct"])
    if result.get("requests_this_period") is not None:
        entry["requests_this_period"] = int(result["requests_this_period"])
    return entry


def probe_line(subscription: str, result: Mapping) -> str:
    """探测成功的一句人话（进 progress 的 note）：探测了 cc 的 /usage：5 小时 12%，每周 40%；月度 credits 0%。"""
    parts = [f"{X.window_label(w['window'])} {X.fmt_pct(float(w['used_pct']))}%" for w in result.get("windows") or []]
    line = f"探测了 {subscription} 的 /usage：" + ("，".join(parts) if parts else "没有窗口数据")
    if result.get("credits_used_pct") is not None:
        line += f"；月度 credits {X.fmt_pct(float(result['credits_used_pct']))}%"
    return line


def pool_nodes(loop: Mapping) -> dict[str, Mapping]:
    """loop 里带 params.executors 的节点 {名字: params}。"""
    return {n: nd["params"] for n, nd in loop["nodes"].items()
            if nd["kind"] in POOL_KINDS and (nd.get("params") or {}).get("executors")}


def preflight(loop: Mapping, source: str | Path | Mapping | None = None) -> tuple[dict | None, list[dict]]:
    """启动前检查（run、resume、simulate 共用）：loop 没用执行者池返回 (None, [])；用了就必须有可用的本机配置，
    且每个候选恰好属于一个额度源。source 可以是配置文件路径或已读好的配置（测试、simulate 注入），缺省按
    PULSELOOP_EXECUTORS / ~/.pulseloop/executors.json。返回 (配置, 错误)；错误形状同 BAD_REPO 那类：code message at fix。"""
    nodes = pool_nodes(loop)
    if not nodes:
        return None, []
    names = "、".join(nodes)

    def bad(code: str, message: str, fix: str = CONFIG_FIX, at: str = "") -> tuple[None, list[dict]]:
        return None, [{"code": code, "message": message, "at": at, "fix": fix}]

    if isinstance(source, Mapping):
        config, where = dict(source), "（调用方给的配置）"
        problems = [f"{'/'.join(map(str, e.absolute_path))}：{e.message}" for e in types.validate("executors", config)]
        problems += [f"{x['path']}：{x['message']}" for x in X.check_config(config)] if not problems else []
        if problems:
            return bad("BAD_EXECUTORS_CONFIG", f"loop 用了执行者池（节点 {names}），但{where}不能用：" + "；".join(problems))
    else:
        path = Path(source) if source is not None else cfg.config_path()
        where = str(path)
        try:
            config = cfg.load_config(path)
        except cfg.ExecutorsConfigError as e:
            return bad("BAD_EXECUTORS_CONFIG", f"loop 用了执行者池（节点 {names}），但{e}", "修正该配置文件，或用 PULSELOOP_EXECUTORS 指向正确的文件")
        if config is None:
            return bad("NO_EXECUTORS_CONFIG", f"loop 用了执行者池（节点 {names}），但找不到本机执行者配置 {path}")
    for node, params in nodes.items():
        for cand in params["executors"]:
            owned = X.owners(config, cand)
            if len(owned) == 1:
                continue
            why = ("不属于配置里的任何额度源" if not owned else f"同时属于多个额度源（{'、'.join(owned)}），配置有歧义")
            return bad("EXECUTOR_NO_SUBSCRIPTION", f"{node} 的候选执行者 {X.label(cand)} {why}（配置 {where}）",
                       "在配置的 subscriptions 里声明覆盖它的额度源，或让 loop recompile 换候选", at=f"/nodes/{node}/params/executors")
    return config, []


def utc(text: str) -> str:
    """未来时刻（reset_at、resets_at）→ 账本用的 UTC Z 串，向上取整到秒：按它恢复不会早一步。"""
    return X.iso(X.parse_time(text))


def occurred(text: str) -> str:
    """已发生时刻（各条目的 at）→ 账本用的 UTC Z 串，原样保留精度。不能向上取整：
    12:00:00.100 记成 12:00:01 的话，这一秒内的下一次选择会把它当未来条目排除在窗口外，漏算刚发生的消费。"""
    return X.iso_exact(X.parse_time(text))


def when(iso_text: str) -> str:
    """给人看的恢复时刻：向上取整到分钟，写全日期，标 UTC。"""
    dt = X.parse_time(iso_text)
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return f"{dt:%Y-%m-%d %H:%M} UTC"


def skip_items(skipped: list[Mapping]) -> str:
    return "；".join(f"{X.label(s['executor'])}（{SKIP_REASON_LABEL[s['reason']]}）：{s['detail']}" for s in skipped)


def none_prompt(node: str, selection: Mapping, *, failed: tuple[Mapping, str] | None = None) -> str:
    """全部候选都不可用时轮级暂停的一句话：每个候选为什么不能用，最早什么时候恢复（可以重新选择；没有就写要人处理），
    探测快照报了额度窗口重置时刻时另写一句"额度窗口 … 重置"。
    failed：刚因额度用完而失败的 (执行者, 额度源)，换人场景下说明起因。"""
    head = (f"{node} 的 {X.label(failed[0])}（额度源 {failed[1]}）额度用完，且没有别的可用执行者"
            if failed else f"{node} 没有可用的执行者")
    tail = (f"最早 {when(selection['earliest_recovery'])} 恢复，到时继续运行即可（会重新选择）"
            if selection.get("earliest_recovery") else "没有候选会自己恢复，需要人处理（登录、改配置或改候选）后再继续")
    if selection.get("window_resets_at"):
        # earliest_recovery 是最早可重新选择的时刻（如探测快照过期）；额度窗口真正重置的时刻另写（B-12，裁定 5）
        tail += f"；额度窗口 {when(selection['window_resets_at'])} 重置"
    notes = "；".join(w for w in dict.fromkeys(selection.get("warnings") or []) if w)
    if len(notes) > 600:
        notes = notes[:599] + "…"
    extra = f"（另：{notes}）" if notes else ""   # 探测失败、账本告警等也交给人看，免得只看到"没有可用"却不知道为什么
    return f"{head}：{skip_items(selection['skipped'])}。{tail}{extra}"


def switch_note(node: str, old: tuple[Mapping, str] | None, new: tuple[Mapping, str]) -> str:
    """换执行者重跑的一句话，如 implement 的 opencode-go（opencode-go/x）额度用完，换 commandcode（deepseek/x）。"""
    def who(pair):
        return f"{pair[1]}（{pair[0]['model']}）"
    return f"{node} 的 {who(old)}额度用完，换 {who(new)}" if old else f"{node} 的执行者额度用完，换 {who(new)}"


def apply_executor(params: Mapping, chosen: Mapping) -> dict:
    """选中的执行者换进 params，去掉 executors 和 pool：runtime 节点只看到 backend/model/effort。
    执行者自带 effort 优先于节点自己的 effort。"""
    out = {k: v for k, v in params.items() if k not in ("executors", "pool")}
    out["backend"], out["model"] = chosen["backend"], chosen["model"]
    if chosen.get("effort"):
        out["effort"] = chosen["effort"]
    return out


def foreign_session(params: Mapping, chosen: Mapping, upstream_backend: str | None, upstream: Mapping | None) -> dict:
    """session_from 指向另一个 backend 的上游会话时无法续接：去掉 session_from 开新会话，
    把上游的总结带进任务；同一 backend（或不知道上游用的谁）照旧 fork。"""
    src = params.get("session_from")
    if not src or not upstream_backend or upstream_backend == chosen["backend"]:
        return dict(params)
    out = {k: v for k, v in params.items() if k != "session_from"}
    summary = (upstream or {}).get("summary")
    block = f"\n\n上游 {src} 用 {upstream_backend} 完成，它的会话不能跨后端续接，这是新会话。"
    if isinstance(summary, str) and summary.strip():
        block += f"\n上游 {src} 的总结：\n{summary.strip()}"
    out["task"] = f"{out['task']}{block}"
    return out


def _finite(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def usage_of(result: Mapping) -> dict:
    """result.usage → 账本 usage：后端报多少记多少，没报的字段不写。cost 缺币种按 state 的约定当 USD；
    tokens 取 total_tokens，没有就取输入加输出。"""
    u = result.get("usage") or {}
    out: dict[str, Any] = {}
    if _finite(u.get("cost")) and u["cost"] >= 0:
        out["cost"], out["currency"] = u["cost"], u.get("currency") or "USD"
    if isinstance(u.get("total_tokens"), int) and not isinstance(u["total_tokens"], bool) and u["total_tokens"] >= 0:
        out["tokens"] = u["total_tokens"]
    else:
        parts = [u[k] for k in ("input_tokens", "output_tokens") if isinstance(u.get(k), int) and not isinstance(u.get(k), bool)]
        if parts and sum(parts) >= 0:
            out["tokens"] = sum(parts)
    return out


def charge_id(head: Mapping, branch: str, round: int, node: str, attempt: int) -> str:
    """一次尝试的消费身份。head 是本运行事件日志的第一条（run_started）：它的 id 含运行的工作区路径，
    ts 到毫秒，所以别的仓库里同名的运行、删掉重建的同名运行都不会撞；支线、轮、节点、尝试号区分同一运行里的每次调用。"""
    return digest({"run": {"id": head["id"], "ts": head["ts"]}, "branch": branch, "round": round,
                   "node": node, "attempt": attempt})


def charge_entry(executor: Mapping, subscription: str, result: Mapping, *, at: str, run_id: str, node: str,
                 ident: Mapping | None = None) -> dict:
    """一次调用的 charge。ident = {charge_id, branch, round, attempt}（运行里总是给；simulate 不给，
    没有身份的条目在账本里每条单独算）。at 取结果事件的 ts，原样保留精度。"""
    entry = {"schema": LEDGER_SCHEMA, "kind": "charge", "at": occurred(at), "subscription": subscription,
             "executor": dict(executor), "usage": usage_of(result), "calls": 1, "run_id": run_id, "node": node}
    if ident is not None:
        entry.update(branch=ident["branch"], round=ident["round"], attempt=ident["attempt"], charge_id=ident["charge_id"])
    return entry


def exhausted_entry(executor: Mapping, subscription: str, result: Mapping, *, at: str) -> dict:
    """quota_exhausted 失败 → 账本 exhausted。恢复信息格式不合规只丢该字段；at 取 node_failed 事件的 ts，
    同一次失败怎么重复补记都是同一条（fold 去重），崩溃恢复时可以放心补。"""
    err = result.get("error") or {}
    entry: dict[str, Any] = {"schema": LEDGER_SCHEMA, "kind": "exhausted", "at": occurred(at), "subscription": subscription,
                             "executor": dict(executor), "message_digest": digest(str(err.get("message", "")))}
    reset = err.get("reset_at")
    if isinstance(reset, str):
        try:
            entry["reset_at"] = utc(reset)
        except X.ExecutorsError:
            pass
    ra = err.get("retry_after_seconds")
    if _finite(ra) and ra >= 0:
        entry["retry_after_seconds"] = int(math.ceil(ra))
    return entry


def settled(events: list[Mapping]) -> list[dict]:
    """事件日志 → 已落结果的尝试该有的账本条目，与 Runner._account 当时写的相同：charge 一条，quota_exhausted 另加 exhausted。
    只认带 charge_id 的结果事件：执行者与额度源取同一尝试（支线、轮、节点、尝试号）在它之前最近一次 executor_selected，
    用量取结果的 usage，at 取结果事件的 ts。找不到选择记录的不猜。
    没有 charge_id 的结果一律不出：旧日志（当时已按旧口径记过或已丢，补了会和旧条目重复）、跑前失败与中断收尾
    （根本没调用，或只有部分用量——progress 里的 usage 是累计值，补进来会多算）。"""
    picked: dict[tuple, tuple[dict, str]] = {}
    out: list[dict] = []
    for e in events:
        key = (e.get("branch"), e.get("round"), e.get("node"), e.get("attempt"))
        if e["type"] == "executor_selected":
            picked[key] = (thaw(e["payload"]["executor"]), e["payload"]["subscription"])
        elif e["type"] in RESULT_EVENTS and e["payload"].get("charge_id") and key in picked:
            executor, sub = picked[key]
            result = thaw(e["payload"]["result"])
            ident = {"branch": e["branch"], "round": e["round"], "attempt": e["attempt"], "charge_id": e["payload"]["charge_id"]}
            out.append(charge_entry(executor, sub, result, at=e["ts"], run_id=e["run_id"], node=e["node"], ident=ident))
            if (result.get("error") or {}).get("kind") == "quota_exhausted":
                out.append(exhausted_entry(executor, sub, result, at=e["ts"]))
    return out


class Picker:
    """配置 + 账本 + 时钟 → select。账本是文件路径（运行时）或条目列表（simulate / 测试注入，纯内存）。
    账本读写失败不让运行失败：读不了就只按本运行已知的记账选，写不了就把条目留在内存里并返回 warning。

    probe_backend：(backend 名) → 后端实例，缺省 None 表示不做任何 /usage 探测（simulate 与测试的默认，
    永不真实探测）；运行入口（run.py）传按 entry point 加载的函数。额度源配了 probe、快照过期且后端实现了
    quota_status 时，choose 在 select 之前先探测一次，结果写进账本（别的运行可以复用）；探测失败只给
    warning 并按原有规则继续选。同一运行里同一额度源的探测不并发（每额度源一把 async 锁），失败过的
    额度源按 probe.every 退避后再试。

    账本写不进去的条目留在 unwritten：本运行之后的选择照算，下次写成功（record）、运行器收尾（flush）或
    换了运行器后按日志补记（reconcile）时再写；对"其实已落盘"的按身份对掉（charge 按 charge_id，其余逐字）。"""

    def __init__(self, config: Mapping, *, ledger: str | Path | list | None, clock,
                 probe_backend=None, env: Mapping | None = None):
        self.config = config
        self.clock = clock
        self.path = Path(ledger) if isinstance(ledger, (str, Path)) else None
        self.mem: list[dict] = [] if ledger is None or self.path is not None else ledger
        self.unwritten: list[dict] = []
        self._confirmed: list[dict] = []   # 本运行已确认写入账本的条目：账本遇 LedgerBusy 等读失败时仍照算，不遗忘
        self._later: list[str] = []   # 补记时的提醒：没有在跑的节点可挂，随下一次选择的 warnings 发出
        self._probe_backend = probe_backend
        self._probe_env = dict(env) if env is not None else probe_env()
        self._probe_locks: dict[str, asyncio.Lock] = {}
        self._probe_failed: dict[str, datetime] = {}   # 额度源 → 最近一次探测失败的时刻（按 probe.every 退避后重试）

    async def _entries(self) -> tuple[list[dict], list[str]]:
        warnings: list[str] = []
        entries: list[dict] = []
        read_ok = False
        if self.path is not None:
            try:
                read = await ledger_io.read_entries(self.path)
            except LedgerError as e:
                warnings.append(f"账本读不了，这次只按本运行已知的记账选择：{e}")
            else:
                read_ok = True
                entries = list(read.entries)
                if read.problems:
                    warnings.append(f"账本 {self.path} 有 {len(read.problems)} 行读不了，已跳过（其余照用）")
        if self.path is not None and not read_ok:
            return self.mem + self._confirmed + self.unwritten, warnings
        return entries + self.mem + self._pending(entries), warnings

    def _pending(self, in_file: list[dict]) -> list[dict]:
        """还没写进账本的条目：写入报了错但其实已经落盘的（如 fsync 失败）对掉，不重复计数。
        带 charge_id 的 charge 按身份对（文件里有同一身份就是它），别的尝试即使用量与时刻完全相同也照算；
        其余条目逐字一条抵一条。"""
        return L.missing(in_file, self.unwritten)

    def _fold(self, entries: list[dict], warnings: list[str]) -> X.QuotaState:
        try:
            return X.fold(entries)
        except X.ExecutorsError as e:
            warnings.append(f"账本里有不合法的条目，这次只按本运行已知的记账选择：{e}")
            return X.fold(self.mem + self._confirmed + self.unwritten)

    async def _read_quota(self, warnings: list[str]) -> X.QuotaState:
        entries, read_warnings = await self._entries()
        warnings.extend(read_warnings)
        return self._fold(entries, warnings)

    async def _probe_sub(self, sid: str, state: X.QuotaState, warnings: list[str]) -> X.QuotaState:
        """配了 probe、快照不新鲜、后端实现了 quota_status 才探测；返回最新的账本状态。
        失败后按 probe.every 退避，过了再试。"""
        sub_cfg = (self.config.get("subscriptions") or {}).get(sid) or {}
        if not X.probe_configured(sub_cfg):   # probe: {} 也是配了（取缺省 30m/95），只有缺键才不探
            return state
        now = X.parse_time(self.clock())
        every, _ = X.probe_params(sub_cfg)
        failed_at = self._probe_failed.get(sid)
        if failed_at is not None and (now - failed_at).total_seconds() < every:
            return state
        if X.snapshot_fresh(sub_cfg, state.get(sid).snapshot, now):
            return state
        try:
            instance = self._probe_backend(sub_cfg["backend"])
        except Exception as e:  # 后端没装/加载失败：探测不了，按原有规则选
            self._probe_failed[sid] = now
            warnings.append(f"探测 {sid} 的用量失败（按账本原有规则继续选）：{str(e)[:200]}")
            return state
        quota = getattr(instance, "quota_status", None)
        if quota is None:
            return state   # 后端没实现探测：不探也不算失败（每次 choose 重新看一眼很便宜）
        lock = self._probe_locks.setdefault(sid, asyncio.Lock())
        async with lock:
            # 快照、失败退避和结果发布都在同一把锁内；排队者不能用入锁前的状态。
            now = X.parse_time(self.clock())
            state = await self._read_quota(warnings)
            if X.snapshot_fresh(sub_cfg, state.get(sid).snapshot, now):
                return state   # 直接复用锁内读到的新版账本
            failed_at = self._probe_failed.get(sid)
            if failed_at is not None and (now - failed_at).total_seconds() < every:
                return state
            try:
                result = await quota(self._probe_env)
            except Exception as e:  # noqa: BLE001 - 后端实现坏了不该打断选择
                result = {"ok": False, "message": f"额度探测出错：{type(e).__name__}"}
            if result.get("ok"):
                self._probe_failed.pop(sid, None)
                warnings.append(probe_line(sid, result))
                warn = await self.record(snapshot_entry(sid, result, at=self.clock()))
                if warn:
                    warnings.append(warn)
                return await self._read_quota(warnings)
            self._probe_failed[sid] = X.parse_time(self.clock())
            warnings.append(f"探测 {sid} 的用量失败（按账本原有规则继续选）：{str(result.get('message'))[:200]}")
            return state

    async def choose(self, candidates: list[Mapping], *, read_only: bool, effort: str | None = None) -> dict:
        """按候选顺序选第一个可用的；返回 kernel select 的结果，warnings 里并入账本读取问题与探测情况。
        探测按候选顺序懒做：先看第 1 个候选所属额度源（快照过期才探），能选就停，选不上才轮到下一个——
        已经选中的执行者后面的额度源不会被探测。探测成功就重读账本再算。"""
        entries, warnings = await self._entries()
        warnings, self._later = self._later + warnings, []
        state = self._fold(entries, warnings)
        need = {"read_only": read_only, "effort": effort}
        if self._probe_backend is not None:
            probed: set[str] = set()
            for i, cand in enumerate(candidates):
                for sid in X.owners(self.config, cand):
                    if sid not in probed:
                        probed.add(sid)
                        state = await self._probe_sub(sid, state, warnings)
                prefix = candidates[:i + 1]
                if X.select(prefix, self.config, state, X.parse_time(self.clock()), need,
                            cfg.incapable(prefix, read_only=read_only, effort=effort))["chosen"] is not None:
                    break
        selection = X.select(candidates, self.config, state, X.parse_time(self.clock()), need,
                             cfg.incapable(candidates, read_only=read_only, effort=effort))
        return {**selection, "warnings": list(dict.fromkeys(warnings + list(selection["warnings"])))}

    async def record(self, entry: dict, *, once: bool = False) -> str | None:
        """追加一条账本记录；失败只返回一句 warning，条目留在内存里供本运行后续选择使用。
        once=True：账本里已有同一条就不再写（崩溃恢复时补记同一次失败用；charge 按 charge_id 认，其余逐字）。"""
        if once:
            known, _ = await self._entries()
            if L.contains(known, entry):
                return None
        if self.path is None:
            self.mem.append(entry)
            return None
        try:
            await ledger_io.append(self.path, entry)
        except LedgerError as e:
            self.unwritten.append(entry)
            return f"账本写入失败，这次记账先留在本运行内存里（之后选择照算，写成功或 resume 时按日志补记）：{e}"
        self._confirmed.append(dict(entry))
        await self.flush()
        return None

    async def flush(self) -> str | None:
        """账本又能写了：把之前写不进去的条目补写进去（文件里已有同一条的不再写：charge 按 charge_id，其余逐字），
        成功的从内存移除。补写失败返回原因、条目留到下次（运行器收尾时没人看也无妨，下个运行器会按日志 reconcile）。"""
        if not self.unwritten or self.path is None:
            return None
        try:
            in_file = list((await ledger_io.read_entries(self.path)).entries)
        except LedgerError as e:
            return str(e)
        todo = self._pending(in_file)
        already = L.missing(todo, self.unwritten)
        if already:
            self._confirmed.extend(L.missing(self._confirmed, already))
        self.unwritten = []
        for i, entry in enumerate(todo):
            try:
                await ledger_io.append(self.path, entry)
            except LedgerError as e:
                self.unwritten = todo[i:]   # 写入后才报错的（fsync）也留着：下次读文件按身份对掉，不会重复
                return str(e)
            self._confirmed.append(dict(entry))
        return None

    async def reconcile(self, events: list[Mapping]) -> tuple[int, str | None]:
        """换了运行器（resume、正常暂停后再跑、运行器崩溃后）按事件日志补记：带 charge_id 的结果事件对应的 charge
        （额度用完的另补 exhausted）账本里没有的，补写进去。账本和本运行内存里已有的不再记，所以重复 reconcile
        不重复收费；写不进去的留在 unwritten（之后的选择照算），提醒随下一次选择的 note 发出。
        返回 (这次没能确认落盘的条数, 原因)：账本读不了时无法确认哪些已在，按全部未完成算；(0, None) 即没有缺账或已补齐。"""
        expected = settled(events)
        if expected:
            known, _ = await self._entries()   # 账本 + 本运行内存（含待写）：已有的不再加
            todo = L.missing(known, expected)
            if self.path is None:
                self.mem.extend(todo)
                return 0, None
            already = L.missing(todo, expected)
            if already:
                self._confirmed.extend(L.missing(self._confirmed, already))
            self.unwritten += todo
        if not self.unwritten:
            return 0, None
        why = await self.flush()               # 上次留在内存里的待写也趁这次一起补
        left = [e for e in expected if L.contains(self.unwritten, e)]
        if left:
            self._later.append(f"账本补记 {len(left)} 条没写进去，先留在本运行内存里（之后的选择照算，下次写成功再补）：{why}")
        return len(left), why


@dataclass
class Settlement:
    """一次公共恢复入口调用的补记状态，结构化地带到调用结束，不靠提醒文字传递。
    picker.unwritten 是这次补记里还没确认落盘的条目（只含按日志复原出的补记条目），why 是最近一次没能确认的原因。
    同一次调用里后面的步骤（运行器的 reconcile_ledger、drive 收尾的 flush）可能把它们写进去，所以最终提醒不看入口那一刻，
    看 confirm()：调用结束前对还没确认的条目按身份再核对一次。"""
    picker: Picker | None = None
    why: str | None = None

    @property
    def pending(self) -> int:
        return len(self.picker.unwritten) if self.picker is not None else 0

    async def confirm(self) -> str | None:
        """调用结束时的最终提醒。全部已确认就什么都不读，直接 None；还有没确认的才读一次账本：同一 charge_id
        已在账本里（这次调用里别处补上了，或写入报错其实已落盘）就算完成，仍缺的再试写一次（按身份，不会重复）。
        仍没确认的条数大于 0 才返回"额度账本补记未完成：N 条…"，N 是此刻还没确认的条数，部分补上了不会说成全部未完成。"""
        if not self.pending:
            return None
        why = await self.picker.flush()
        if why:
            self.why = why
        if not self.pending:
            return None
        return (f"额度账本补记未完成：{self.pending} 条已完成调用的记账没能确认写进账本（{self.why}）；运行结果不变，"
                f"账本恢复后再 resume 会按日志补上，已在账本里的不会重复记")


async def settle_ledger(loop: Mapping, events: list[Mapping], *, ledger: str | Path | list | None = None) -> Settlement:
    """公共恢复入口的补记（services.resume 的 resume 与 record_answer 共用：CLI 前台与 --detach、MCP、TUI、派生运行器
    都经过它们，定局、只看不答、留言这些不起运行器的提前返回也在内）。只看事件日志里已有的完整消费事实
    （带 charge_id 的结果事件 + 同尝试的 executor_selected），只写账本：不跑节点、不写事件、不发布、不动工作树，
    所以已清理工作树的运行照样能补，本机执行者配置坏了也照样能补（补记不读配置）。
    没用执行者池的 loop 什么都不碰（连账本都不读）。返回 Settlement：调用方在调用结束时用 confirm() 得到最终提醒
    并进 Outcome.warning——没能确认落盘（账本读写失败、写入报错）就照实说，不能让人以为已经补完，
    也不能把这次调用里已经补上的说成没补。ledger 缺省按 PULSELOOP_LEDGER。"""
    if not pool_nodes(loop):
        return Settlement()
    picker = Picker({}, ledger=cfg.ledger_path() if ledger is None else ledger, clock=None)   # 补记不选人，用不到配置与时钟
    _, why = await picker.reconcile(events)
    return Settlement(picker, why)
