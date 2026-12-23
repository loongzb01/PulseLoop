"""executors 命令的用例：本机执行者调度的人工入口。CLI 与 MCP 共用，这里不解析 argv、不排版。

  status  只读。每个额度源：最近一次登录检查、各窗口已用量与上限、冷却到何时、最近一次额度用完的时间。
  check   对每个额度源调后端的 auth_status（只跑不调模型的子命令），结果作为 login 条目追加进账本。
  pick    只读。按配置和账本从池里试选一个执行者，输出 kernel.executors.select 的结果；不记账、不发事件。
  reset   往账本追加一条人工 reset（by=human），清掉该额度源严格早于它的冷却；不清窗口累计与登录失败。

配置位置与账本位置来自 runtime/executors_config（config_path / ledger_path，环境变量可换）；测试里显式传 config_path / ledger。
账本是跨运行共享的全局文件，只追加；status 与 pick 不写它，check 与 reset 各追加一条（check 是每个额度源一条）。
不出现凭据：登录说明由后端先写成不含 key 的话，这里再按节点 env 脱敏、截断到 500 字。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

from pulseloop.kernel import executors as X
from pulseloop.kernel.ledger import SCHEMA as LEDGER_SCHEMA, LedgerError
from pulseloop.runtime import executors_config as E, ledger_io, support

from .common import Outcome
from .executor_run import probe_env, probe_line, snapshot_entry

ACTIONS = ("status", "check", "pick", "reset")
MESSAGE_LIMIT = 500


def _err(code: str, message: str, fix: str = "", at: str = "") -> dict:
    return {"code": code, "message": message, "at": at, "fix": fix}


def _invalid(*errors: dict) -> Outcome:
    return Outcome("invalid", errors=list(errors))


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _utc(dt: datetime) -> str:
    """未来时刻（冷却到期、窗口重置）：向上取整到秒。"""
    return X.iso(dt)


def _at(dt: datetime) -> str:
    """已发生时刻（登录检查、探测、reset、额度用完）：原样保留精度，不取整到未来。"""
    return X.iso_exact(dt)


class _Setup:
    """配置与账本的读取结果。error 非空时调用方直接返回它。"""

    def __init__(self, config_path, ledger, now):
        self.cfg_path = Path(config_path) if config_path is not None else E.config_path()
        self.ledger = Path(ledger) if ledger is not None else E.ledger_path()
        self.now = _now(now)
        self.config: dict | None = None
        self.entries: list[dict] = []
        self.problems: list[dict] = []
        self.state: X.QuotaState = X.QuotaState()
        self.error: Outcome | None = None

    def load(self, *, need_config: bool) -> "_Setup":
        try:
            self.config = E.load_config(self.cfg_path)
        except E.ExecutorsConfigError as e:
            self.error = _invalid(_err("EXECUTORS_CONFIG", str(e), "executors status"))
            return self
        if self.config is None and need_config:
            self.error = _invalid(_err(
                "NO_EXECUTORS_CONFIG", f"没有执行者配置 {self.cfg_path}", "",
                "复制 docs/plans/2026-10-18-executors/executors.example.json 到这个位置再按自己的套餐改；"
                "环境变量 PULSELOOP_EXECUTORS 可指定别的位置"))
        return self

    async def read_ledger(self) -> "_Setup":
        try:
            got = await ledger_io.read_entries(self.ledger)
        except LedgerError as e:
            self.error = _invalid(_err("LEDGER_ERROR", str(e), "executors status"))
            return self
        self.entries, self.problems = got.entries, got.problems
        try:
            self.state = X.fold(self.entries)
        except X.ExecutorsError as e:   # 条目都过了 schema，仍折不出状态（数值异常等）：当账本不可用，不让异常漏出去
            self.error = _invalid(_err("LEDGER_ERROR", f"账本 {self.ledger} 折不出状态：{e}", "executors status"))
        return self

    def problem_lines(self) -> list[str]:
        shown = [p["detail"] for p in self.problems[:5]]
        more = len(self.problems) - len(shown)
        return shown + ([f"……另有 {more} 条账本问题"] if more > 0 else [])


# ---------------------------------------------------------------- status

def _money(unit: str, used: Decimal, mx: Decimal) -> str:
    def trim(d: Decimal) -> str:
        return format(d.normalize(), "f")
    if unit == "usd":
        return f"${format(used, '.2f')} / ${trim(mx)}"
    suffix = {"credits": " credits", "tokens": " token", "calls": " 次调用"}[unit]
    return f"{trim(used)} / {trim(mx)}{suffix}"


def _when(dt: datetime, now: datetime, *, future: bool) -> str:
    """给人看的时刻：与 now 同一 UTC 日只写 HH:MM，否则带月日；一律标 UTC。
    future=True（冷却到期）向上取整到分钟；future=False（登录检查、额度用完，已发生）向下取整，
    已发生的时刻不显示成未来。与 kernel/executors.py 的 _clock 同一约定。"""
    dt = dt.astimezone(timezone.utc)
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + (timedelta(minutes=1) if future else timedelta(0))
    return f"{dt:%H:%M} UTC" if dt.date() == now.date() else f"{dt:%m-%d %H:%M} UTC"


def _cooldowns(sub_cfg: Mapping, st: X.SubState, now: datetime) -> list[dict]:
    """还在冷却中的：subscription 范围合成一条（取各 exhausted 到期点的最大值）；model 范围每个 backend+model 一条。"""
    if sub_cfg.get("cooldown_scope", "subscription") == "model":
        per: dict[tuple, datetime] = {}
        for x in st.exhausted:
            until = X.cooldown_until(sub_cfg, x)
            per[x.executor] = max(per.get(x.executor, until), until)
        return [{"scope": "model", "backend": b, "model": m, "until": _utc(u)}
                for (b, m), u in sorted(per.items()) if u > now]
    ends = [X.cooldown_until(sub_cfg, x) for x in st.exhausted]
    until = max(ends) if ends else None
    return [{"scope": "subscription", "until": _utc(until)}] if until is not None and until > now else []


def _snapshot_info(sid: str, sub_cfg: Mapping, snap: X.Snapshot | None, now: datetime) -> dict | None:
    """最近一次用量探测的显示：各窗口百分比与重置时间、查询时间、是否已过期（复用 kernel.executors.snapshot_fresh）。
    额度源没配 probe 时快照不参与调度，stale 恒为 False（只展示，不谈过期）。"""
    if snap is None:
        return None
    probe_cfg = sub_cfg.get("probe") or {}
    stale = X.probe_configured(sub_cfg) and not X.snapshot_fresh(sub_cfg, snap, now)
    windows = [{"window": w.window, "used_pct": w.used_pct,
                **({"resets_at": _utc(w.resets_at)} if w.resets_at else {})} for w in snap.windows]
    text = f"最近一次 /usage 探测（{_when(snap.at, now, future=False)}）：" + "、".join(
        f"{X.window_label(w.window)}窗口 {X.fmt_pct(w.used_pct)}%"
        + (f"（{_when(w.resets_at, now, future=True)} 重置）" if w.resets_at else "") for w in snap.windows)
    if snap.credits_used_pct is not None:
        text += f"；月度 credits 已用 {X.fmt_pct(snap.credits_used_pct)}%"
    if snap.requests_this_period is not None:
        text += f"，本期 {snap.requests_this_period} 次请求"
    if stale:
        if (now - snap.at).total_seconds() > X.probe_params(sub_cfg)[0]:
            text += f"（已过期：超过探测间隔 {probe_cfg.get('every', X.DEFAULT_PROBE_EVERY)}）"
        else:
            text += "（已过期：已有窗口过重置时间，需重新探测）"
    return {"at": _at(snap.at), "stale": stale, "windows": windows,
            "credits_used_pct": snap.credits_used_pct, "requests_this_period": snap.requests_this_period,
            "text": text}


def _status_data(setup: _Setup) -> dict:
    config, now = setup.config or {}, setup.now
    state = setup.state
    last_exhausted: dict[str, datetime] = {}   # 含已被 reset 清掉的：问的是"最近一次用完是什么时候"
    for e in setup.entries:
        if e["kind"] == "exhausted":
            at = X.parse_time(e["at"])
            if e["subscription"] not in last_exhausted or at > last_exhausted[e["subscription"]]:
                last_exhausted[e["subscription"]] = at
    subs, lines, warnings = [], [], []
    for sid in sorted(config.get("subscriptions") or {}):
        sub_cfg, st = config["subscriptions"][sid], state.get(sid)
        login = None
        if st.login is not None:
            login = {"ok": st.login.ok, "at": _at(st.login.at), **({"message": st.login.message} if st.login.message else {})}
        limits = []
        for lim in sub_cfg.get("limits") or []:
            win = X.parse_duration(lim["window"])
            used, _, unmeasured = X.usage_in_window(st, lim["unit"], win, now)
            mx = Decimal(str(lim["max"]))
            limits.append({"window": lim["window"], "unit": lim["unit"], "used": float(used), "max": float(mx),
                           "text": f"{lim['window']} 窗口已用 {_money(lim['unit'], used, mx)}"
                                   + ("（已用完）" if used >= mx else "")})
            if unmeasured:
                warnings.append(f"{sid} {lim['window']} 窗口内有 {unmeasured} 条记账对 {lim['unit']} 不适用，未计入已用量")
        cooling = _cooldowns(sub_cfg, st, now)
        last = last_exhausted.get(sid)
        snapshot = _snapshot_info(sid, sub_cfg, st.snapshot, now)
        subs.append({"id": sid, "backend": sub_cfg["backend"], "models": list(sub_cfg["models"]), "login": login,
                     "limits": limits, "cooldown": cooling, "snapshot": snapshot,
                     "last_exhausted": _at(last) if last is not None else None})
        head = f"{sid}（{sub_cfg['backend']}：{'、'.join(sub_cfg['models'])}）"
        login_text = ("登录未检查" if login is None else
                      f"登录正常（{_when(st.login.at, now, future=False)} 检查）" if login["ok"] else
                      f"未登录（{_when(st.login.at, now, future=False)} 检查）")
        # 没声明上限的额度源：只有配了 probe 的快照才参与调度（阈值跳过），头部才写"按探测"；过期了也要在头部标出来，
        # 没配 probe 的旧快照只在末尾展示，不写成"按探测"让人以为调度在用它（审计 C12）
        if st.snapshot is not None and st.snapshot.windows and X.probe_configured(sub_cfg):
            undeclared = ("无声明上限，按探测" + ("（已过期）" if snapshot and snapshot["stale"] else "") + "："
                          + "、".join(f"{w.window} 窗口 {X.fmt_pct(w.used_pct)}%" for w in st.snapshot.windows))
        elif st.snapshot is not None and st.snapshot.windows:
            undeclared = "没有声明窗口上限（有旧探测记录，仅展示）"
        else:
            undeclared = "没有声明窗口上限"
        parts = [login_text, *([lim["text"] for lim in limits] or [undeclared])]
        for c in cooling:
            who = f"{c['model']} " if c["scope"] == "model" else ""
            parts.append(f"{who}冷却到 {_when(X.parse_time(c['until']), now, future=True)}")
        if not cooling:
            parts.append("不在冷却")
        if last is None:
            parts.append("最近一次额度用完 没有记录")
        elif st.last_reset is not None and st.last_reset > last:
            parts.append(f"曾于 {_when(last, now, future=False)} 额度用完（已重置）")
        else:
            parts.append(f"最近一次额度用完 {_when(last, now, future=False)}")
        if snapshot is not None:
            parts.append(snapshot["text"])
        lines.append(head + "：" + "；".join(parts))
    return {"config": str(setup.cfg_path), "ledger": str(setup.ledger), "configured": setup.config is not None,
            "now": _utc(now), "subscriptions": subs, "lines": lines, "warnings": warnings,
            "ledger_problems": setup.problem_lines()}


async def status(*, config_path=None, ledger=None, now: datetime | None = None) -> Outcome:
    """纯读：不创建账本、不写任何文件。没有配置不是错，说明在哪里放。"""
    setup = _Setup(config_path, ledger, now).load(need_config=False)
    if setup.error:
        return setup.error
    if setup.config is None:
        return Outcome("success", data={
            "config": str(setup.cfg_path), "ledger": str(setup.ledger), "configured": False, "now": _utc(setup.now),
            "subscriptions": [], "warnings": [], "ledger_problems": [],
            "lines": [f"没有执行者配置 {setup.cfg_path}：没有额度源和池，loop 里的 with.pool 用不了；"
                      "示例见 docs/plans/2026-10-18-executors/executors.example.json"]})
    await setup.read_ledger()
    if setup.error:
        return setup.error
    data = _status_data(setup)
    data["lines"] += data["warnings"] + data["ledger_problems"]
    return Outcome("success", data=data)


# ---------------------------------------------------------------- check

async def check(*, config_path=None, ledger=None, now: datetime | None = None,
                load_backend: Callable[[str], Any] | None = None, env: Mapping | None = None) -> Outcome:
    """对每个额度源跑一次后端的 auth_status 并追加 login。没有 auth_status 的后端跳过并说明，不追加。
    后端实现了 quota_status 的额度源再探测一次用量（不调模型，如 commandcode 的 /usage 浮层）：
    成功把 snapshot 追加进账本，失败只在结果里报告、不写账本。
    load_backend(name) 返回后端实例，缺省按 entry point 找（support.plugin）；测试传假的。"""
    setup = _Setup(config_path, ledger, now).load(need_config=True)
    if setup.error:
        return setup.error
    config, load = setup.config, load_backend or (lambda name: support.plugin("backends", name))
    env = dict(env) if env is not None else probe_env()
    results, lines = [], []
    cache: dict[tuple, dict] = {}
    quota_cache: dict[str, dict] = {}
    for sid in sorted(config["subscriptions"]):
        sub = config["subscriptions"][sid]
        backend, models = sub["backend"], list(sub["models"])
        item: dict = {"subscription": sid, "backend": backend}
        try:
            instance = load(backend)
        except support.RuntimeFailure as e:
            item.update(ok=False, account=None, recorded=False, message=str(e)[:MESSAGE_LIMIT])
            results.append(item)
            lines.append(f"{sid}：检查不了——{item['message']}")
            continue
        method = getattr(instance, "auth_status", None)
        if method is None:
            item.update(ok=None, account=None, recorded=False, message=f"{backend} 后端没有登录检查，跳过")
            results.append(item)
            lines.append(f"{sid}：{item['message']}")
            continue
        key = (backend, tuple(models))
        if key not in cache:
            try:
                cache[key] = await method(env, models)
            except Exception as e:  # noqa: BLE001 - 后端实现坏了不该打断别的额度源的检查
                cache[key] = {"ok": False, "account": None, "message": f"登录检查出错：{type(e).__name__}"}
        got = cache[key]
        ok, account = bool(got.get("ok")), got.get("account") if isinstance(got.get("account"), str) else None
        message = support.redact(str(got.get("message") or ""), env)
        if account:
            message = f"{message}（账号 {account}）" if message else f"账号 {account}"
        message = message[:MESSAGE_LIMIT]
        entry = {"schema": LEDGER_SCHEMA, "kind": "login", "at": _at(setup.now), "subscription": sid, "ok": ok}
        if message:
            entry["message"] = message
        try:
            await ledger_io.append(setup.ledger, entry)
        except LedgerError as e:
            return _invalid(_err("LEDGER_ERROR", str(e), "executors status"))
        item.update(ok=ok, account=account, recorded=True, message=message)
        results.append(item)
        lines.append(f"{sid}：{'登录正常' if ok else '未登录'}" + (f"——{message}" if message else ""))
        quota = getattr(instance, "quota_status", None)
        if quota is not None:
            if backend not in quota_cache:
                try:
                    quota_cache[backend] = await quota(env)
                except Exception as e:  # noqa: BLE001 - 探测坏了不该打断别的额度源
                    quota_cache[backend] = {"ok": False, "message": f"额度探测出错：{type(e).__name__}"}
            probed = quota_cache[backend]
            if probed.get("ok"):
                snap = snapshot_entry(sid, probed, at=_at(setup.now))
                try:
                    await ledger_io.append(setup.ledger, snap)
                except LedgerError as e:
                    return _invalid(_err("LEDGER_ERROR", str(e), "executors status"))
                item["snapshot"] = {"at": snap["at"], "windows": snap["windows"]}
                lines.append(f"{sid}：{probe_line(sid, probed)}（已记账）")
            else:
                note = str(probed.get("message") or "")[:MESSAGE_LIMIT]
                item["probe"] = {"ok": False, "message": note}
                lines.append(f"{sid}：用量探测失败（不写账本）——{note}")
    return Outcome("success", data={"config": str(setup.cfg_path), "ledger": str(setup.ledger),
                                    "now": _utc(setup.now), "results": results, "lines": lines})


# ---------------------------------------------------------------- pick

async def pick(pool: str | None, *, read_only: bool = False, config_path=None, ledger=None,
               now: datetime | None = None, incapable: Callable | None = None) -> Outcome:
    """纯读：select 的结果原样放进 data（chosen / subscription / skipped / earliest_recovery / warnings），
    另加 pool、read_only、now、lines。不写账本、不发事件，loop 之外的脚本也能用。
    incapable 缺省用 executors_config.incapable（后端没装、要求只读但后端不支持），测试可传别的。"""
    if not pool:
        return _invalid(_err("MISSING_ARG", "pick 需要 --pool 池名", "executors pick --pool 池名"))
    setup = _Setup(config_path, ledger, now).load(need_config=True)
    if setup.error:
        return setup.error
    pools = setup.config.get("pools") or {}
    if pool not in pools:
        return _invalid(_err("UNKNOWN_POOL", f"池 {pool!r} 不在 {setup.cfg_path} 里；现有池：{sorted(pools) or '（没有）'}",
                             "executors status"))
    await setup.read_ledger()
    if setup.error:
        return setup.error
    candidates = pools[pool]
    why = (incapable or E.incapable)(candidates, read_only=read_only)
    result = X.select(candidates, setup.config, setup.state, setup.now,
                      {"read_only": read_only, "effort": None}, why)
    lines = []
    if result["chosen"]:
        lines.append(f"池 {pool} 选 {X.label(result['chosen'])}（额度源 {result['subscription']}）")
    else:
        lines.append(f"池 {pool} 没有可用的候选" + (f"，最早 {result['earliest_recovery']} 恢复" if result["earliest_recovery"]
                                                       else "，没有会自己恢复的候选（要人介入）"))
    lines += [f"跳过 {X.label(s['executor'])}：{s['detail']}" for s in result["skipped"]]
    lines += result["warnings"] + setup.problem_lines()
    return Outcome("success", data={"pool": pool, "read_only": read_only, "now": _utc(setup.now), **result,
                                    "ledger_problems": setup.problem_lines(), "lines": lines})


# ---------------------------------------------------------------- reset

async def reset(source: str | None, *, by: str = "human", config_path=None, ledger=None,
                now: datetime | None = None) -> Outcome:
    if not source:
        return _invalid(_err("MISSING_ARG", "reset 需要额度源 id", "executors status"))
    setup = _Setup(config_path, ledger, now).load(need_config=True)
    if setup.error:
        return setup.error
    subs = setup.config["subscriptions"]
    if source not in subs:
        return _invalid(_err("UNKNOWN_SUBSCRIPTION", f"额度源 {source!r} 不在 {setup.cfg_path} 里；现有：{sorted(subs)}",
                             "executors status"))
    await setup.read_ledger()
    if setup.error:
        return setup.error
    live = len(setup.state.get(source).exhausted)
    entry = {"schema": LEDGER_SCHEMA, "kind": "reset", "at": _at(setup.now), "subscription": source, "by": by}
    try:
        await ledger_io.append(setup.ledger, entry)
    except LedgerError as e:
        return _invalid(_err("LEDGER_ERROR", str(e), "executors status"))
    line = f"已清 {source} 的冷却（原有 {live} 条未清的额度用完记录）；窗口累计和登录失败不受影响"
    return Outcome("success", data={"subscription": source, "at": entry["at"], "by": by, "cleared": live,
                                    "ledger": str(setup.ledger), "lines": [line]})


# ---------------------------------------------------------------- 分发

async def command(action: str | None, *, source: str | None = None, pool: str | None = None, read_only: bool = False,
                  allow_reset: bool = True, **kw) -> Outcome:
    """CLI 与 MCP 的共同入口。allow_reset=False（MCP）时拒绝 reset：清冷却是人的决定，不让模型去清。"""
    if action not in ACTIONS:
        return _invalid(_err("BAD_ARGS", f"executors 的动作只有 {' / '.join(ACTIONS)}，收到 {action!r}", "executors status"))
    extra = {"status": (source, pool, read_only), "check": (source, pool, read_only),
             "pick": (source,), "reset": (pool, read_only)}[action]
    if any(extra):
        return _invalid(_err("BAD_ARGS", f"executors {action} 不收这些参数（pick 收 --pool 与 --read-only，reset 收额度源 id）",
                             "executors status"))
    if action == "status":
        return await status(**kw)
    if action == "check":
        return await check(**kw)
    if action == "pick":
        return await pick(pool, read_only=read_only, **kw)
    if not allow_reset:
        return _invalid(_err("HUMAN_ONLY", "reset 是人的决定（清掉冷却会让调度重新用已报额度用完的执行者），模型不能代清；"
                             "请让人在终端执行 pulseloop executors reset <额度源>", "executors status"))
    return await reset(source, **kw)
