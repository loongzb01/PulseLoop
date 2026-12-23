"""opencode CLI 适配（opencode run --standalone --format json）；opencode 2.0.16 核验。

与创建层隔离：HOME 指向 PulseLoop 专用目录（用户的 opencode 配置、auth.json、插件、MCP、~/.claude 与 ~/.agents
下的 skills 都在真实 HOME 下，换掉 HOME 一并不读），工作区的 opencode.json/.opencode 由
OPENCODE_DISABLE_PROJECT_CONFIG 关掉；凭据只走节点 env 放行的变量（deepseek 认 DEEPSEEK_API_KEY）。
--standalone 起私有子服务器：不走后台常驻服务（那份服务带的是它自己启动时的环境与配置）。
任务一律走 stdin：位置参数含空格时 opencode 会给它加引号并转义内部引号，正文不再原样。
run 的 JSON 流里 step_finish 会在会话转空闲后被丢掉（真跑只出 step_start/text），用量、实际模型、实际 agent
与会话结局收尾时用 `opencode session export` 读会话记录；assistant 消息 content 里 type=reasoning 的块是 provider
作为正常输出返回的思考内容（DeepSeek 的 reasoning_content），原样带回给节点落产物。
"""
import inspect
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone

from pulseloop.kernel.events import digest
from . import base
from .base import (AUTH_TIMEOUT, BackendResult, add_usage, auth_failure, find_binary, reject_tool_call,
                   strip_ansi, text_of, usage_warning)
from ..supervisor import run_process
from ..support import check_process, RuntimeFailure, usable_number

# tokens：input 不含缓存读写（另报 cache.read/cache.write），reasoning 另报另计价、并入 output。
USAGE_KEYS = {"input": "input_tokens", "output": "output_tokens", "reasoning": "output_tokens"}
CACHE_KEYS = {"read": "cache_read_tokens", "write": "cache_write_tokens"}
TOTAL_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
# 已知 provider 的凭据变量：缺了就在启动前点名，不让 opencode 回一句"模型不可用"。
PROVIDER_KEYS = {"deepseek": "DEEPSEEK_API_KEY"}
READ_AGENT, WRITE_AGENT = "pulseloop-read", "pulseloop-write"
NO_TOOLS_AGENT = "pulseloop-no-tools"
# 只读：先拒绝一切再放行读类工具；规则取最后一条匹配（opencode 的 findLast），整类拒绝的工具不进工具表。
READ_TOOLS = ("read", "grep", "glob")
EXPORT_TIMEOUT = 60
EFFORT_VARIANTS = ("low", "high", "max")
# 已知模型的强度变体（models.dev 的 reasoning_options；空元组 = 没有 effort 变体，toggle 型不算）。表里没有的模型不在这里拦，
# 原样交给 opencode（它不认变体会报 Variant unavailable）。真跑核对过的只有 deepseek/deepseek-flash 与
# opencode/deepseek-v4.1-flash-free；其余为 models.dev 记录，未真跑。
MODEL_VARIANTS = {
    "deepseek/deepseek-flash": EFFORT_VARIANTS,
    "opencode/deepseek-v4.1-flash-free": EFFORT_VARIANTS,
    "opencode/glm-5.3-flash-free": EFFORT_VARIANTS,
    "opencode/longcat-2.5-preview-free": (),
    "opencode/mimo-v2.6-flash-free": (),
    "opencode-go/deepseek-v4.1-flash": EFFORT_VARIANTS,
    "opencode-go/hy4-flash-free": ("high",),  # models.dev 声明 none/high，PulseLoop 只传四档中的 high
    "opencode-go/glm-5.3": EFFORT_VARIANTS,
    "opencode-go/glm-5.3-flash": EFFORT_VARIANTS,
    "opencode-go/deepseek-v4-pro": ("high", "max"),
    "opencode-go/kimi-k3": ("max",),
    "opencode-go/kimi-k2.7-code": (),
}
# Zen 免费模型不要凭据（隔离目录不登录也能跑，真跑核验）；Go 与 Zen 付费模型要在隔离目录登录一次。
LOGIN_PROVIDERS = ("opencode", "opencode-go")
# auth list 里需要登录的 provider 在表中的名字（真跑 2.0.16：每行 "<名字>  <凭据类型>  stored"）；
# deepseek 不走 auth 库，认节点 env 里的 PROVIDER_KEYS。
AUTH_LABELS = {"opencode-go": "OpenCode Go", "opencode": "OpenCode Console"}
# opencode 把 provider 的额度/限流错误分类成 provider.quota / provider.rate-limit（源码 zp()）；
# 类型不明（缺失或 unknown）时才看文字，且只认明确的额度/限流说法，其余错误一律不算。
QUOTA_TYPES = ("provider.quota", "provider.rate-limit")
# 只认 Zen/OpenAI 式的专有说法；泛泛的 "quota exceeded / rate limit exceeded" 容易撞上业务报错（如 "user quota exceeded for
# upload"），所以必须同时有 429 状态码才认；"usage limit" 太泛，不认。
QUOTA_TEXT = re.compile(r"free usage (limit )?exceeded|FreeUsageLimit|insufficient[_ ]quota", re.I)
QUOTA_TEXT_429 = re.compile(r"quota (exceeded|exhausted)|rate limit exceeded", re.I)
# 捕获整个带符号数值，避免非数字前缀吞掉减号或小数点。
RETRY_TEXT = re.compile(r"(?:retry|try again)\D{0,20}?(?<![.+−-])([+−-]?\s*(?:\d+(?:\.\d*)?|\.\d+))"
                        r"\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|h)\b", re.I)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}


def _rule(action, effect, resource="*"):
    return {"action": action, "resource": resource, "effect": effect}


def tool_event_name(event):
    kind = event["type"]
    part = event.get("part")
    part = part if isinstance(part, dict) else {}
    if kind in ("tool_use", "tool_call", "tool_result") or part.get("type") == "tool":
        return part.get("tool") or event.get("tool") or kind
    if kind == "background_wait" and isinstance(jobs := event.get("jobs"), list):
        # v2.3.2 RecoverySchema 里的这四类 job 都由工具启动。
        for job in jobs:
            if isinstance(job, dict) and job.get("kind") in ("codemode", "shell", "subagent", "image"):
                return job["kind"]
    return None


def _config(home, tmpdir, network, no_tools=False):
    """经 OPENCODE_CONFIG_CONTENT 注入 agent 和权限；末条匹配的规则生效。"""
    if no_tools:
        return json.dumps({"agents": {NO_TOOLS_AGENT: {"mode": "primary", "permissions": [_rule("*", "deny")]}}})
    write = [_rule("external_directory", "deny")]
    # opencode 自己的截断输出与 shell 目录在工作区外，放回去；其余工作区外路径一律拒绝（内置是 ask）。
    for base in dict.fromkeys([os.path.join(home, ".local/share/opencode"), os.path.join(tmpdir, "opencode"),
                               os.path.join(os.path.realpath(tmpdir), "opencode")]):
        write.append(_rule("external_directory", "allow", base + "/*"))
    # question 在无人值守下没人答；subagent 带的是子 agent 自己的权限，绕过这里的拒绝。
    write += [_rule("question", "deny"), _rule("subagent", "deny")]
    if not network:
        write += [_rule("webfetch", "deny"), _rule("websearch", "deny")]
    read = [_rule("*", "deny"), *(_rule(tool, "allow") for tool in READ_TOOLS)]
    return json.dumps({"agents": {
        READ_AGENT: {"mode": "primary", "description": "PulseLoop read-only", "permissions": read},
        WRITE_AGENT: {"mode": "primary", "description": "PulseLoop", "permissions": write}}}, ensure_ascii=False)


def _home(env):
    """opencode 的隔离 HOME：会话库落在这里，跨进程 session_from 才续得上，所以不用一次性临时目录。"""
    path = base.backend_home("opencode", env, os.environ, os.getcwd())
    os.makedirs(path, exist_ok=True)
    return path


def _login_command(home):
    return f"HOME={home} opencode auth login --standalone"


def _quota_details(error):
    """额度/限流错误里拿得到的恢复时间：显式的 retry-after 秒数 / 绝对时间字段，或文字里的"retry in N 单位"。拿不到就不填。"""
    details = {}
    try:
        seconds = next((math.ceil(error[key]) for key in ("retryAfter", "retry_after", "retryAfterSeconds", "retry_after_seconds")
                        if usable_number(error.get(key))), None)
        if seconds is None and (found := RETRY_TEXT.search(text_of(error.get("message")))):
            amount, unit = found.groups()
            seconds = int(amount.replace("−", "-")) * UNIT_SECONDS[unit[0].lower()]
        if seconds is not None and seconds >= 0:
            _ = datetime.now(timezone.utc) + timedelta(seconds=seconds)  # 与 HTTP 一样只保留可表示的等待时间
            details["retry_after_seconds"] = seconds
    except (OverflowError, ValueError, OSError):
        pass
    for key in ("resetAt", "reset_at"):
        value = error.get(key)
        try:
            if usable_number(value) and value > 0:  # 毫秒时间戳
                parsed = datetime.fromtimestamp(value / 1000, timezone.utc)
            elif isinstance(value, str) and value:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)  # 没带时区按 UTC 读
            else:
                continue
            details["reset_at"] = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            break
        except (OverflowError, ValueError, OSError):
            continue
    return details


def _is_quota(error):
    """额度/限流的唯一判定（C-03，2026-11-17）：专用类型，或类型不明（缺失或 unknown）但文字明确、或 429 加额度说法。
    末尾判定与 _failure 共用，避免"单独送入是额度、跟在文字后面却算成功"。"""
    kind, message = text_of(error.get("type")), text_of(error.get("message"))
    if kind in QUOTA_TYPES:
        return True
    return kind in ("", "unknown") and bool(QUOTA_TEXT.search(message) or
                                           (error.get("status") == 429 and QUOTA_TEXT_429.search(message)))


def _failure(errors, model, home):
    """把 error 事件（最后一个为准）分类：额度/限流 → quota_exhausted；认证 → provider_error（带登录命令）；
    opencode/opencode-go 模型找不到路由（没登录）→ provider_error；其余仍是 backend_error。"""
    error = errors[-1]
    kind, message = text_of(error.get("type")), text_of(error.get("message")) or "error"
    short = message[:300]
    provider = (model or "").partition("/")[0]
    if _is_quota(error):
        return RuntimeFailure("quota_exhausted", f"opencode 的 {model or '默认模型'} 额度用完或被限流：{short}",
                              **_quota_details(error))
    if kind == "provider.auth":
        if provider in LOGIN_PROVIDERS:
            # 真实消息写明"重新登录续不了过期的 key"：先在 Console 重新生成，再登录粘贴。
            return RuntimeFailure("provider_error", f"opencode 认证失败：{short}。在 OpenCode Console 重新生成 key，"
                                  f"再执行 {_login_command(home)}")
        key = PROVIDER_KEYS.get(provider)
        return RuntimeFailure("provider_error", f"opencode 认证失败：{short}。检查 {key or '该 provider 对应的 *_API_KEY'} 环境变量")
    if kind == "provider.no-route" and provider in LOGIN_PROVIDERS:
        return RuntimeFailure("provider_error", f"opencode 找不到模型 {model}：{short}。Go 与付费 Zen 模型要先在隔离目录登录："
                              f"{_login_command(home)}；免费模型 id 也可能已下线（opencode models 核对）")
    return RuntimeFailure("backend_error", f"opencode 报告 {len(errors)} 次 error，未完成：{short}")


def _sum(a, b):
    try:
        return a + b
    except OverflowError:
        return None


def _this_turn(record):
    """会话记录里最后一条 user 消息之后的 assistant 消息是本次调用（fork 出的会话带着上游的旧消息）。
    返回 (用量, 被丢弃的字段, 实际模型, 用到的 agent 集合, 结局, 思考内容, 用到的变体集合)。"""
    messages = [m for m in record.get("messages") or [] if isinstance(m, dict)]
    start = max((i for i, m in enumerate(messages) if m.get("type") == "user"), default=-1) + 1
    usage, dropped, model, agents, thinking, variants = {}, [], "", set(), [], set()
    for message in messages[start:]:
        if message.get("type") != "assistant":
            continue
        agents.add(text_of(message.get("agent")))
        for block in message.get("content") or [] if isinstance(message.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "reasoning" and isinstance(block.get("text"), str):
                thinking.append(block["text"])
        tokens = message.get("tokens")
        dropped += add_usage(usage, tokens, USAGE_KEYS)
        if isinstance(tokens, dict):
            dropped += add_usage(usage, tokens.get("cache"), CACHE_KEYS)
        cost = message.get("cost")
        if usable_number(cost) and usable_number(candidate := _sum(usage.get("cost", 0), cost)):
            usage["cost"], usage["currency"] = candidate, "USD"
        elif cost is not None:
            dropped.append("cost")   # 单值不可用，或累计后超出范围（C-05）：丢弃这一次，已有累计保留
        chosen = message.get("model")
        if isinstance(chosen, dict) and chosen.get("providerID") and chosen.get("id"):
            model = f"{text_of(chosen['providerID'])}/{text_of(chosen['id'])}"
            variants.add(text_of(chosen.get("variant")))
    if any(key in usage for key in TOTAL_KEYS):
        # input 不含缓存：total 与 claude 同口径，四项相加（reasoning 已并入 output）。
        usage["total_tokens"] = sum(usage.get(key, 0) for key in TOTAL_KEYS)
    idle = [m for m in messages[start:] if m.get("type") == "idle"]
    outcome = (idle[-1] if idle else record.get("info") if isinstance(record.get("info"), dict) else {}).get("outcome")
    return usage, dropped, model, agents, outcome, "\n\n".join(t for t in thinking if t), variants


class OpencodeBackend:
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型取会话记录记入 call.model。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": True}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位（调度器据此跳过不支持 effort 的候选）；表里没有的模型按通用档位。"""
        return MODEL_VARIANTS.get(model, EFFORT_VARIANTS)

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None, *, no_tools=False):
        binary = find_binary("PULSELOOP_OPENCODE", "opencode",
                             "找不到 opencode；npm install -g opencode-ai 或设置 PULSELOOP_OPENCODE")
        env = dict(env or {})
        if no_tools and session_id:
            raise RuntimeFailure("backend_error", "opencode 无工具模式只接受新会话")
        if model:
            provider, slash, name = model.partition("/")
            if not (provider and slash and name):
                raise RuntimeFailure("backend_error", f"opencode 的 model 要写 provider/model，收到 {model}")
            key = PROVIDER_KEYS.get(provider)
            if key and not env.get(key):
                raise RuntimeFailure("provider_error", f"opencode 的 {provider} 模型要凭据：节点 env 加 {key}")
        if effort:
            # opencode 没有强度开关，DeepSeek 的推理强度是模型变体（-m provider/model#variant）；deepseek-flash 的变体
            # 取 models.dev 的 reasoning_options.effort：low/high/max，没有 medium。
            if not model:
                raise RuntimeFailure("backend_error", "opencode 的 effort 是模型变体，要和 model（provider/model）一起写")
            supported = MODEL_VARIANTS.get(model, EFFORT_VARIANTS)
            if effort not in supported:
                detail = "/".join(supported) if supported else "没有强度变体，不要写 effort"
                raise RuntimeFailure("backend_error", f"opencode 的 {model} 不支持 effort={effort}；该模型支持：{detail}")
            model = f"{model}#{effort}"
        home = _home(env)
        base_model = model.partition("#")[0] if model else model
        # 宿主或节点放行的 OPENCODE_*/XDG_* 会把配置、数据目录指回用户那份，一律摘掉再写自己的。
        env = {name: value for name, value in env.items() if not name.startswith(("OPENCODE_", "XDG_"))}
        env.update({"HOME": home, "PWD": str(cwd), "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                    "OPENCODE_DISABLE_AUTOUPDATE": "1",
                    "OPENCODE_CONFIG_CONTENT": _config(home, env.get("TMPDIR") or "/tmp", network, no_tools)})
        if system:
            # opencode run 没有 system 开关，与 codex/dsh 一样前置进任务。
            task = f"系统要求：\n{system}\n\n任务：\n{task}"
        agent = NO_TOOLS_AGENT if no_tools else READ_AGENT if read_only else WRITE_AGENT
        # --auto 只批准没被显式拒绝的请求（如读 .env）；不加时 run 会拒绝并中断会话，却以 0 退出。
        argv = [binary, "run", "--standalone", "--format", "json"]
        if not no_tools:
            argv.append("--auto")
        argv += ["--agent", agent]
        if model:
            argv += ["-m", model]
        if session_id:
            # 续接的是上游输出时那个点：兄弟节点与重试各自 fork，不往上游会话里追加。
            argv += ["--session", session_id, "--fork"]
        argv.append("--")  # 后面没有位置参数：任务从 stdin 读
        current = []
        had_text = False
        returned_session = None
        errors = []
        unrecovered_late_quota = None
        recovery_step = False
        recovery_has_text = False
        noise = []
        reasoning = ""

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        async def line(stream, text):
            nonlocal returned_session, current, had_text, unrecovered_late_quota, recovery_step, recovery_has_text
            if stream != "stdout" or not text.strip():
                return
            try:
                event = json.loads(text)
                if not isinstance(event, dict) or "type" not in event:
                    raise ValueError("缺 type")
            except (ValueError, TypeError):
                noise.append(text)  # 杂音先记下；有完整结果就只警告，没有才否决
                return
            kind = event["type"]
            session = event.get("sessionID")
            if isinstance(session, str) and session and returned_session is None:
                returned_session = session
                await emit({"type": "session", "session_id": session})
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            if no_tools and (tool := tool_event_name(event)):
                reject_tool_call("opencode", tool)
            if kind == "step_start":
                current = []
                if unrecovered_late_quota is not None:
                    if recovery_step and recovery_has_text:
                        unrecovered_late_quota = None
                        recovery_step = False
                        recovery_has_text = False
                    else:
                        recovery_step = True
                        recovery_has_text = False
            elif kind == "text":
                piece = text_of(part.get("text"))
                current.append(piece)
                if piece.strip():
                    had_text = True
                    if recovery_step:
                        recovery_has_text = True
            elif kind == "error":
                error = event.get("error")
                err = error if isinstance(error, dict) else {"message": text_of(error)}
                errors.append(err)
                recovery_step = False
                recovery_has_text = False
                if had_text and _is_quota(err):
                    unrecovered_late_quota = err
            await emit(event)

        proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line,
                                 stdin_text=task)
        try:
            if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code < 0:
                check_process(proc, "backend_error")
            if unrecovered_late_quota is not None and recovery_step and recovery_has_text and proc.exit_code == 0:
                unrecovered_late_quota = None
            # 仅取最后一步正文，不回退上一步旧正文；text 缺正文或仅空白均视为无有效回答（C-04）
            answer = "\n".join(t for t in current if t)
            if unrecovered_late_quota is not None:
                raise _failure([unrecovered_late_quota], base_model, home)
            if errors and not answer.strip():
                raise _failure(errors, base_model, home)
            check_process(proc, "backend_error")
            if not answer.strip() or not isinstance(returned_session, str) or not returned_session:
                detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"opencode 缺回答文本或 sessionID{detail}")
            usage, actual_model, reasoning = await self._settle(binary, cwd, env, returned_session, agent, emit, effort)
            if errors:
                await emit({"type": "warning", "message":
                            f"opencode 途中报告 {len(errors)} 次 error，已恢复：{digest(text_of(errors[-1].get('message')))}"})
            if noise:
                await emit({"type": "warning",
                            "message": f"opencode 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(returned_session, answer, {**usage, "seconds": proc.seconds},
                                 proc.exit_code, stdout=proc.stdout, stderr=proc.stderr, model=actual_model,
                                 reasoning=reasoning)
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            exc.stdout, exc.stderr = proc.stdout, proc.stderr
            if not getattr(exc, "reasoning", ""):
                exc.reasoning = reasoning
            raise

    async def auth_status(self, env, models=None):
        """`opencode auth list --standalone`（不调模型），在隔离家目录里跑，只看每行末尾是 stored 的 provider 名，不读凭据文件。
        models 给了就按这些模型模式判断要不要登录：Zen 免费（opencode/*-free）不需要；opencode-go/*、其余 opencode/* 要对应的 auth 条目；
        deepseek/* 要节点 env 里的 DEEPSEEK_API_KEY；认不出的 provider 不拦（运行时报 provider_error 会冷却）。
        没给 models 就只回答有没有任何凭据。opencode 不显示账号名，account 恒为 None。"""
        env = dict(env or {})
        try:
            binary = find_binary("PULSELOOP_OPENCODE", "opencode",
                                 "找不到 opencode；npm install -g opencode-ai 或设置 PULSELOOP_OPENCODE")
            home = _home(env)
        except RuntimeFailure as e:
            return auth_failure(str(e)[:300])
        run_env = {k: v for k, v in env.items() if not k.startswith(("OPENCODE_", "XDG_"))}
        run_env.update({"HOME": home, "OPENCODE_DISABLE_AUTOUPDATE": "1"})
        proc = await run_process([binary, "auth", "list", "--standalone"], home, env=run_env, timeout=AUTH_TIMEOUT)
        if proc.timed_out:
            return auth_failure(f"opencode auth list 超过 {AUTH_TIMEOUT} 秒没有返回")
        if proc.exit_code != 0:
            return auth_failure(f"opencode auth list 退出码 {proc.exit_code}")
        stored = set()
        for line in strip_ansi(proc.stdout).splitlines():
            cells = [c for c in re.split(r"\s{2,}", line.strip()) if c]
            if len(cells) >= 2 and cells[-1].lower() == "stored":
                stored.add(cells[0])
        if not models:
            if not stored:
                return auth_failure(f"没有任何登录凭据：由用户执行 {_login_command(home)}")
            return {"ok": True, "account": None, "message": f"已有 {len(stored)} 份凭据"}   # 不回显 provider 名原文
        need, unknown = set(), set()
        for pattern in models:
            provider = pattern.partition("/")[0]
            if provider == "opencode" and pattern.endswith("-free"):
                continue
            if provider in AUTH_LABELS:
                need.add(provider)
            elif provider in PROVIDER_KEYS:
                if not env.get(PROVIDER_KEYS[provider]):
                    return auth_failure(f"缺 {PROVIDER_KEYS[provider]}：节点 env 要放行它，值不在日志里出现")
            else:
                unknown.add(provider)
        missing = sorted(AUTH_LABELS[p] for p in need if AUTH_LABELS[p] not in stored)
        if missing:
            return auth_failure(f"未登录 {'、'.join(missing)}：由用户执行 {_login_command(home)}")
        note = f"；{'、'.join(sorted(unknown))} 的登录状态判断不了，按可用处理" if unknown else ""
        if need:
            return {"ok": True, "account": None, "message": "已登录 " + "、".join(sorted(AUTH_LABELS[p] for p in need)) + note}
        return {"ok": True, "account": None, "message": "这些模型不需要登录" + note}

    async def _settle(self, binary, cwd, env, session, agent, emit, effort=None):
        """读会话记录：核对用的是 PulseLoop 的 agent、会话结局成功，取本次用量、实际模型与思考内容。读不到只告警。"""
        proc = await run_process([binary, "session", "export", "--standalone", session], cwd, env=env,
                                 timeout=EXPORT_TIMEOUT, idle_timeout=EXPORT_TIMEOUT)
        try:
            record = json.loads(proc.stdout) if proc.exit_code == 0 and not proc.timed_out else None
        except ValueError:
            record = None
        if not isinstance(record, dict):
            await emit({"type": "warning", "message": f"opencode session export 读不到会话 {session}，用量与实际模型缺省"})
            return {}, "", ""
        usage, dropped, model, agents, outcome, reasoning, variants = _this_turn(record)
        if agent == NO_TOOLS_AGENT:
            usage.pop("cost", None)
            usage.pop("currency", None)
        problem = None
        if effort and variants - {effort}:
            # 变体名写错时 opencode 照跑默认变体：要了强度却没生效就否决，不静默降级。
            problem = f"opencode 没用上变体 {effort}，实际 {sorted(variants - {effort})}"
        elif agents - {agent}:
            # 指定的 agent 没生效就是丢了只读/禁网规则；已经跑完，这里否决，改树由公共入口另行检查。
            problem = f"opencode 没用上 {agent}，实际 agent {sorted(agents - {agent})}"
        elif outcome not in (None, "succeeded"):
            problem = f"opencode 会话结局 {text_of(outcome)}"
        if problem:
            error = RuntimeFailure("backend_error", problem)
            error.reasoning = reasoning
            raise error
        if dropped:
            await emit(usage_warning("opencode", sorted(set(dropped))))
        if model:
            await emit({"type": "model", "model": model})
        if usage:
            await emit({"type": "usage", "usage": dict(usage)})
        return usage, model, reasoning
