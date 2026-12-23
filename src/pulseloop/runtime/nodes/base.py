"""节点公共入口：只返回结果与 progress payload，不写事件、不调度。"""
from __future__ import annotations

import asyncio
import json
import inspect
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from time import monotonic

from pulseloop.kernel import types
from pulseloop.kernel.events import digest
from .. import workspace
from ..supervisor import baseline_env, process_dir
from ..support import (RuntimeFailure, drop_secret_numbers, redact, redact_output, schema_errors,
                       usage as sanitize_usage, validate, validated_outputs, write_artifacts)


# 种类默认总时限（秒）。真代码任务要跑一两个小时：agent 4 小时、judge/check/program 1 小时；其余（model/gate/notify）120 秒。
# 不提供"无限"：卡死由 idle 管，整轮总时长由 stop.budget 管。设计稿 step.timeout 编译成 timeout_seconds 覆盖这里。
# services/explain.py 的 DEFAULT_TIMEOUT/OTHER_TIMEOUT/DEFAULT_IDLE 与 default_idle 是同一套规则（explain 不加载 runtime），测试钉住两边一致。
DEFAULT_TIMEOUT = {"agent": 4 * 3600, "judge": 3600, "check": 3600, "program": 3600}
OTHER_TIMEOUT = 120
# 多久没有非空白输出算卡死，只默认给"看输出"的模型 CLI 子进程：agent 与带 backend 的 CLI judge 默认 15 分钟（不超过总时限）。
# check、program（含 node_file 程序，见 program.py）、API 型 judge 默认等于总时限：安静跑 20 分钟的单测、长时间不出字的
# cargo 编译都是正常的，按卡死杀掉再重试是倒退；设计稿写了 idle 才收紧。
DEFAULT_IDLE = 15 * 60


def watches_output(kind, params):
    """模型 CLI 子进程：一直在流式出字，长时间没输出才像卡死。"""
    return kind == "agent" or (kind == "judge" and "backend" in params)


@dataclass
class NodeContext:
    loop: dict
    node_id: str
    node_def: dict
    attempt: int
    params: dict
    inputs: dict
    vars: dict
    input_digest: str
    workspace: str | Path
    run_dir: str | Path
    node_dir: str | Path
    env: dict = field(default_factory=lambda: dict(os.environ))
    env_allow: list[str] | None = None
    retry_note: str | None = None
    retry_mode: str | None = None       # "continue"：接着改（不撤回工作区）；None 是 redo
    retry_session: str | None = None    # 接着改续接的会话；有它时 retry_note 就是发给该会话的全部消息
    agent_summaries: dict = field(default_factory=dict)
    resolved_argv: list[str] | None = None
    base_tree: str | None = None
    program_error: str | None = None  # 宿主加载 node_file 失败的快照；本次尝试不得重新加载后执行
    prior_attribution: dict | None = None  # check 上一次尝试的失败归因（用于识别跨模块重复受阻）
    cloud_relay: bool | None = None        # 纯云端接力开关（True=本机不拉回，False=本地物化桥接，None=按环境/默认）
    cloud_branch: str | None = None        # 纯云端接力使用的持久化远端工作分支名
    prior_remote_ref: dict | None = None   # 重试（continue）或下游只读审计接力的远端提交引用
    _program_resolution: tuple | None = field(default=None, init=False, repr=False)

    @property
    def timeout(self):
        params = self.params.get("args", {}) if self.node_def["kind"] == "check" and self.params.get("provider") == "script" else self.params
        default = None if "node_file" in params else DEFAULT_TIMEOUT.get(self.node_def["kind"], OTHER_TIMEOUT)
        return self.node_def.get("timeout_seconds", default)

    @property
    def idle_timeout(self):
        timeout = self.timeout
        default = timeout
        if watches_output(self.node_def["kind"], self.params):
            default = DEFAULT_IDLE if timeout is None else min(DEFAULT_IDLE, timeout)
        return self.node_def.get("idle_timeout_seconds", default)

    @property
    def environment(self):
        names = self.params.get("env", []) if self.env_allow is None else self.env_allow
        return {**baseline_env(self.env), **{name: self.env[name] for name in names if name in self.env}}

    def stdin(self, params=None):
        return {"params": self.params.get("args", {}) if params is None else params,
                "inputs": self.inputs, "vars": self.vars,
                "workspace": str(self.workspace), "run_dir": str(self.run_dir)}


class Attempt:
    def __init__(self, ctx, result, progress, on_progress=None):
        self.ctx, self.result, self.progress = ctx, result, progress
        self.artifacts = {}
        self.pieces = {}   # 逐行/逐事件收集用列表，写产物时才拼接（BK3：不再每行重拼整份）
        self.secrets = ctx.environment
        self.lines = self.bytes = self.flushed_lines = 0
        self.flush_timer = None
        self.session_id = None
        self.on_progress = on_progress
        self.usage_normalized = False   # "usage 不合规，已规范化"每次尝试只说一次，之后静默规范化

    def emit(self, payload):
        # progress 是有类型的遥测（行数、字节、用量），不来自节点输出：数字不按秘密换，免得破坏事件契约
        payload = redact(payload, self.secrets, numbers=False)
        self.progress.append(payload)
        if self.on_progress is not None:
            self.on_progress(payload)

    def record(self, name, text):
        self.pieces.pop(name, None)
        self.artifacts[name] = redact(text, self.secrets)

    def reasoning(self, text):
        """后端正常输出里已有的思考字段：原样落 reasoning.txt（照常脱敏），事件只记 digest 与字节数。"""
        if not isinstance(text, str) or not text:
            return
        self.record("reasoning.txt", text)
        kept = self.artifacts["reasoning.txt"].encode("utf-8", errors="backslashreplace").decode("utf-8")
        self.artifacts["reasoning.txt"] = kept
        self.flush()
        self.emit({"note": f"思考内容落产物 reasoning.txt：{digest(kept)}，{len(kept.encode('utf-8'))} 字节"})

    def collected(self):
        """逐行收集的流与 record 的产物合并；record 过的名字以 record 为准。"""
        joined = {name: "".join(parts) for name, parts in self.pieces.items()}
        return {**joined, **self.artifacts}

    def count(self, text):
        self.lines += 1
        self.bytes += len(text.encode("utf-8")) + 1
        if self.lines - self.flushed_lines >= 100:
            self.flush()
        elif self.flush_timer is None:
            self.flush_timer = asyncio.get_running_loop().call_later(1, self.flush)

    def cancel_flush(self):
        if self.flush_timer is not None:
            self.flush_timer.cancel()
            self.flush_timer = None

    def flush(self):
        self.cancel_flush()
        if self.lines != self.flushed_lines:
            self.flushed_lines = self.lines
            self.emit({"lines": self.lines, "bytes": self.bytes})

    def line(self, stream, line):
        if stream not in self.artifacts:
            self.pieces.setdefault(stream, []).extend((line, "\n"))
        self.count(line)

    def event(self, event):
        text = json.dumps(event, ensure_ascii=False)
        self.pieces.setdefault("backend.jsonl", []).append(json.dumps(redact(event, self.secrets), ensure_ascii=False) + "\n")
        self.count(text)
        if event.get("type") == "model" and isinstance(event.get("model"), str) and event["model"] \
                and "call" in self.result:
            # 后端报的实际模型，失败也留下；空串不覆盖已观测到的值（C-06，与 keep_reported_model 同口径）
            self.result["call"]["model"] = event["model"]
        if event.get("type") == "session":
            session = event.get("session_id", event.get("sessionId", event.get("id")))
            if session and session != self.session_id:
                self.session_id = session
                self.flush()
                self.emit({"session_id": session})
        if event.get("type") == "warning":
            self.flush()
            self.emit({"note": str(event.get("message", "backend 警告"))})
        if "usage" in event:
            usage = self.public_usage(sanitize_usage(event["usage"]))
            if usage is None:
                self.flush()
                self.emit({"note": f"backend 上报的 usage 不是对象，已忽略：{safe_digest(event['usage'])}"})
            else:
                if usage != event["usage"] and not self.usage_normalized:  # 取整/丢弃过：遥测不合规只提醒，不否决已完成的工作
                    self.usage_normalized = True
                    self.flush()
                    self.emit({"note": f"backend 上报的 usage 不合规，已规范化（本次尝试之后同类不再提示）；原值 {safe_digest(event['usage'])}"})
                if usage and usage != self.result.get("usage"):
                    self.result["usage"] = usage
                    self.flush()
                    self.emit({"usage": usage})

    def public_usage(self, usage):
        """用量会进事件日志：数字写法里含放行秘密的项丢掉并提示（只记键名），其余原样。"""
        kept, dropped = drop_secret_numbers(usage, self.secrets)
        if dropped:
            self.flush()
            self.emit({"note": f"backend 上报的用量 {'、'.join(dropped)} 与放行的秘密相同，已丢弃"})
        return kept

    def usage(self, value):
        """backend 最终上报的用量：与流内 usage 同一套宽松解析，seconds 保留。"""
        value = value or {}
        cleaned = self.public_usage(sanitize_usage({k: v for k, v in value.items() if k != "seconds"}) or {})
        seconds = value.get("seconds")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
            cleaned["seconds"] = seconds
        self.result["usage"] = cleaned


def safe_digest(value):
    """NaN/Infinity 等 JSON 不认的值也能摘要，不让遥测把节点打崩（BK2）。"""
    try:
        return digest(value)
    except (TypeError, ValueError):
        return digest(repr(value))


def describe(exc):
    """非 RuntimeFailure 异常的人话：类型加前 200 字（宿主再脱敏）。"""
    return f"{type(exc).__name__}: {str(exc)[:200]}"


QUOTA_DETAILS = ("reset_at", "retry_after_seconds")


def _keep_valid_quota_details(result: dict) -> None:
    """后端给的恢复时间格式不合格时，只丢不合格的附加字段并在 message 里说明，
    不让"额度用完"被 schema 校验改写成 invalid_output（那会被当基础设施故障原地重跑）。"""
    error, dropped = result["error"], []
    for key in QUOTA_DETAILS:
        if key in error:
            # 只看指向这个字段本身的校验错误；result 其他地方的问题（如 usage 为负）不是它的错，交给后面的通用校验
            bad = [e for e in types.validate("result", result)
                   if list(e.absolute_path)[:2] == ["error", key]]
            if bad:
                dropped.append(key)
    if dropped:
        kept = {k: v for k, v in error.items() if k not in dropped}
        kept["message"] += f"（后端给的 {'、'.join(dropped)} 格式不合规，已丢弃）"
        result["error"] = kept


async def call_backend(backend, *args, **kwargs):
    """read_only/network 只交给声明了这些关键字的 backend（Protocol 只要求基本参数）。
    effort 写了才传；backend 没声明 effort 就报 backend_error。无工具能力必须明示，不能降级。"""
    accepted = inspect.signature(backend.run).parameters
    if kwargs.get("no_tools"):
        meta = getattr(backend, "META", {})
        if not isinstance(meta, dict) or meta.get("no_tools_capable") is not True or "no_tools" not in accepted:
            raise RuntimeFailure("provider_error", f"{type(backend).__name__} 不支持无工具模式")
    effort = kwargs.pop("effort", None)
    if effort is not None:
        if "effort" not in accepted:
            raise RuntimeFailure("backend_error", f"{type(backend).__name__} 不支持 effort")
        kwargs["effort"] = effort
    optional = {
        k: kwargs.pop(k)
        for k in ("read_only", "network", "cloud_relay", "cloud_branch", "remote_ref")
        if k in kwargs
    }
    kwargs.update({k: v for k, v in optional.items() if k in accepted})
    return await backend.run(*args, **kwargs)


def keep_reported_model(attempt, result):
    """call.model 口径（P2）：后端报了实际模型（BackendResult.model 或流里的 model 事件）就用后端报的；
    没报（空串或没有这个属性）保留已有值——流里报过的，否则是参数里的 model；两者都没有才是 ""。"""
    reported = getattr(result, "model", "")
    if isinstance(reported, str) and reported:
        attempt.result["call"]["model"] = reported


def call_info(ctx, prompt=None):
    p = ctx.params
    backend = ctx.node_def["kind"] == "agent" or "backend" in p
    provider = p.get("backend" if backend else "provider", "dsh" if backend else "deepseek")
    result = {"provider": provider, "model": p.get("model", ""),
              "temperature": None if backend else p.get("temperature", 1),
              "prompt_digest": digest(prompt if prompt is not None else p.get("task", p.get("prompt", "")))}
    if "system" in p:
        result["system_digest"] = digest(p["system"])
    return result


def _public_call(call, secrets):
    public = redact(call, secrets)
    if public == call:
        return public
    # 契约字段名是宿主常量。脱敏可能改变同名的键或带类型的值，保留契约形状。
    for field in types.validator("result").schema["properties"]["call"]["properties"]:
        if field in call and field not in public:
            public[field] = public.pop(redact(field, secrets))
    if isinstance(call["temperature"], (int, float)) and isinstance(public["temperature"], str):
        public["temperature"] = None
    for field in ("prompt_digest", "system_digest"):
        if field in public and public[field] != call[field]:
            public[field] = digest(public[field])
    trace = public.get("web_search")
    if isinstance(trace, dict):
        for field in ("max_calls", "requests"):
            key = redact(field, secrets)
            if key in trace:
                count = trace.pop(key)
                if type(count) is int:
                    trace[field] = count
        if not isinstance(trace.get("calls"), int):
            del public["web_search"]
    return public


def node(kind):
    def decorate(execute):
        @wraps(execute)
        async def run(ctx, on_progress=None):
            # 每条 payload 产生即调度交付；串行 await 保持异步宿主的落日志顺序。
            # 回调失败会取消节点并触发进程回收，不能成为无人读取的后台异常。
            async with asyncio.TaskGroup() as deliveries:
                previous = None
                closing = False
                def report(payload):
                    nonlocal previous
                    if closing:
                        return
                    prior = previous
                    async def deliver():
                        nonlocal closing
                        try:
                            if prior is not None:
                                await prior
                            value = on_progress(payload)
                            if inspect.isawaitable(value):
                                await value
                        except BaseException:
                            closing = True
                            raise
                    previous = deliveries.create_task(deliver())
                try:
                    return await run_attempt(ctx, report if on_progress is not None else None)
                except BaseException:
                    closing = True
                    raise

        async def run_attempt(ctx, report):
            started = monotonic()
            now = lambda: datetime.now(timezone.utc).isoformat()
            result = {"schema": "pulseloop.result/2", "node": ctx.node_id, "kind": kind,
                      "attempt": ctx.attempt, "started_at": now(), "input_digest": ctx.input_digest,
                      "artifacts": []}
            if kind in ("agent", "model", "judge"):
                result["call"] = call_info(ctx)
            progress = []
            attempt = Attempt(ctx, result, progress, report)
            names = ctx.params.get("env", []) if ctx.env_allow is None else ctx.env_allow
            missing = [n for n in dict.fromkeys(names) if n not in ctx.env]
            if missing:  # 只记变量名不记值：让"忘配 key"和"模型/后端失败"能分开
                attempt.emit({"note": f"声明的环境变量未配置：{'、'.join(missing)}"})
            before = None
            replaced = []   # 输出里被换成摘要的数字（JSON 路径）
            artifacts_written = False
            try:
                try:
                    if kind in ("agent", "program", "check", "judge"):
                        before = await workspace.tree_hash(ctx.workspace)
                    # 进程节点自行监管执行期限，回收宽限不算执行超时。
                    outer_timeout = ctx.timeout if kind in ("model", "gate", "notify") or (kind == "judge" and "backend" not in ctx.params) else None
                    token = process_dir.set(ctx.node_dir)
                    checked = validated_outputs.set([])
                    try:
                        async with asyncio.timeout(outer_timeout):
                            output = await execute(ctx, attempt)
                    finally:
                        process_dir.reset(token)
                        schemas = validated_outputs.get()
                        validated_outputs.reset(checked)
                    cleaned, replaced = redact_output(output, attempt.secrets)
                    if replaced:
                        # 放行的秘密作为数字进了输出：换成摘要字符串（类型变了），明说在哪；声明的 output_schema 不再满足就判失败，
                        # 不悄悄改业务语义，也不把原值写进结果或错误信息
                        where = "、".join(replaced)
                        attempt.emit({"note": f"输出里 {where} 的数字与放行的秘密相同，已换成摘要字符串（类型由数字变为字符串）"})
                        declared = next((schema for value, schema in reversed(schemas)
                                         if value is output and schema is not None), None)
                        if declared is not None and schema_errors(cleaned, declared):
                            raise RuntimeFailure("invalid_output", f"输出里 {where} 的数字与放行的秘密相同，换成摘要后不再满足"
                                                 "声明的 output_schema；结果里不写原值，节点判失败")
                    result.update(status="ok", output=cleaned)
                    result["output_digest"] = digest(result["output"])
                except Exception as exc:
                    capture = exc
                    if (kind == "model" and "backend" in ctx.params and isinstance(exc, TimeoutError)
                            and isinstance(exc.__cause__, asyncio.CancelledError)):
                        # 外层时限把取消改写成 TimeoutError，CLI 原始流仍挂在取消异常上。
                        capture = exc.__cause__
                    for stream in ("stdout", "stderr"):  # 任何失败都把原始输出落产物，日志里仍只有 digest
                        text = getattr(capture, stream, None)
                        if isinstance(text, str):
                            attempt.record(stream, text)
                    attempt.reasoning(getattr(capture, "reasoning", None))
                    if isinstance(exc, RuntimeFailure):
                        error = exc.error
                    elif isinstance(exc, TimeoutError):
                        error = {"kind": "timeout", "message": "节点超过执行时限"}
                    elif isinstance(exc, (ValueError, KeyError, TypeError, AttributeError)):
                        error = {"kind": "invalid_output", "message": f"无效输入或输出 {describe(exc)}"}
                    elif isinstance(exc, (OSError, NotImplementedError)):
                        error = {"kind": "provider_error", "message": f"执行不可用 {describe(exc)}"}
                    else:
                        error = {"kind": "provider_error", "message": f"插件异常 {describe(exc)}"}
                    result.update(status="failed", error=error)
                attempt.flush()
                if before is not None:
                    try:
                        after = await workspace.tree_hash(ctx.workspace)
                        links = await workspace.gitlinks(ctx.workspace, after)
                        if links:
                            old_links = await workspace.gitlinks(ctx.workspace, before)
                            added = [name for name in links if name not in old_links]
                            if added:
                                await workspace.discard_gitlinks(ctx.workspace, before, added)
                                after = await workspace.tree_hash(ctx.workspace)
                            result.update(status="failed", error={"kind": "invalid_output",
                                "message": "本版不支持嵌套仓库（160000 gitlink），请输出普通文件"})
                        changed = await workspace._changed_files_from_snapshot(ctx.workspace, before, after)
                        result["workspace"] = {"tree_before": before, "tree_after": after, "changed_files": changed}
                        if kind == "agent" and result["status"] == "ok":
                            result["output"]["changed_files"] = changed
                    except RuntimeFailure as exc:
                        result.update(status="failed", error=exc.error)
                if result["status"] == "failed":
                    result.pop("output", None)
                    result.pop("output_digest", None)
                else:
                    result["output_digest"] = digest(result["output"])
                result["usage"] = {**result.get("usage", {}), "seconds": monotonic() - started}
                result["finished_at"] = now()
                if "call" in result:
                    result["call"] = _public_call(result["call"], attempt.secrets)
                result["error"] = redact(result["error"], attempt.secrets) if "error" in result else None
                if result["error"] is None:
                    del result["error"]
                if (result.get("error") or {}).get("kind") == "quota_exhausted":
                    _keep_valid_quota_details(result)
                try:
                    validate("result", result)
                except RuntimeFailure as exc:
                    if replaced and result["status"] == "ok":
                        exc = RuntimeFailure("invalid_output", f"输出里 {'、'.join(replaced)} 的数字与放行的秘密相同，换成摘要后"
                                             f"不再符合 {kind} 节点的输出契约；结果里不写原值，节点判失败")
                    result.pop("output", None)
                    result.pop("output_digest", None)
                    result.update(status="failed", error=exc.error)
                    # 不合规插件用量不能进入事件；保留耗时。
                    result["usage"] = {"seconds": monotonic() - started}
                    validate("result", result)
                artifacts = attempt.collected()
                if artifacts:
                    try:
                        await write_artifacts(ctx.node_dir, {name: redact(text, attempt.secrets)
                                                            for name, text in artifacts.items()})
                        artifacts_written = True
                        result["artifacts"] = list(artifacts)
                    except (RuntimeFailure, OSError) as exc:
                        result.pop("output", None)
                        result.pop("output_digest", None)
                        result.update(status="failed", error=exc.error if isinstance(exc, RuntimeFailure) else {"kind": "provider_error", "message": "产物写入失败"})
                return result, progress
            except asyncio.CancelledError as exc:
                # 被取消（Ctrl-C、回调异常或 tree_hash/收尾阶段取消）：仅撤销定时器、禁止再调度新的回调/交付
                # （避免 TaskGroup is shutting down 双异常），并统一落盘已收集的内存产物再传播 CancelledError（R5）。
                attempt.cancel_flush()
                for stream in ("stdout", "stderr"):
                    text = getattr(exc, stream, None)
                    if isinstance(text, str):
                        attempt.record(stream, text)
                thought = getattr(exc, "reasoning", None)
                if isinstance(thought, str) and thought:
                    attempt.record("reasoning.txt", thought)
                if not artifacts_written:
                    collected = attempt.collected()
                    if collected:
                        try:
                            await write_artifacts(ctx.node_dir, {name: redact(text, attempt.secrets)
                                                                for name, text in collected.items()})
                        except (RuntimeFailure, OSError):
                            pass
                raise
            finally:
                attempt.cancel_flush()
        return run
    return decorate


async def run(ctx, on_progress=None):
    from importlib import import_module
    kind = ctx.node_def["kind"]
    if kind not in {"agent", "model", "program", "check", "judge", "gate", "notify"}:
        raise ValueError("未知节点种类")
    return await import_module(f"{__package__}.{kind}").run(ctx, on_progress=on_progress)
