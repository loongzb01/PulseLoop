"""Cognition Devin CLI 适配（devin 3000.14.30821 / agent 3000.17.16，-p + --prompt-file + --export ATIF-v1.7）。

协议以 2026-12-10 真跑为准（docs/decisions/2026-12-10-devin-backend.md）：
- 进程与配置隔离：`--process-model in-process --respect-workspace-trust false --config <临时 config.json>`，子进程
  `XDG_CONFIG_HOME` 指向一次性空配置目录（带空 `mcp_config.json`），关闭 `auto_update/notify/attribution/subagents_enabled`
  及 `cursor/windsurf/claude/copilot/codex/kiro/opencode/zed/cloud` 九项外部导入（保留项目 `AGENTS.md`）；剥掉宿主
  `DEVIN_*` 与 `ANTIGRAVITY_*`。登录态与会话库走 `HOME` 下 `~/.local/share/devin/`，适配器不读不改。
- 项目级 `.devin/config*.json` 与 `.devin/mcp_config*.json` 优先级高于 `--config` 且可带 hooks/mcpServers/permissions，
  启动前从 cwd 向上查到 git 根，命中即 provider_error 拒跑。
- 读写：不能用 `--sandbox`（真跑证实它强制切 autonomous 模式并忽略 `--permission-mode`）；写（agent）用
  `--permission-mode dangerous` 并 deny `mcp__*`（`network=False` 另拒 `Fetch(http://*)`/`Fetch(https://*)`）；
  只读（judge）用 `--permission-mode auto` 并在 config 里 allow `read/grep/glob`、deny `edit/exec/Write/Fetch/mcp__*`，
  收尾再核对导出轨迹中写与命令工具无未拒绝执行。
- 型号与强度：CLI 无 `--effort` 开关，家族型号拼成 `<family 句点换连字符>-<effort>`（如 `swe-2.1` + `high` → `swe-2-1-high`），
  收尾核对实报模型档位；续接 `-r <session_id>` 续在原会话上，用量与思考只取最后一条 `source=user` 之后的 agent 步；
  `prompt_tokens` 含 `cached_tokens`，扣掉缓存后与其他后端同口径。
"""
import asyncio
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from .base import BackendResult, add_usage, find_binary, strip_ansi, text_of, usage_warning
from .. import workspace
from ..supervisor import run_process
from ..support import RuntimeFailure, check_process, usable_number

DEFAULT_FAMILY = "swe-2.1"
EFFORTS = ("low", "medium", "high", "max")
TIERS = ("low", "medium", "high", "xhigh", "max")
LIMITED_EFFORTS = {
    "gemini-4-carbon": ("low", "medium", "high"),
    "gemini-4-neon": ("low", "medium", "high"),
}
STRIPPED_PREFIXES = ("DEVIN_", "ANTIGRAVITY_")
WORKSPACE_FILES = (
    ".devin/config.json",
    ".devin/config.local.json",
    ".devin/mcp_config.json",
    ".devin/mcp_config.local.json",
)
FORBIDDEN_READONLY_TOOLS = frozenset({
    "edit", "write", "notebook_edit", "exec", "write_to_process", "kill_shell", "mcp_call_tool",
})
DENIED_TEXT = re.compile(r"\bwas denied by\b|\bpermission\b.*\bdenied\b|\bauto-denied\b", re.I)
QUOTA_TEXT = re.compile(
    r"RESOURCE_EXHAUSTED|insufficient[_ ]quota|exhausted your quota|quota (?:exceeded|exhausted)"
    r"|rate[ -]limit(?:ed| exceeded)|credits? (?:balance is too low|exhausted|exceeded)|out of credits"
    r"|ACU limit(?: exceeded| reached)?",
    re.I,
)
QUOTA_429 = re.compile(r"(?<!\d)429(?!\d)")
QUOTA_429_WORDS = re.compile(r"quota|rate limit|too many requests|exhausted|acu|credits", re.I)
AUTH_TEXT = re.compile(
    r"not logged in|authentication required|not authenticated|UNAUTHENTICATED"
    r"|failed to load.*credentials|invalid.*credentials|sign in with `?(?:devin )?auth login`?"
    r"|run `?(?:devin )?auth login`?",
    re.I,
)
RETRY_DELAY = re.compile(r'retryDelay"?\s*[:=]\s*"?([+−-]?\d+(?:\.\d*)?)s\b', re.I)
RETRY_TEXT = re.compile(
    r"(?:retry|try again)\D{0,20}?(?<![.+−-])([+−-]?\s*(?:\d+(?:\.\d*)?|\.\d+))"
    r"\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|h)\b",
    re.I,
)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
READ_IMPORTS = {
    "agents_standard": True,
    "cursor": False,
    "windsurf": False,
    "claude": False,
    "copilot": False,
    "codex": False,
    "kiro": False,
    "opencode": False,
    "zed": False,
    "cloud": False,
}


def _tier(model):
    """型号末尾自带的档位（如 swe-2-1-high / gemini-4-neon-xhigh）；家族名（如 swe-2.1、gpt-6.2-astra）返回 None。"""
    if not isinstance(model, str) or "-" not in model:
        return None
    tier = model.rsplit("-", 1)[1]
    return tier if tier in TIERS else None


def _matches_effort(reported, effort):
    tokens = [part for part in re.split(r"[^a-z0-9]+", (reported or "").lower()) if part]
    return effort in tokens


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
        datetime.now(timezone.utc) + timedelta(seconds=seconds)   # D-03：只保留可表示的非负整数秒
    except (OverflowError, ValueError, OSError):
        return None
    return seconds


def _classify(text, model, detail):
    """额度/限流 → quota_exhausted；未登录 → provider_error；其余交调用方按 backend_error/invalid_output 处理。"""
    if QUOTA_TEXT.search(text) or (QUOTA_429.search(text) and QUOTA_429_WORDS.search(text)):
        seconds = _retry_seconds(text)
        extra = {} if seconds is None else {"retry_after_seconds": seconds}
        return RuntimeFailure("quota_exhausted", f"devin 的 {model or '默认模型'} 额度用完或被限流：{detail}", **extra)
    if AUTH_TEXT.search(text):
        return RuntimeFailure(
            "provider_error",
            f"devin 未登录或登录失效：{detail}；在终端运行 devin auth login 登录（凭据由 devin 自己保管，PulseLoop 不读）",
        )
    return None


def _build_config(read_only, network):
    if read_only:
        permissions = {
            "allow": ["read", "grep", "glob"],
            "deny": ["edit", "exec", "Write(**)", "Write(/**)", "Fetch(http://*)", "Fetch(https://*)", "mcp__*"],
        }
    else:
        deny = ["mcp__*"]
        if not network:
            deny += ["Fetch(http://*)", "Fetch(https://*)"]
        permissions = {"deny": deny}
    return {
        "auto_update": False,
        "notify": "never",
        "attribution": False,
        "subagents_enabled": False,
        "read_config_from": dict(READ_IMPORTS),
        "permissions": permissions,
    }


async def _toplevel(cwd):
    try:
        top = await workspace.git(cwd, "rev-parse", "--show-toplevel", timeout=15)
    except (OSError, RuntimeFailure, asyncio.TimeoutError):
        return None
    return os.path.realpath(top) if top else None


async def _guard_workspace(cwd):
    """devin 从 cwd 向上查找 .devin/，且项目级配置（优先级 3/4）高于 --config（优先级 5），可定义 hooks/mcpServers/permissions。"""
    real = Path(os.path.realpath(str(cwd)))
    top = await _toplevel(cwd)
    roots = [real]
    if top is not None:
        top_path = Path(top)
        for parent in real.parents:
            roots.append(parent)
            if parent == top_path:
                break
        if top_path not in roots:
            roots.append(top_path)
    else:
        roots.extend(real.parents)
    seen = set()
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        for rel in WORKSPACE_FILES:
            candidate = os.path.join(str(root), rel)
            if os.path.lexists(candidate):
                raise RuntimeFailure(
                    "provider_error",
                    f"devin 拒绝在带有 {candidate} 的工作区运行：项目级 .devin 配置可加载 hooks/MCP 或覆盖隔离权限；"
                    "移走或删掉该文件后重试",
                )


def _accumulate_step_metrics(usage, raw):
    """单步或汇总 metrics 累加进 usage。devin 的 prompt_tokens 已含 cached_tokens，扣出未缓存 input_tokens。"""
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["metrics"]
    dropped = []
    has_prompt = "prompt_tokens" in raw
    has_cached = "cached_tokens" in raw
    prompt = raw.get("prompt_tokens")
    cached = raw.get("cached_tokens")
    prompt_ok = usable_number(prompt) if has_prompt else False
    cached_ok = usable_number(cached) if has_cached else False
    if has_prompt and not prompt_ok:
        dropped.append("prompt_tokens")
    if has_cached and not cached_ok:
        dropped.append("cached_tokens")
    if prompt_ok and cached_ok:
        if cached > prompt:
            dropped.append("cached_tokens")
            if add_usage(usage, {"prompt_tokens": prompt}, {"prompt_tokens": "input_tokens"}):
                dropped.append("prompt_tokens")
        else:
            uncached = prompt - cached
            bad_in = add_usage(usage, {"prompt_tokens": uncached}, {"prompt_tokens": "input_tokens"})
            bad_ca = add_usage(usage, {"cached_tokens": cached}, {"cached_tokens": "cache_read_tokens"})
            dropped.extend(bad_in + bad_ca)
    elif prompt_ok:
        dropped.extend(add_usage(usage, {"prompt_tokens": prompt}, {"prompt_tokens": "input_tokens"}))
    elif cached_ok:
        dropped.extend(add_usage(usage, {"cached_tokens": cached}, {"cached_tokens": "cache_read_tokens"}))
    if "completion_tokens" in raw:
        dropped.extend(add_usage(usage, {"completion_tokens": raw["completion_tokens"]},
                                 {"completion_tokens": "output_tokens"}))
    return dropped


class DevinBackend:
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型从 export 记入 call.model。
    META = {
        "help": "",
        "default_model": "配置决定",
        "models": ["配置决定"],
        "read_only_capable": True,
        "no_tools_capable": False,
    }

    @classmethod
    def efforts(cls, model=None):
        """家族型号按表返回支持档位（gemini-4-carbon/neon 无 max，其余四档）；已带档位后缀的型号只认同名一档。"""
        if model in LIMITED_EFFORTS:
            return LIMITED_EFFORTS[model]
        tier = _tier(model)
        if tier is not None:
            return (tier,) if tier in EFFORTS else ()
        return EFFORTS

    @classmethod
    def _resolve_model(cls, model, effort):
        if not effort:
            return model
        supported = cls.efforts(model)
        if effort not in supported:
            tier = _tier(model)
            if effort not in EFFORTS:
                reason = f"devin 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}"
            elif model in LIMITED_EFFORTS:
                reason = f"devin 的型号 {model} 不支持 effort={effort}；可选 {'/'.join(supported)}"
            elif tier is not None and not supported:
                reason = f"devin 的型号 {model} 已带档位 {tier}（不在四档里），不能另写 effort={effort}；去掉 effort"
            else:
                reason = (f"devin 的型号 {model} 已带档位 {tier}，effort={effort} 与之冲突；"
                          f"去掉 effort，或改用 {model.rsplit('-', 1)[0]}-{effort}")
            raise RuntimeFailure("backend_error", reason)
        if _tier(model) == effort:
            return model
        family = model or DEFAULT_FAMILY
        return f"{family.replace('.', '-')}-{effort}"

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None, *, no_tools=False):
        if no_tools:
            raise RuntimeFailure("backend_error", "devin 不支持无工具模式")
        resolved_model = self._resolve_model(model, effort)
        binary = find_binary("PULSELOOP_DEVIN", "devin", "找不到 devin；安装 Devin CLI 或设置 PULSELOOP_DEVIN")
        await _guard_workspace(cwd)
        if system:
            task = f"系统要求：\n{system}\n\n任务：\n{task}"

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        tmp_dir = tempfile.mkdtemp(prefix="pulseloop-devin-")
        try:
            xdg_dir = Path(tmp_dir, "xdg")
            devin_cfg_dir = xdg_dir / "devin"
            devin_cfg_dir.mkdir(parents=True, exist_ok=True)
            (devin_cfg_dir / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")
            cfg_path = devin_cfg_dir / "config.json"
            cfg_path.write_text(json.dumps(_build_config(read_only, network), ensure_ascii=False), encoding="utf-8")
            prompt_path = Path(tmp_dir, "prompt.txt")
            prompt_path.write_text(task, encoding="utf-8")
            export_path = Path(tmp_dir, "export.json")

            child_env = {k: v for k, v in (env or {}).items() if not k.startswith(STRIPPED_PREFIXES)}
            child_env["XDG_CONFIG_HOME"] = str(xdg_dir)

            argv = [
                binary,
                "--process-model", "in-process",
                "--respect-workspace-trust", "false",
                "--config", str(cfg_path),
                "--permission-mode", "auto" if read_only else "dangerous",
            ]
            if resolved_model:
                argv += ["--model", resolved_model]
            if session_id:
                argv += ["-r", session_id]
            argv += ["--prompt-file", str(prompt_path), "--export", str(export_path), "-p"]

            proc = await run_process(argv, cwd, env=child_env, timeout=timeout, idle_timeout=idle_timeout)
            try:
                if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code < 0:
                    check_process(proc, "backend_error")
                clean_stderr = strip_ansi(proc.stderr or "").strip()
                clean_stdout = strip_ansi(proc.stdout or "").strip()
                combined = "\n".join(part for part in (clean_stderr, clean_stdout) if part)
                detail = (clean_stderr[-300:] or clean_stdout[-300:]).strip()
                if proc.exit_code:
                    raise _classify(combined, resolved_model or model, detail) or RuntimeFailure(
                        "backend_error", f"devin 执行失败（退出码 {proc.exit_code}）：{detail or '没有错误说明'}"
                    )
                if not export_path.is_file():
                    raise _classify(combined, resolved_model or model, detail) or RuntimeFailure(
                        "invalid_output", "devin 未写出 export 会话文件"
                    )
                try:
                    doc = json.loads(export_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise RuntimeFailure("invalid_output", f"devin export 不是合法 JSON：{exc}") from None
                if not isinstance(doc, dict):
                    raise RuntimeFailure("invalid_output", "devin export 顶层不是 JSON 对象")
                returned_session = doc.get("session_id")
                steps = doc.get("steps")
                if not isinstance(returned_session, str) or not returned_session or not isinstance(steps, list):
                    raise RuntimeFailure("invalid_output", "devin export 缺 session_id 或 steps")

                await emit({"type": "session", "session_id": returned_session})

                user_indices = [i for i, s in enumerate(steps) if isinstance(s, dict) and s.get("source") == "user"]
                missing_turn_boundary = False
                if user_indices:
                    tail = steps[user_indices[-1] + 1:]
                    turn_steps = [s for s in tail if isinstance(s, dict) and s.get("source") == "agent"]
                elif not session_id:
                    turn_steps = [s for s in steps if isinstance(s, dict) and s.get("source") == "agent"]
                else:
                    turn_steps = []
                    missing_turn_boundary = True

                actual_model = ""
                for step in turn_steps:
                    extra = step.get("extra") if isinstance(step.get("extra"), dict) else {}
                    candidate = extra.get("generation_model") or step.get("model_name")
                    if isinstance(candidate, str) and candidate:
                        actual_model = candidate
                if not actual_model:
                    agent_info = doc.get("agent") if isinstance(doc.get("agent"), dict) else {}
                    if isinstance(agent_info.get("model_name"), str) and agent_info["model_name"]:
                        actual_model = agent_info["model_name"]
                if actual_model:
                    await emit({"type": "model", "model": actual_model})

                denied_tools, forbidden_ran = [], []
                for step in turn_steps:
                    await emit({k: v for k, v in step.items() if k not in ("metrics", "reasoning_content")})
                    obs = step.get("observation") if isinstance(step.get("observation"), dict) else {}
                    results = obs.get("results") if isinstance(obs.get("results"), list) else []
                    by_id = {
                        item.get("source_call_id"): text_of(item.get("content"))
                        for item in results if isinstance(item, dict) and isinstance(item.get("source_call_id"), str)
                    }
                    calls = step.get("tool_calls") if isinstance(step.get("tool_calls"), list) else []
                    for call in calls:
                        if not isinstance(call, dict):
                            continue
                        fn = text_of(call.get("function_name"))
                        content = by_id.get(call.get("tool_call_id"), "")
                        denied = bool(content and DENIED_TEXT.search(content))
                        if denied and fn:
                            denied_tools.append(fn)
                        elif read_only and fn in FORBIDDEN_READONLY_TOOLS:
                            forbidden_ran.append(fn)

                if read_only and forbidden_ran:
                    names = "、".join(dict.fromkeys(forbidden_ran))
                    raise RuntimeFailure("backend_error", f"devin 只读模式检测到写或命令工具实际执行：{names}")

                if effort and (not actual_model or not _matches_effort(actual_model, effort)):
                    raise RuntimeFailure(
                        "backend_error", f"devin 实际运行模型 {actual_model or '未知'} 与请求的 effort={effort} 不符"
                    )

                usage, dropped = {}, []
                step_metrics = [s["metrics"] for s in turn_steps if "metrics" in s]
                if step_metrics:
                    for raw in step_metrics:
                        dropped += _accumulate_step_metrics(usage, raw)
                elif not session_id and "final_metrics" in doc:
                    fm = doc["final_metrics"]
                    if isinstance(fm, dict):
                        mapped = {
                            k: fm[src]
                            for src, k in (
                                ("total_prompt_tokens", "prompt_tokens"),
                                ("total_completion_tokens", "completion_tokens"),
                                ("total_cached_tokens", "cached_tokens"),
                            )
                            if src in fm
                        }
                        dropped += _accumulate_step_metrics(usage, mapped)
                    else:
                        dropped.append("final_metrics")
                elif session_id and (missing_turn_boundary or "final_metrics" in doc):
                    await emit({
                        "type": "warning",
                        "message": "devin 续接会话的 final_metrics 是整会话累计，本次未取到单轮逐步用量，用量缺省",
                    })

                if dropped:
                    await emit(usage_warning("devin", list(dict.fromkeys(dropped))))
                if any(k in usage for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")):
                    usage["total_tokens"] = sum(
                        usage.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
                    )
                if usage:
                    await emit({"type": "usage", "usage": dict(usage)})

                summary = proc.stdout if (proc.stdout and proc.stdout.strip()) else "\n".join(
                    text_of(s.get("message")) for s in turn_steps if text_of(s.get("message")).strip()
                )
                if not summary.strip():
                    refused = f"（被拒绝的操作：{'、'.join(denied_tools)}）" if denied_tools else ""
                    raise _classify(combined, resolved_model or model, detail) or RuntimeFailure(
                        "invalid_output", f"devin 没有给出回答{refused}{'：' + detail if detail else ''}"
                    )
                if denied_tools:
                    await emit({
                        "type": "warning",
                        "message": f"devin 拒绝了 {len(denied_tools)} 个操作：{'、'.join(denied_tools)}",
                    })

                reasoning = "\n\n".join(
                    s["reasoning_content"].strip()
                    for s in turn_steps
                    if isinstance(s.get("reasoning_content"), str) and s["reasoning_content"].strip()
                )
                return BackendResult(
                    returned_session,
                    summary,
                    {**usage, "seconds": proc.seconds},
                    proc.exit_code,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                    model=actual_model,
                    reasoning=reasoning,
                )
            except BaseException as exc:   # R5：异常与取消也带走原始流供节点落盘
                exc.stdout, exc.stderr = proc.stdout, proc.stderr
                raise
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
