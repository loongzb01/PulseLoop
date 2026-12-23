"""Kimi Code CLI 适配（kimi -p --output-format stream-json）；Kimi Code 2.1.1 核验。

-p 内部强制 Never Ask（不接受 --auto/--yolo/--plan），任务只能走 --prompt（没有 stdin 入口）。
与创建层隔离：HOME 指向 PulseLoop 专用目录（用户的 ~/.kimi-code 配置、OAuth 凭据、mcp.json、插件、skills，
~/.agents 下的 AGENTS.md 与 skills 都在真实 HOME 下，换掉 HOME 一并不读）；工作区 .mcp.json 受文件夹信任闸门挡住
（隔离目录里没有信任记录），--skills-dir 指向空目录替掉自动发现的用户/项目 skills。
凭据：隔离目录里 `kimi login` 一次（OAuth 落在隔离目录），或节点 env 放行 KIMI_MODEL_NAME/KIMI_MODEL_API_KEY。
工具权限靠 --agent-file 的 tools 白名单：只读只给 Read/Grep/Glob，写 agent 去掉子 agent、提问、MCP、skills；
--agent-file 不能与 --session 同用，续接沿用上游会话创建时绑定的工具集。
stream-json 只有 assistant/tool/meta 三种行，没有用量与思考；收尾读会话目录里 main agent 的 wire.jsonl：
usage.record 是每次请求的用量（usageScope=turn），assistant 消息里 type=think 的块是模型返回的思考内容
（reasoning_content 字段），llm.request 带本次请求的 thinkingEffort。推理强度没有 CLI 开关，
经 KIMI_MODEL_THINKING_EFFORT 注入子进程环境（login 的 OAuth 路径同样生效），只支持 low/high/max。
"""
import inspect
import json
import os
import re
from pathlib import Path

from pulseloop.kernel.events import digest
from . import base
from .base import BackendResult, add_usage, find_binary, text_of, usage_warning
from ..supervisor import run_process
from ..support import check_process, RuntimeFailure

# wire.jsonl 的 usage.record：inputOther 不含缓存（另报 inputCacheRead/inputCacheCreation）。
USAGE_KEYS = {"inputOther": "input_tokens", "output": "output_tokens",
              "inputCacheRead": "cache_read_tokens", "inputCacheCreation": "cache_write_tokens"}
READ_AGENT, WRITE_AGENT, OFFLINE_AGENT = "pulseloop-read", "pulseloop-write", "pulseloop-write-offline"
READ_TOOLS = ("Read", "Grep", "Glob")
# 默认 agent 的工具去掉 Agent/AgentSwarm（子 agent 带自己的工具集）、AskUserQuestion（无人值守没人答）、
# Skill、mcp__*、计划/目标/定时/Tower 类；Task*/WaitFor 留给 Bash 的后台任务。
WRITE_TOOLS = ("Read", "Write", "Edit", "Grep", "Glob", "Bash", "ReadMediaFile", "TodoList",
               "TaskList", "TaskOutput", "TaskStop", "WaitFor")
NETWORK_TOOLS = ("WebSearch", "FetchURL")
# kimi 只认 --prompt 传任务；macOS ARG_MAX 约 1MB 且含环境，留出余量。
ARGV_LIMIT = 512 * 1024
FORK_TIMEOUT = 60
# kimi 2.1.1 没有强度 CLI 开关；KIMI_MODEL_THINKING_EFFORT 映射到全局 thinking.forcedEffort，
# 对 trait 驱动的 provider（login 的 kimi 类型也是）强制本进程所有请求的强度。真跑核验：
# wire 的 llm.request.thinkingEffort 变成所给档（profile.bind 里仍是会话默认）。kimi 模型的
# support_efforts 只有 low/high/max，medium 会被 provider 400 拒绝，这里提前报。
EFFORTS = ("low", "high", "max")
# 会话 id 进 glob 路径，只认这些字符。
SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
# kimi -p 把以 /goal 开头的任务当成"建目标"指令。
GOAL_PREFIX = re.compile(r"^/goal(\s|$)")
# 这几个变量会把数据目录指回用户那份。
REDIRECTS = ("KIMI_CODE_HOME", "KIMI_SHARE_DIR", "KIMI_CODE_CACHE_DIR")


def _home(env):
    """kimi 的隔离 HOME：会话库与登录凭据落在这里，跨进程续接才找得到，所以不用一次性临时目录。"""
    path = base.backend_home("kimi", env, os.environ, os.getcwd())
    os.makedirs(path, exist_ok=True)
    return path


def _agent_file(name, tools):
    # ${base_prompt} 是 kimi 默认 agent 的系统提示；这里只换工具集，不改提示。
    return (f"---\nname: {name}\ndescription: PulseLoop\ntools: [{', '.join(tools)}]\nsubagents: []\n---\n"
            "${base_prompt}\n")


def _write_if_changed(path, text):
    """兄弟节点可能并发写同一份：内容相同不动，不同就先写临时文件再原子替换。"""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _prepare(home, read_only, network):
    """返回 (agent 名, agent 文件路径, 空 skills 目录)。"""
    root = Path(home, "pulseloop")
    skills = root / "no-skills"
    skills.mkdir(parents=True, exist_ok=True)
    if read_only:
        name, tools = READ_AGENT, READ_TOOLS
    elif network:
        name, tools = WRITE_AGENT, WRITE_TOOLS + NETWORK_TOOLS
    else:
        name, tools = OFFLINE_AGENT, WRITE_TOOLS
    path = root / f"{name}.md"
    _write_if_changed(path, _agent_file(name, tools))
    return name, path, skills


def _wire(home, session):
    """会话落在 <HOME>/.kimi-code/sessions/<工作区>/<id>/agents/main/wire.jsonl；找不到返回 None。"""
    if not SESSION_ID.match(session):
        return None
    matches = sorted(Path(home, ".kimi-code", "sessions").glob(f"*/{session}/agents/main/wire.jsonl"))
    return matches[-1] if matches else None


def _this_turn(path):
    """wire 里最后一条 turn.prompt 之后是本次调用（fork 出的会话带着上游的旧记录）。
    返回 (用量, 被丢弃的字段, 实际模型, 绑定的 agent, 结局, 思考内容, 本回合请求的推理强度)。"""
    records = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    start = max((i for i, r in enumerate(records) if r.get("type") == "turn.prompt"), default=-1) + 1
    profile = next((text_of(r.get("profileName")) for r in reversed(records[:start]) if r.get("type") == "profile.bind"), "")
    usage, dropped, model, outcome, thinking, efforts = {}, [], "", None, [], set()
    for record in records[start:]:
        kind = record.get("type")
        if kind == "usage.record":
            dropped += add_usage(usage, record.get("usage"), USAGE_KEYS)
            if isinstance(record.get("model"), str) and record["model"]:
                model = record["model"]
        elif kind == "llm.request":
            if isinstance(record.get("thinkingEffort"), str) and record["thinkingEffort"]:
                efforts.add(record["thinkingEffort"])
        elif kind == "turn.ended":
            outcome = record.get("reason")
        elif kind == "agent.message.appended":
            message = record.get("message")
            message = message.get("message") if isinstance(message, dict) else None
            if isinstance(message, dict) and message.get("role") == "assistant":
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "think" and isinstance(block.get("think"), str):
                        thinking.append(block["think"])
    if any(key in usage for key in USAGE_KEYS.values()):
        usage["total_tokens"] = sum(usage.get(key, 0) for key in USAGE_KEYS.values())
    return usage, dropped, model, profile, outcome, "\n\n".join(t for t in thinking if t), efforts


def _tail(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:300] if lines else ""


class KimiBackend:
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型取 wire 记入 call.model。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": False}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位（调度器据此跳过不支持 effort 的候选）。"""
        return EFFORTS

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None):
        if effort == "medium":  # kimi 模型只有 low/high/max；medium 真跑被 provider 400 拒绝
            raise RuntimeFailure("backend_error", "kimi 的推理强度只有 low/high/max，没有 medium")
        if effort and effort not in EFFORTS:
            raise RuntimeFailure("backend_error", f"kimi 不支持 effort={effort}")
        binary = find_binary("PULSELOOP_KIMI", "kimi",
                             "找不到 kimi；安装 Kimi Code（https://moonshotai.github.io/kimi-code/）或设置 PULSELOOP_KIMI")
        env = dict(env or {})
        home = _home(env)
        if not Path(home, ".kimi-code", "config.toml").exists() and not env.get("KIMI_MODEL_API_KEY"):
            raise RuntimeFailure("provider_error", f"kimi 隔离目录 {home} 还没登录：运行 HOME={home} kimi login，"
                                 "或节点 env 放行 KIMI_MODEL_NAME 与 KIMI_MODEL_API_KEY")
        env = {name: value for name, value in env.items() if name not in REDIRECTS and not name.startswith("XDG_")}
        env.update({"HOME": home, "PWD": str(cwd), "KIMI_DISABLE_TELEMETRY": "1", "KIMI_CODE_NO_AUTO_UPDATE": "1"})
        if effort:
            env["KIMI_MODEL_THINKING_EFFORT"] = effort
        if system:
            # 新会话的 system 可以进 agent 文件，续接不能带 agent 文件；统一前置进任务。
            task = f"系统要求：\n{system}\n\n任务：\n{task}"
        if GOAL_PREFIX.match(task.strip()):
            task = f"任务：\n{task}"
        size = len(task.encode("utf-8"))
        if size > ARGV_LIMIT:
            raise RuntimeFailure("backend_error", f"kimi 只能从命令行参数收任务，{size} 字节超过 {ARGV_LIMIT} 上限；缩短任务")
        agent, agent_path, skills = _prepare(home, read_only, network)
        reasoning = ""

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        if session_id:
            if read_only:
                raise RuntimeFailure("backend_error", "kimi 续接沿用上游会话创建时的工具集，不能只读续接")
            # 续接的是上游输出时那个点：兄弟节点与重试各自 fork，不往上游会话里追加。
            forked = await run_process([binary, "fork", session_id], cwd, env=env,
                                       timeout=FORK_TIMEOUT, idle_timeout=FORK_TIMEOUT)
            found = re.search(r"Forked to (\S+)", forked.stdout)
            if forked.exit_code or forked.timed_out or forked.idle_timed_out or not found:
                error = RuntimeFailure("backend_error", f"kimi fork {session_id} 失败：{_tail(forked.stderr) or _tail(forked.stdout)}")
                error.stdout, error.stderr = forked.stdout, forked.stderr
                raise error
            session_id = found.group(1)
            await emit({"type": "session", "session_id": session_id})
            argv = [binary, "--session", session_id]
        else:
            argv = [binary, "--agent-file", str(agent_path)]
        if model:
            argv += ["-m", model]
        # --prompt= 连写：以 - 开头的任务也不会被当成选项。
        argv += ["--output-format", "stream-json", "--skills-dir", str(skills), f"--prompt={task}"]
        returned_session = None
        final = None
        noise = []

        async def line(stream, text):
            nonlocal returned_session, final
            if stream != "stdout" or not text.strip():
                return
            try:
                event = json.loads(text)
                if not isinstance(event, dict) or "role" not in event:
                    raise ValueError("缺 role")
            except (ValueError, TypeError):
                noise.append(text)  # 杂音先记下；有完整结果就只警告，没有才否决
                return
            role = event["role"]
            if role == "assistant":
                content = text_of(event.get("content"))
                # 带工具调用的那条不是收尾；最后一条只有正文的 assistant 才是回答。
                final = content if content and not event.get("tool_calls") else None
            elif role == "meta" and event.get("type") == "session.resume_hint":
                session = event.get("session_id")
                if isinstance(session, str) and session and session != returned_session:
                    returned_session = session
                    if session != session_id:
                        await emit({"type": "session", "session_id": session})
            await emit(event)

        proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line)
        try:
            if proc.exit_code > 0 and not proc.timed_out and not proc.idle_timed_out and not proc.killed:
                # kimi 把失败原因写在 stderr 最后一行（会话不存在、目录不符、模型未配置、回合失败）。
                raise RuntimeFailure("backend_error", f"kimi 执行失败：{_tail(proc.stderr) or proc.exit_code}",
                                     exit_code=proc.exit_code)
            check_process(proc, "backend_error")
            if final is None or not isinstance(returned_session, str) or not returned_session:
                detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"kimi 缺回答文本或会话 id{detail}")
            usage, actual_model, reasoning = await self._settle(home, returned_session, agent, bool(session_id), emit, effort)
            if noise:
                await emit({"type": "warning",
                            "message": f"kimi 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(returned_session, final, {**usage, "seconds": proc.seconds}, proc.exit_code,
                                 stdout=proc.stdout, stderr=proc.stderr, model=actual_model, reasoning=reasoning)
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            exc.stdout, exc.stderr = proc.stdout, proc.stderr
            if not getattr(exc, "reasoning", ""):
                exc.reasoning = reasoning
            raise

    async def _settle(self, home, session, agent, resumed, emit, effort=None):
        """读 wire：核对绑定的是 PulseLoop 的 agent、回合正常结束、要的强度真生效，取本次用量、实际模型、思考内容。读不到只告警。"""
        path = _wire(home, session)
        if path is None:
            await emit({"type": "warning", "message": f"kimi 找不到会话 {session} 的 wire.jsonl，用量与实际模型缺省"})
            return {}, "", ""
        usage, dropped, model, profile, outcome, reasoning, efforts = _this_turn(path)
        # 新会话必须绑定这次指定的 agent。续接沿用上游绑定的：fork 出的 wire 里有绑定记录就必须是 PulseLoop 的写 agent，
        # 没有记录不否决（上游会话本身是这里用 agent 文件建的；真跑核验 fork 会带上绑定记录）。
        expected = {WRITE_AGENT, OFFLINE_AGENT} if resumed else {agent}
        problem = None
        if profile not in expected and (profile or not resumed):
            # 指定的 agent 没生效就是丢了只读/禁网工具表；已经跑完，这里否决，改树由公共入口另行检查。
            problem = f"kimi 没用上 {'/'.join(sorted(expected))}，实际 agent {profile or '未知'}"
        elif outcome not in (None, "completed"):
            problem = f"kimi 回合结局 {text_of(outcome)}"
        elif effort and effort not in efforts:
            # forcedEffort 对本进程所有请求生效；本回合 llm.request 的 thinkingEffort 不是要的档就是没生效。
            actual = "/".join(sorted(efforts)) or "无请求记录"
            problem = f"kimi 没用上强度 {effort}，本回合实际 {actual}"
        if problem:
            error = RuntimeFailure("backend_error", problem)
            error.reasoning = reasoning
            raise error
        if dropped:
            await emit(usage_warning("kimi", sorted(set(dropped))))
        if model:
            await emit({"type": "model", "model": model})
        if usage:
            await emit({"type": "usage", "usage": dict(usage)})
        return usage, model, reasoning
