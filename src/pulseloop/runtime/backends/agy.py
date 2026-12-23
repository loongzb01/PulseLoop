"""Google Antigravity CLI 适配（agy 1.5.24 --output-format stream-json）；剥掉宿主 ANTIGRAVITY_* 防子进程连到外层会话。

协议以 2026-12-04 三次真跑为准（docs/decisions/2026-12-04-agy-backend.md）：stdout 每行一个 {"event": 名, ...}，
init 带 conversation_id 与 init.model，step_update 带逐步 usage，终态 result 带 status/response/usage/denied_actions。
"""
import inspect
import json
import re
from datetime import datetime, timedelta, timezone

from pulseloop.kernel.events import digest
from .base import ARGV_TASK_LIMIT, BackendResult, add_usage, find_binary, text_of, usage_warning
from ..supervisor import run_process
from ..support import check_process, RuntimeFailure

# usage 字段（真跑）：input_tokens 不含缓存读，output_tokens 已含 thinking_tokens，自报 total_tokens = input+output（不含缓存）；
# 按 claude 同口径重算 total = input+output+cache_read+cache_write。thinking_tokens 只是计数，流里没有思考文本。
USAGE_KEYS = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
              "cache_read_tokens": "cache_read_tokens", "cache_write_tokens": "cache_write_tokens"}
# 型号名末尾就是档位（agy models：gemini-4-neon-low/medium/high/xhigh）。--effort 选同一型号的档位变体：与型号后缀
# 同档照常（真跑 gemini-4-neon-low + --effort low），不同档 agy 启动即拒（"--model X conflicts with --effort=Y"）。
# 四档里只有 low/medium/high 有对应变体，agy models 列出的型号都没有 max。
EFFORTS = ("low", "medium", "high")
TIERS = ("low", "medium", "high", "xhigh")
# 只读（judge）：不给 --dangerously-skip-permissions，无头模式把要授权的工具一律自动拒绝（真跑：write_file 被拒并进
# result.denied_actions）；--sandbox 给终端命令加限制。--mode plan 在关了斜杠命令时不生效（真跑 stderr 警告），不用。
READ_ONLY = ["--sandbox"]
# 写（agent）：自动批准全部工具（真跑 permission_mode=always-proceed，写文件、跑命令都不卡交互）。
WRITE = ["--mode", "accept-edits", "--dangerously-skip-permissions"]
# 只认 --disable-slash-commands 一种隔离：agy 照常加载用户自己的 settings、MCP 与插件（没有已核验的关闭开关）。
BASE_ARGS = ["--output-format", "stream-json", "--disable-slash-commands"]
HOST_PREFIX = "ANTIGRAVITY_"   # 外层 Antigravity 桌面端/会话的连接变量（LS 地址、CSRF、会话与项目 id）
ERROR_LINE = "AGY_ERROR"       # 失败时 agy 另打的一行（更新日志：退出码 3 并打印 AGY_ERROR 行）
QUOTA_TEXT = re.compile(r"RESOURCE_EXHAUSTED|exhausted your quota|quota (?:exceeded|exhausted)|rate[ -]limit(?:ed| exceeded)"
                        r"|credits balance is too low|out of credits|prepaid (?:balance|wallet)", re.I)
QUOTA_429 = re.compile(r"(?<!\d)429(?!\d)")
QUOTA_429_WORDS = re.compile(r"quota|rate limit|too many requests|exhausted", re.I)
AUTH_TEXT = re.compile(r"authentication required|not authenticated|UNAUTHENTICATED|failed to load CLI credentials"
                       r"|sign-in (?:was )?(?:canceled|denied|required)|to log in", re.I)
# google.rpc.RetryInfo 的 retryDelay（"34s"），或文字里的"retry in N 单位"；只采用可表示的非负整数（D-03 同口径）。
RETRY_DELAY = re.compile(r'retryDelay"?\s*[:=]\s*"?([+−-]?\d+(?:\.\d*)?)s\b', re.I)
RETRY_TEXT = re.compile(r"(?:retry|try again)\D{0,20}?(?<![.+−-])([+−-]?\s*(?:\d+(?:\.\d*)?|\.\d+))"
                        r"\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|h)\b", re.I)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}


def _tier(model):
    """型号名末尾的档位；没有档位后缀（agy 自己的默认、基础型号名或别的型号）返回 None。"""
    if not isinstance(model, str) or "-" not in model:
        return None
    tier = model.rsplit("-", 1)[1]
    return tier if tier in TIERS else None


def _task_args(task):
    """返回 (argv 尾部, stdin 文本)：短任务 -p=<任务>（连写，- 开头的任务也不会被当成选项）；
    超过 ARGV_TASK_LIMIT 的走 --input-format stream-json，stdin 送一行 user 消息（不能再给 -p）。"""
    if len(task.encode("utf-8")) > ARGV_TASK_LIMIT:
        message = {"event": "user", "message": {"role": "user", "content": task}}
        return ["--input-format", "stream-json"], json.dumps(message) + "\n"
    return [f"-p={task}"], None


def _retry_seconds(text):
    found = RETRY_DELAY.search(text)
    unit = "s"
    if found is None:
        found = RETRY_TEXT.search(text)
        if found is None:
            return None
        unit = found.group(2)
    try:
        seconds = int(re.sub(r"\s", "", found.group(1)).replace("−", "-")) * UNIT_SECONDS[unit[0].lower()]
        if seconds < 0:
            return None
        datetime.now(timezone.utc) + timedelta(seconds=seconds)   # 与 HTTP 一样只保留可表示的等待时间
    except (OverflowError, ValueError, OSError):
        return None
    return seconds


def _classify(text, model, detail):
    """额度/限流 → quota_exhausted（能取到才带 retry_after_seconds）；未登录 → provider_error；认不出返回 None。"""
    if QUOTA_TEXT.search(text) or (QUOTA_429.search(text) and QUOTA_429_WORDS.search(text)):
        seconds = _retry_seconds(text)
        extra = {} if seconds is None else {"retry_after_seconds": seconds}
        return RuntimeFailure("quota_exhausted", f"agy 的 {model or '默认模型'} 额度用完或被限流：{detail}", **extra)
    if AUTH_TEXT.search(text):
        return RuntimeFailure("provider_error", f"agy 未登录或登录失效：{detail}；在终端运行 agy 按提示登录"
                              "（凭据由 agy 自己保管，PulseLoop 不读）")
    return None


class AgyBackend:
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型取 init.model 记入 call.model。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": False}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位：带档位后缀的型号只能写同档（xhigh 不在四档里，什么都不能写）；没有后缀交给 agy 选变体。"""
        tier = _tier(model)
        if tier is None:
            return EFFORTS
        return (tier,) if tier in EFFORTS else ()

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None, *, no_tools=False):
        if no_tools:
            raise RuntimeFailure("backend_error", "agy 不支持无工具模式")
        if effort:
            supported = self.efforts(model)
            if effort not in supported:
                tier = _tier(model)
                if tier is None or effort not in EFFORTS:
                    reason = f"agy 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}（型号名带档位时只能写同档）"
                elif not supported:
                    reason = f"agy 的型号 {model} 已带档位 {tier}（不在四档里），不能另写 effort={effort}；去掉 effort"
                else:
                    reason = (f"agy 的型号 {model} 已带档位 {tier}，effort={effort} 与之冲突（agy 会拒绝启动）；"
                              f"去掉 effort，或改用 {model.rsplit('-', 1)[0]}-{effort}")
                raise RuntimeFailure("backend_error", reason)
        binary = find_binary("PULSELOOP_AGY", "agy", "找不到 agy；安装 Antigravity CLI 或设置 PULSELOOP_AGY")
        # 在 Antigravity 桌面端里调起时宿主带着外层会话的连接变量，子进程会连回那个会话。
        env = {name: value for name, value in (env or {}).items() if not name.startswith(HOST_PREFIX)}
        argv = [binary, *BASE_ARGS, *(READ_ONLY if read_only else WRITE)]
        if not network and not read_only:
            argv.append("--sandbox")   # 只限制终端命令；与自动批准同用时离开沙箱的请求也会被批准，不是系统级断网
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if session_id:
            argv += ["--conversation", session_id]   # 续在原会话上（真跑：conversation_id 不变，不分叉）
        if system:  # agy 没有 system 开关
            task = f"系统要求：\n{system}\n\n任务：\n{task}"
        tail, stdin_text = _task_args(task)
        argv += tail
        usage, steps = {}, {}
        returned_session = session_id
        reported = None   # 已发过的会话
        final = None
        actual_model = ""
        noise, error_lines = [], []

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        async def found_session(value):
            nonlocal returned_session, reported
            if isinstance(value, str) and value:
                returned_session = value
                if value != reported:
                    reported = value
                    await emit({"type": "session", "session_id": value})

        async def count_usage(result):
            # 新会话：result.usage 就是本次（含子 agent）；续接：result.usage 是整会话累计（真跑 num_turns=2 时
            # 是两次之和），本次用量取本进程流里各步 usage 之和，同一步多次上报以最后一次为准。
            raws = [result["usage"]] if not session_id and "usage" in result else list(steps.values())
            usage.clear()
            dropped = []
            for raw in raws:
                dropped += add_usage(usage, raw, USAGE_KEYS)
            if dropped:
                await emit(usage_warning("agy", list(dict.fromkeys(dropped))))
            if any(key in usage for key in USAGE_KEYS.values()):
                usage["total_tokens"] = sum(usage.get(key, 0) for key in USAGE_KEYS.values())
            if session_id and not steps and "usage" in result:
                await emit({"type": "warning", "message": "agy 续接会话的 result.usage 是整会话累计，本次流里没有逐步用量，用量缺省"})
            if usage:
                await emit({"type": "usage", "usage": dict(usage)})

        async def line(stream, text):
            nonlocal final, actual_model
            if stream != "stdout" or not text.strip():
                return
            try:
                event = json.loads(text)
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    raise ValueError("缺 event")
            except (ValueError, TypeError):
                (error_lines if text.lstrip().startswith(ERROR_LINE) else noise).append(text)
                return
            kind = event["event"]
            body = event.get(kind) if isinstance(event.get(kind), dict) else {}
            await emit({k: v for k, v in event.items() if k != "usage"})   # 原样进 backend.jsonl
            if kind == "init":
                await found_session(event.get("conversation_id") or body.get("conversation_id"))
                if isinstance(body.get("model"), str) and body["model"]:
                    actual_model = body["model"]
                    await emit({"type": "model", "model": actual_model})
            elif kind == "step_update" and "usage" in body:
                steps[(text_of(body.get("conversation_id")), text_of(body.get("step_index")))] = body["usage"]
            elif kind == "result":
                final = body
                await found_session(body.get("conversation_id") or event.get("conversation_id"))
                await count_usage(body)

        proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line,
                                 stdin_text=stdin_text)
        try:
            if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code < 0:
                check_process(proc, "backend_error")
            failed = None
            if final is not None and (final.get("status") != "SUCCESS" or final.get("finished_reason")):
                # status 非 SUCCESS，或 finished_reason 非空（print_timeout/interrupted/error：回答被截断）都不是正常结束
                status = text_of(final.get("status"))
                failed = "；".join(part for part in (text_of(final.get("error")), text_of(final.get("finished_reason")),
                                                     "" if status == "SUCCESS" else status) if part) or "result 报告失败"
            stderr = (proc.stderr or "").strip()
            pieces = [part for part in (failed, *error_lines, stderr[-300:]) if part]
            detail = "；".join(pieces)[:300]
            text = "\n".join([failed or "", *error_lines, stderr])
            if proc.exit_code or failed is not None:
                what = f"退出码 {proc.exit_code}" if proc.exit_code else "result 报告失败"
                raise _classify(text, model, detail) or RuntimeFailure(
                    "backend_error", f"agy 执行失败（{what}）：{detail or '没有错误说明'}")
            if final is None or not isinstance(returned_session, str) or not returned_session:
                extra = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"agy 缺 result 或 conversation_id{extra}")
            summary = text_of(final.get("response"))
            denied = final.get("denied_actions")
            names = [text_of(item.get("action")) if isinstance(item, dict) else text_of(item)
                     for item in denied] if isinstance(denied, list) else []
            if not summary.strip():
                # 真跑：只读时写文件被自动拒绝后 status 仍是 SUCCESS、response 为空、退出码 0，不能当成功。
                refused = f"（被拒绝的操作：{'、'.join(names)}）" if names else ""
                raise _classify(text, model, detail) or RuntimeFailure(
                    "invalid_output", f"agy 没有给出回答{refused}{'：' + detail if detail else ''}")
            if names:
                await emit({"type": "warning", "message": f"agy 自动拒绝了 {len(names)} 个操作：{'、'.join(names)}"})
            if noise:
                await emit({"type": "warning", "message": f"agy 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(returned_session, summary, {**usage, "seconds": proc.seconds}, proc.exit_code,
                                 stdout=proc.stdout, stderr=proc.stderr, model=actual_model)
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            exc.stdout, exc.stderr = proc.stdout, proc.stderr
            raise
