"""Claude Code CLI 适配（claude -p --output-format stream-json --verbose）；去掉 CLAUDECODE 防嵌套拒绝。"""
import inspect
import json

from pulseloop.kernel.events import digest
from .base import BackendResult, add_usage, find_binary, reject_tool_call, task_argv, text_of, usage_warning
from ..supervisor import run_process
from ..support import check_process, RuntimeFailure, usable_number

USAGE_KEYS = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
              "cache_read_input_tokens": "cache_read_tokens", "cache_creation_input_tokens": "cache_write_tokens"}
# 只读：--tools 收窄可用的内置工具集（--allowedTools 只预先放行、不收窄）；写/执行工具再显式拒绝一遍。
READ_ONLY_TOOLS = "Read,Glob,Grep"
WRITE_TOOLS = "Write,Edit,NotebookEdit,Bash"
NETWORK_TOOLS = "WebFetch,WebSearch"
# agent 要能跑测试、构建：-p 下 acceptEdits 只自动批准改文件，Bash 不预先放行就被拒（模型只能说"没有权限"）。
# --allowedTools 只预先放行、不收窄工具集；只放 Bash，联网工具不放（network=false 时仍在 --disallowedTools 里）。
# boundary.forbid_commands 对 agent 只是声明：claude 内部跑什么命令内核看不见，事后只 diff 工作树。
AGENT_ALLOWED_TOOLS = "Bash"
EFFORTS = ("low", "medium", "high", "max")
# 与创建层隔离：只认空的 --mcp-config（不加载用户/项目/插件的 MCP 服务，含 pulseloop 自己），关掉斜杠命令与 skills；
# settings 只读 project（工作区里提交了的 .claude/settings.json），不读 user/local（local 指向主检出的私人文件）。
ISOLATION = ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
             "--setting-sources", "project"]
# auto-memory 的键是主仓库，失败尝试写下的"经验"会跨尝试、跨 run 累积，绕过棘轮。
ISOLATION_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
NO_TOOLS = ["--restricted", "--tools", "", "--disallowedTools", "mcp__*",
            "--no-session-persistence", "--include-partial-messages"]
TOOL_TASK_TYPES = ("local_bash", "local_agent", "mcp_task", "remote_agent")
# 同一进程内各会话结束时的累计花费：续接会话的 total_cost_usd 含上游，按它扣出本次增量。
_session_cost = {}


def tool_event_name(event):
    """识别 SDKMessages 及流式内容块里的工具证据。"""
    kind = event["type"]
    if kind == "tool_progress":
        tool_id = event.get("tool_use_id")
        if event.get("heartbeat") is True and isinstance(tool_id, str) and tool_id.startswith("hook-"):
            return None
        return event.get("tool_name") or kind
    if kind == "tool_use_summary":
        return kind
    if kind == "system":
        subtype = event.get("subtype")
        if subtype == "permission_denied" or (
            subtype in ("task_started", "task_progress", "task_updated", "task_notification", "informational")
            and event.get("tool_use_id")
        ):
            return event.get("tool_name") or event.get("last_tool_name") or event.get("task_type") or subtype
        if subtype == "task_started" and event.get("ambient") is not True and event.get("task_type") in TOOL_TASK_TYPES:
            return event["task_type"]
        if subtype == "background_tasks_changed" and isinstance(tasks := event.get("tasks"), list):
            for task in tasks:
                if isinstance(task, dict) and task.get("ambient") is not True and task.get("task_type") in TOOL_TASK_TYPES:
                    return task["task_type"]
    if kind == "result" and isinstance(denials := event.get("permission_denials"), list) and denials:
        first = denials[0]
        return (first.get("tool_name") if isinstance(first, dict) else None) or "permission_denials"
    blocks = [event]
    if kind in ("assistant", "user"):
        if event.get("parent_tool_use_id"):
            return "parent_tool_use_id"
        if kind == "user" and event.get("tool_use_result") is not None:
            return "tool_use_result"
        message = event.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            blocks.extend(message["content"])
    elif kind == "stream_event":
        partial = event.get("event")
        if isinstance(partial, dict):
            blocks.append(partial.get("content_block"))
    for block in blocks:
        if isinstance(block, dict):
            block_type = block.get("type")
            if isinstance(block_type, str) and block_type.endswith(("tool_use", "tool_result")):
                return block.get("name") or block_type
    return None


class ClaudeBackend:
    # system 走 --append-system-prompt；只读模式 --tools 只给 Read/Glob/Grep 并拒绝写工具，permission-mode 不变；
    # 非只读（agent）加 --allowedTools Bash 预先放行命令执行。
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型记入 call.model。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": True}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位（调度器据此跳过不支持 effort 的候选）。"""
        return EFFORTS

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None, *, no_tools=False):
        binary = find_binary("PULSELOOP_CLAUDE", "claude", "找不到 claude；安装 Claude Code 或设置 PULSELOOP_CLAUDE")
        # 宿主环境带 CLAUDECODE 时嵌套的 claude 会拒绝启动。
        env = {**{name: value for name, value in (env or {}).items() if name != "CLAUDECODE"}, **ISOLATION_ENV}
        argv = [binary, "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits", *ISOLATION]
        denied = []
        if no_tools:
            if session_id:
                raise RuntimeFailure("backend_error", "claude 无工具模式只接受新会话")
            argv += NO_TOOLS
        elif read_only:
            argv += ["--tools", READ_ONLY_TOOLS]
            denied.append(WRITE_TOOLS)
        else:
            argv += ["--allowedTools", AGENT_ALLOWED_TOOLS]
        if not network and not no_tools:
            denied.append(NETWORK_TOOLS)
        if denied:
            argv += ["--disallowedTools", ",".join(denied)]
        if model:
            argv += ["--model", model]
        if effort:
            # claude --effort 收 low/medium/high/xhigh/max（2.1.293 --help）；四档同名直传。
            if effort not in EFFORTS:
                raise RuntimeFailure("backend_error", f"claude 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}")
            argv += ["--effort", effort]
        if system:
            argv += ["--append-system-prompt", system]
        if session_id:
            # 续接的是上游输出时那个点：兄弟节点与重试各自 fork，不往上游会话里追加。
            argv += ["--resume", session_id, "--fork-session"]
        tail, stdin_text = task_argv(task)
        argv += tail if stdin_text is None else []  # 长任务不给位置参数，claude -p 从 stdin 读
        usage, summary = {}, []
        returned_session = session_id
        final_seen = False
        failed_reason = None
        actual_model = ""
        noise = []

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        async def line(stream, text):
            nonlocal returned_session, final_seen, failed_reason, actual_model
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
            if no_tools and (tool := tool_event_name(event)):
                reject_tool_call("claude", tool)
            if kind == "system" and event.get("subtype") == "init":
                returned_session = event.get("session_id", returned_session)
                if isinstance(event.get("model"), str) and event["model"]:
                    actual_model = event["model"]
                    await emit({"type": "model", "model": actual_model})
                if returned_session:
                    await emit({"type": "session", "session_id": returned_session})
            elif kind == "assistant":
                message = event.get("message") or {}
                for block in message.get("content") or [] if isinstance(message, dict) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text"):
                        await emit({"type": "text", "text": text_of(block["text"])})
                    elif block.get("type") == "tool_use":
                        await emit({"type": "tool_use", "name": text_of(block.get("name", ""))})
            elif kind == "result":
                final_seen = True
                returned_session = event.get("session_id", returned_session)
                final = event.get("result")
                if bool(event.get("is_error")) or event.get("subtype") != "success":
                    failed_reason = text_of(final)[:300] or str(event.get("subtype", ""))
                if isinstance(final, str) and final:
                    summary[:] = [final]
                await emit({k: v for k, v in event.items() if k != "usage"})  # result 行进 backend.jsonl
                # result.usage 是本次调用的量（续接也不含上游）；total 含缓存读写，与 codex 的 input 含缓存同口径。
                dropped = add_usage(usage, event.get("usage"), USAGE_KEYS)
                if dropped:
                    await emit(usage_warning("claude", dropped))
                if any(key in usage for key in USAGE_KEYS.values()):
                    usage["total_tokens"] = sum(usage.get(key, 0) for key in USAGE_KEYS.values())
                cost = event.get("total_cost_usd")
                if no_tools:
                    pass  # 订阅 CLI 自报的美元估价不是这次调用的计费
                elif usable_number(cost):
                    # 同会话续接时 session_id == returned_session：先读旧累计基准，再写入新累计值，避免误算 cost=0.0。
                    base = _session_cost.get(session_id) if session_id else None
                    if isinstance(returned_session, str) and returned_session:
                        _session_cost[returned_session] = cost
                    if session_id:
                        # total_cost_usd 是会话累计：续接时扣掉上游结束时的累计，拿不到上游记录就照记并警告。
                        if base is not None and cost >= base:
                            cost -= base
                        else:
                            await emit({"type": "warning", "message":
                                        "claude 续接会话的 total_cost_usd 含上游累计，本进程没有上游记录，cost 按累计值记"})
                    usage["cost"], usage["currency"] = cost, "USD"
                elif cost is not None:
                    await emit({"type": "warning", "message": "claude 上报的 total_cost_usd 不是非负数值，已丢弃"})
                if usage:
                    await emit({"type": "usage", "usage": dict(usage)})

        proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line,
                                 stdin_text=stdin_text)
        try:
            check_process(proc, "backend_error")
            if failed_reason is not None:  # 协议内自报失败先于完整性检查：同一语义统一 backend_error
                raise RuntimeFailure("backend_error", f"claude result 报告失败：{failed_reason}")
            if not final_seen or not isinstance(returned_session, str) or not returned_session:
                detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"claude 缺 result 或 session_id{detail}")
            if noise:
                await emit({"type": "warning",
                            "message": f"claude 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(returned_session, "".join(summary), {**usage, "seconds": proc.seconds},
                                 proc.exit_code, stdout=proc.stdout, stderr=proc.stderr, model=actual_model)
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            exc.stdout, exc.stderr = proc.stdout, proc.stderr
            raise
