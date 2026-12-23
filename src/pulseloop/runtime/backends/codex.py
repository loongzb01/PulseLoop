"""OpenAI Codex CLI 适配（codex exec --json）；续接用 exec fork，sandbox 走 -c 覆盖（fork/resume 无 -s 开关）。"""
import inspect
import json
import os
from pathlib import Path

from pulseloop.kernel.events import digest
from .base import (BackendResult, find_binary, reject_tool_call, replace_usage, safe_sum,
                   task_argv, text_of, usage_warning)
from ..supervisor import run_process
from ..support import check_process, RuntimeFailure, usable_number

USAGE_KEYS = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
              "cached_input_tokens": "cache_read_tokens", "cache_write_input_tokens": "cache_write_tokens"}
# 与创建层隔离：-c mcp_servers={} 只做表合并、清不掉已配服务（0.162.1 核验），故不读 $CODEX_HOME/config.toml
#（auth 仍走 CODEX_HOME），再关 plugins/apps 两类内置 MCP 来源；模型随之取 codex 内置默认，要指定走 model 参数。
# --ignore-rules：交互会话攒下的 execpolicy allow 规则会让命令跑到沙箱外。
# skills.include_instructions=false：不把用户 ~/.codex/skills 的清单注入开发者消息。
EFFORTS = ("low", "medium", "high", "max")
FAST_ENV = "PULSELOOP_CODEX_FAST"
FAST_ON = frozenset({"1", "true", "yes", "on", "fast", "priority"})
FAST_OFF = frozenset({"", "0", "false", "no", "off", "default", "standard", "normal"})
# 仅放行 fast（priority）档位并显式关闭 ultrafast_mode；codex 0.177.3 实测 exec 与 exec fork 均生效。
FAST_FLAGS = ["--enable", "fast_mode", "--disable", "ultrafast_mode", "-c", 'service_tier="fast"']
ISOLATION = ["--ignore-user-config", "--ignore-rules", "--disable", "plugins", "--disable", "apps",
             "-c", "skills.include_instructions=false"]
NO_TOOLS = [flag for feature in ("shell_tool", "multi_agent", "multi_agent_v2", "browser_use", "in_app_browser",
                                "image_generation", "view_image", "hooks", "goals", "memories",
                                "skill_search", "skill_mcp_dependency_install")
            for flag in ("--disable", feature)] + ["-c", 'web_search="disabled"']
# exec 的 item 除消息、推理与错误外都按工具处理，包括未来版本新增的 item 类型。
NON_TOOL_ITEMS = {"agent_message", "reasoning", "error"}


def tool_event_name(event):
    kind = event["type"]
    if isinstance(kind, str) and kind.startswith("item."):
        item = event.get("item")
        item = item if isinstance(item, dict) else {}
        item_type = text_of(item.get("type"))
        if item_type not in NON_TOOL_ITEMS:
            name = item.get("tool")
            if name and item.get("server"):
                name = f"{item['server']}/{name}"
            return name or item_type or kind
    return None


def _rollout(env, thread_id):
    """codex 把会话落在 $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-<id>.jsonl；找不到返回 None。"""
    home = (env or {}).get("CODEX_HOME") or os.environ.get("CODEX_HOME")
    if not home:
        user_home = (env or {}).get("HOME") or os.environ.get("HOME")
        if not user_home:
            return None
        home = os.path.join(user_home, ".codex")
    matches = sorted(Path(home, "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    return matches[-1] if matches else None


def _fast_mode(env):
    """底层 fast 开关（PULSELOOP_CODEX_FAST）：节点 env 优先，否则看宿主环境；严禁 ultrafast。"""
    if env is not None and FAST_ENV in env:
        raw = env[FAST_ENV]
    else:
        raw = os.environ.get(FAST_ENV)
    if raw is None:
        return False
    value = str(raw).strip().lower()
    if value in FAST_OFF:
        return False
    if value in FAST_ON:
        return True
    compact = value.replace("-", "").replace("_", "").replace(" ", "")
    if "ultrafast" in compact:
        raise RuntimeFailure("backend_error",
                             f"{FAST_ENV}={raw!r} 不允许开启 ultrafast；仅支持 fast 模式（设 1/true/fast 开启，0/false 关闭）")
    raise RuntimeFailure("backend_error",
                         f"{FAST_ENV}={raw!r} 无效；设 1/true/yes/on/fast 开启 fast 模式，或 0/false/no/off/default 关闭（不支持 ultrafast）")


def _this_turn(path):
    """rollout 里最后一个 turn_context 是本次调用：取它的 model、其后的 service_tier 与 token_count 累计差。"""
    model, counts, saw_tier, service_tier, saw_ultrafast = "", [], False, None, False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "turn_context":
            model, counts, saw_tier, service_tier, saw_ultrafast = text_of(payload.get("model")), [], False, None, False
        elif payload.get("type") == "thread_settings_applied" and isinstance(payload.get("thread_settings"), dict):
            saw_tier = True
            raw_tier = payload["thread_settings"].get("service_tier")
            service_tier = text_of(raw_tier).strip().lower() if raw_tier is not None else None
            if service_tier and "ultrafast" in service_tier.replace("-", "").replace("_", "").replace(" ", ""):
                saw_ultrafast = True
        elif payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
            counts.append(payload["info"])
    tier = (saw_tier, "ultrafast" if saw_ultrafast else service_tier)
    if not counts:
        return model, None, tier
    first, last = counts[0], counts[-1]
    out = {}
    for key in USAGE_KEYS:
        values = [_count(info, field, key) for info, field in
                  ((last, "total_token_usage"), (first, "total_token_usage"), (first, "last_token_usage"))]
        if None not in values:
            delta = values[0] - (values[1] - values[2])
            if usable_number(delta):
                out[key] = delta
    return model, out or None, tier


def _count(info, field, key):
    usage = info.get(field)
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and usable_number(value) else None


class CodexBackend:
    # codex exec 支持 -m；fork 支持 --json/-m/-c，但没有 -C/-s，工作目录由进程 cwd 承担，sandbox 用 -c sandbox_mode。
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型记入 call.model。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": True}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位（调度器据此跳过不支持 effort 的候选）。"""
        return EFFORTS

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None, *, no_tools=False):
        fast = _fast_mode(env)
        binary = find_binary("PULSELOOP_CODEX", "codex", "找不到 codex；npm install -g @openai/codex 或设置 PULSELOOP_CODEX")
        if no_tools and session_id:
            raise RuntimeFailure("backend_error", "codex 无工具模式只接受新会话")
        sandbox = "read-only" if read_only or no_tools else "workspace-write"
        if system:
            # codex exec 没有 system 开关，与 dsh 一样前置进任务。
            task = f"系统要求：\n{system}\n\n任务：\n{task}"
        configs = ["-c", 'approval_policy="never"']
        if fast:
            configs += FAST_FLAGS
        if effort:
            # 四档与 codex 的 model_reasoning_effort 同名（codex 还收 none/minimal/xhigh，PulseLoop 不用）；fork 也认 -c。
            if effort not in EFFORTS:
                raise RuntimeFailure("backend_error", f"codex 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}")
            configs += ["-c", f'model_reasoning_effort="{effort}"']
        if no_tools:
            configs += NO_TOOLS
        elif network and not read_only:
            # workspace-write 默认不联网；boundary.network=true 才放开。
            configs += ["-c", "sandbox_workspace_write.network_access=true"]
        if session_id:
            # fork 从上游会话结束时的点分出新会话：兄弟节点与重试互不看见。
            argv = [binary, "exec", "fork", "--json", *ISOLATION, *configs, "-c", f'sandbox_mode="{sandbox}"']
        else:
            argv = [binary, "exec", "--json", *ISOLATION, "-C", str(cwd), "--skip-git-repo-check",
                    "-s", sandbox, *configs]
        if model:
            argv += ["-m", model]
        tail, stdin_text = task_argv(task)
        argv += [session_id, *tail] if session_id else tail
        usage, summary = {}, []
        returned_session = None
        saw_message = False
        saw_completed = False
        turn_failed = False
        errors = []
        noise = []

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        async def line(stream, text):
            nonlocal returned_session, saw_message, saw_completed, turn_failed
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
                reject_tool_call("codex", tool)
            if kind == "thread.started":
                returned_session = event.get("thread_id")
                await emit({"type": "session", "session_id": returned_session})
            elif kind == "turn.started":
                saw_completed = False
                saw_message = False
                summary.clear()
            elif kind == "turn.completed":
                saw_completed = True
                # turn.completed.usage 是整个 thread 的累计快照（续接含上游），取最新合法累计快照，收尾时再按 rollout 换成本次增量。
                before_usage = dict(usage)
                dropped = replace_usage(usage, event.get("usage"), USAGE_KEYS)
                if dropped:
                    await emit(usage_warning("codex", dropped))
                if usage != before_usage:
                    if "input_tokens" in usage and "output_tokens" in usage:
                        total = safe_sum(usage["input_tokens"], usage["output_tokens"])
                        if total is not None:
                            usage["total_tokens"] = total
                        else:
                            usage.pop("total_tokens", None)
                            await emit(usage_warning("codex", ["total_tokens"]))
                    else:
                        usage.pop("total_tokens", None)
                    if not session_id:
                        await emit({"type": "usage", "usage": dict(usage)})
            elif kind == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    saw_message = True
                    summary[:] = [text_of(item.get("text"))]
            elif kind == "turn.failed":
                turn_failed = True
            elif kind == "error":
                errors.append(text_of(event.get("message")))
            await emit({k: v for k, v in event.items() if k != "usage"})

        proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line,
                                 stdin_text=stdin_text)
        try:
            actual_model, turn, tier = "", None, (False, None)
            path = _rollout(env, returned_session) if isinstance(returned_session, str) and returned_session else None
            if path is not None:
                actual_model, turn, tier = _this_turn(path)
                if actual_model:
                    await emit({"type": "model", "model": actual_model})
                if session_id and turn is not None:
                    increment = {USAGE_KEYS[key]: value for key, value in turn.items() if usable_number(value)}
                    if increment:
                        usage.update(increment)
                        if "input_tokens" in increment and "output_tokens" in increment:
                            total = safe_sum(usage["input_tokens"], usage["output_tokens"])
                            if total is not None:
                                usage["total_tokens"] = total
                            else:
                                usage.pop("total_tokens", None)
                                await emit(usage_warning("codex", ["total_tokens"]))
                        elif "input_tokens" in increment or "output_tokens" in increment:
                            usage.pop("total_tokens", None)
            if session_id and usage and (path is None or turn is None):
                await emit({"type": "warning", "message":
                            "codex 续接会话的用量是 thread 累计（含上游），未找到 rollout，无法扣出本次增量"})
            if session_id and usage:
                await emit({"type": "usage", "usage": dict(usage)})
            check_process(proc, "backend_error")
            if turn_failed:
                raise RuntimeFailure("backend_error", "codex 报告失败")
            if errors and not (saw_completed and saw_message):
                raise RuntimeFailure("backend_error",
                                     f"codex 报告 {len(errors)} 次 error，且没有 turn.completed + agent_message")
            # 成功要有完整回合的证据：中途的 agent_message 不等于回合结束；半截的 turn.completed 只是杂音，不算完成。
            missing = [name for name, seen in (("thread_id", isinstance(returned_session, str) and returned_session),
                                               ("agent_message", saw_message), ("turn.completed", saw_completed))
                       if not seen]
            if missing:
                detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"codex 缺 {'、'.join(missing)}，回合没有完整结束{detail}")
            saw_tier, applied_tier = tier
            if applied_tier == "ultrafast":
                raise RuntimeFailure("backend_error", "codex 实际应用了 ultrafast 档位，已拒绝（仅允许标准或 fast 模式）")
            if fast and saw_tier and applied_tier not in ("priority", "fast"):
                await emit({"type": "warning", "message":
                            f"codex 开启了 fast 模式，但 rollout 记录的 service_tier={applied_tier or 'default'}（当前模型可能不支持 fast）"})
            if errors:
                await emit({"type": "warning", "message":
                            f"codex 途中报告 {len(errors)} 次 error，已恢复：{digest(errors[-1])}"})
            if noise:
                await emit({"type": "warning",
                            "message": f"codex 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(returned_session, "".join(summary), {**usage, "seconds": proc.seconds},
                                 proc.exit_code, stdout=proc.stdout, stderr=proc.stderr, model=actual_model)
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            exc.stdout, exc.stderr = proc.stdout, proc.stderr
            raise
